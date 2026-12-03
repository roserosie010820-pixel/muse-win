"""B1-9 测试 —— 标准库 unittest，可直接跑：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖：
  1. 令牌：形状与 check_auth_header 规则，逐条移植自 pin 版
     token.rs #[cfg(test)]（token_shape / auth_header_rules）。
  2. 路径守卫：相对路径、.. 逃出、盘符、ADS、尾点空格、保留设备名。
  3. 入口：/api/health 免鉴权且只返回状态；文件线无令牌 401；
     有令牌 200；根外写 403；.. 逃出 403；桌面代理 tools/list
     返回 21 个工具名；入口只绑 127.0.0.1。
  4. 监管器：杀掉 stub 子进程 → 监管器重启它（restarts >= 1，
     且新 pid 存活）；stop 后子进程被回收。
  5. 统一日志：文件条目字段与 pin audit.rs 一致；令牌原文不进日志；
     超 max_bytes 轮转。
"""
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from notebook_agent import token as token_mod
from notebook_agent import path_guard
from notebook_agent.audit import UnifiedLog
from notebook_agent.child import DEFAULT_CHILD_PORT, build_stub_command, child_env
from notebook_agent.entry import EntryConfig, EntryServer
from notebook_agent.supervisor import Supervisor

TOKEN = "a" * 43  # 固定测试令牌（形状合法；绝不用于生产）


def _req(method, url, token=None, body=None, headers=None):
    h = dict(headers or {})
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class TokenTests(unittest.TestCase):
    """移植自 pin token.rs #[cfg(test)]。"""

    def test_token_shape(self):
        t = token_mod.generate()
        self.assertEqual(len(t), 43)
        self.assertFalse(t.startswith("-"))
        self.assertTrue(all(c.isalnum() or c in "-_" for c in t))
        self.assertTrue(token_mod.is_valid_shape(t))
        self.assertFalse(token_mod.is_valid_shape("x" * 42))
        self.assertFalse(token_mod.is_valid_shape("-" + "a" * 42))

    def test_auth_header_rules(self):
        self.assertTrue(token_mod.check_auth_header("Bearer abc", "abc"))
        # 前缀大小写敏感
        self.assertFalse(token_mod.check_auth_header("bearer abc", "abc"))
        # 值会 trim
        self.assertTrue(token_mod.check_auth_header("Bearer abc ", "abc"))
        self.assertFalse(token_mod.check_auth_header("Bearer abd", "abc"))
        self.assertFalse(token_mod.check_auth_header(None, "abc"))
        self.assertFalse(token_mod.check_auth_header("", "abc"))

    def test_save_load_roundtrip(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "token")
            token_mod.save(p, TOKEN)
            self.assertEqual(token_mod.load(p), TOKEN)
            if sys.platform == "win32":
                # Windows 没有 POSIX 权限位：chmod 只影响只读标志，
                # stat 恒为 0o666，不断言模式（CI 运行 #1 的失败 1）。
                # 文件实际保护靠 NTFS ACL（出货形态，B2 真机验）。
                self.assertTrue(os.path.isfile(p))
            else:
                self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
            with self.assertRaises(ValueError):
                token_mod.save(p, "")
                token_mod.load(p)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class PathGuardTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(path_guard.validate_relative("a/b/c.txt"),
                         ["a", "b", "c.txt"])
        self.assertEqual(path_guard.validate_relative(""), [])
        self.assertEqual(path_guard.validate_relative("a/../b"), ["b"])

    def test_absolute_and_drive(self):
        for bad in ("/etc/passwd", "\\Windows\\x", "C:\\x", "C:/x", "D:foo"):
            with self.assertRaises(path_guard.PathGuardError) as cm:
                path_guard.validate_relative(bad)
            self.assertEqual(str(cm.exception), "path must be relative")

    def test_escape(self):
        for bad in ("../x", "a/../../x", ".."):
            with self.assertRaises(path_guard.PathGuardError) as cm:
                path_guard.validate_relative(bad)
            self.assertEqual(str(cm.exception), "path escapes root")

    def test_ads_trailing_reserved(self):
        # "a:b.txt" 是盘符形态（第 2 字节就是 ':'），pin 的盘符检查先命中，
        # 应为 "path must be relative"；ADS 用冒号不在第 2 字节的形态测。
        with self.assertRaises(path_guard.PathGuardError) as cm:
            path_guard.validate_relative("a:b.txt")
        self.assertEqual(str(cm.exception), "path must be relative")
        for bad in ("dir/file.txt:secret", "foo.", "foo ", "CON", "con.txt",
                    "COM1", "lpt9.log", "NUL"):
            with self.assertRaises(path_guard.PathGuardError) as cm:
                path_guard.validate_relative(bad)
            self.assertEqual(str(cm.exception), "invalid path")


class _EntryFixture(unittest.TestCase):
    ENTRY_PORT = 18799
    CHILD_PORT = 18099

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root_dir = os.path.join(cls.tmp, "demo")
        os.makedirs(cls.root_dir)
        with open(os.path.join(cls.root_dir, "hello.txt"), "w") as f:
            f.write("hello entry\n")
        os.makedirs(os.path.join(cls.root_dir, "sub"))
        cls.token_file = os.path.join(cls.tmp, "token")
        token_mod.save(cls.token_file, TOKEN)
        cls.log = UnifiedLog(os.path.join(cls.tmp, "audit.log"))
        cls.supervisor = Supervisor(
            build_stub_command(port=cls.CHILD_PORT, token_file=cls.token_file),
            env=child_env())
        cls.supervisor.start()
        # 等子进程真正就绪（端口能接受连接），不只等进程存在。
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{cls.CHILD_PORT}/health",
                        timeout=2) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                pass
            time.sleep(0.1)
        assert cls.supervisor.is_alive(), "stub child did not start"
        cfg = EntryConfig(token=TOKEN, port=cls.ENTRY_PORT,
                          child_port=cls.CHILD_PORT,
                          roots={"demo": {"path": cls.root_dir,
                                          "read": True, "write": True}},
                          allowlist=["127.0.0.1/32"], log=cls.log)
        cls.server = EntryServer(cfg)
        cls.server.start()
        cls.base = f"http://127.0.0.1:{cls.ENTRY_PORT}"

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.supervisor.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)


class EntryTests(_EntryFixture):
    def test_bind_host_is_loopback_only(self):
        self.assertEqual(self.server.bind_host, "127.0.0.1")

    def test_health_no_auth_returns_status_only(self):
        code, body = _req("GET", self.base + "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})

    def test_file_line_requires_token(self):
        for url in ("/agent/v1/roots", "/agent/v1/list?root=demo&path=",
                    "/agent/v1/read?root=demo&path=hello.txt"):
            code, _ = _req("GET", self.base + url)
            self.assertEqual(code, 401, url)

    def test_roots_shape(self):
        code, body = _req("GET", self.base + "/agent/v1/roots", token=TOKEN)
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["version"], "1")
        self.assertEqual(data["roots"]["read"], ["demo"])

    def test_list_and_read(self):
        code, body = _req("GET", self.base + "/agent/v1/list?root=demo&path=",
                          token=TOKEN)
        self.assertEqual(code, 200)
        names = [i["name"] for i in json.loads(body)["items"]]
        self.assertIn("hello.txt", names)
        code, body = _req("GET",
                          self.base + "/agent/v1/read?root=demo&path=hello.txt",
                          token=TOKEN)
        self.assertEqual(code, 200)
        self.assertIn("hello entry", body.decode("utf-8"))

    def test_write_and_mkdir(self):
        code, _ = _req("POST", self.base + "/agent/v1/write", token=TOKEN,
                       body={"root": "demo", "path": "sub/w.txt",
                             "content": "written"})
        self.assertEqual(code, 200)
        with open(os.path.join(self.root_dir, "sub", "w.txt")) as f:
            self.assertEqual(f.read(), "written")
        code, _ = _req("POST", self.base + "/agent/v1/mkdir", token=TOKEN,
                       body={"root": "demo", "path": "newdir"})
        self.assertEqual(code, 200)
        self.assertTrue(os.path.isdir(os.path.join(self.root_dir, "newdir")))

    def test_write_outside_root_rejected(self):
        code, body = _req("POST", self.base + "/agent/v1/write", token=TOKEN,
                          body={"root": "demo", "path": "../escape.txt",
                                "content": "x"})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(body)["error"], "path escapes root")
        # 根外没有落盘
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.txt")))

    def test_read_escape_rejected(self):
        code, _ = _req("GET",
                       self.base + "/agent/v1/read?root=demo&path=../token",
                       token=TOKEN)
        self.assertEqual(code, 403)

    def test_unknown_root_404(self):
        code, _ = _req("GET", self.base + "/agent/v1/list?root=nope&path=",
                       token=TOKEN)
        self.assertEqual(code, 404)

    def test_desktop_proxy_tools_list_21(self):
        code, body = _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                          body={"jsonrpc": "2.0", "id": 1,
                                "method": "tools/list", "params": {}})
        self.assertEqual(code, 200)
        tools = json.loads(body)["result"]["tools"]
        names = sorted(t["name"] for t in tools)
        self.assertEqual(len(names), 21)
        for expected in ("Snapshot", "Screenshot", "Click", "Type",
                         "PowerShell", "FileSystem", "Registry"):
            self.assertIn(expected, names)

    def test_desktop_proxy_requires_token(self):
        code, _ = _req("POST", self.base + "/desktop/mcp",
                       body={"jsonrpc": "2.0", "id": 1,
                             "method": "tools/list", "params": {}})
        self.assertEqual(code, 401)

    def test_desktop_proxy_snapshot_is_stub(self):
        code, body = _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                          body={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": "Snapshot", "arguments": {}}})
        self.assertEqual(code, 200)
        text = json.loads(body)["result"]["content"][0]["text"]
        self.assertTrue(json.loads(text)["stub"])


class SupervisorTests(unittest.TestCase):
    def test_restart_after_kill(self):
        d = tempfile.mkdtemp()
        try:
            token_file = os.path.join(d, "token")
            token_mod.save(token_file, TOKEN)
            sup = Supervisor(build_stub_command(port=18101, token_file=token_file),
                             env=child_env())
            sup.start()
            try:
                for _ in range(50):
                    if sup.is_alive():
                        break
                    time.sleep(0.1)
                self.assertTrue(sup.is_alive())
                pid1 = sup.status()["pid"]
                # Windows 没有 SIGKILL：用 SIGTERM（os.kill 发 SIGTERM
                # 即 TerminateProcess），监管器照样看到子进程意外退出
                # 并重启（CI 运行 #1 的失败 7）。
                kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
                os.kill(pid1, kill_sig)
                deadline = time.monotonic() + 15
                restarted = False
                while time.monotonic() < deadline:
                    if sup.restarts >= 1 and sup.is_alive():
                        restarted = True
                        break
                    time.sleep(0.2)
                self.assertTrue(restarted, "supervisor did not restart the child")
                self.assertNotEqual(sup.status()["pid"], pid1)
            finally:
                sup.stop()
                self.assertFalse(sup.is_alive())
        finally:
            shutil.rmtree(d, ignore_errors=True)


class AuditTests(unittest.TestCase):
    def test_file_entry_fields_match_pin_audit_rs(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            row = log.record_file(client="muse", method="GET",
                                  endpoint="/agent/v1/read", authed=True,
                                  root="demo", path="hello.txt", code=200,
                                  nbytes=12)
            for field in ("ts", "client", "method", "endpoint", "authed",
                          "root", "path", "code", "bytes", "seq"):
                self.assertIn(field, row)
            self.assertEqual(row["code"], 200)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_token_never_in_log(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            log.record_system(text=f"auth failed for {TOKEN}")
            with open(os.path.join(d, "audit.log")) as f:
                content = f.read()
            self.assertNotIn(TOKEN, content)
            self.assertIn("<redacted-token>", content)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_rotation(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"),
                             max_bytes=200, keep=2)
            for i in range(30):
                log.record_system(text=f"line {i} " + "x" * 40)
            self.assertTrue(os.path.exists(os.path.join(d, "audit.log.1")))
            self.assertFalse(os.path.exists(os.path.join(d, "audit.log.3")))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
