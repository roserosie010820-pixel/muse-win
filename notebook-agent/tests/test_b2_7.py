"""B2-7 测试 —— B1-10 残留风险两条（标准库 unittest，可直接跑）：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖（B2 拆分清单 B2-7 行）：
  风险 1（桌面线文件操作绕过入口 roots ACL）：
    - 根外绝对路径写 → 403，不转发（复现：修前入口直接转发，stub 回 200）。
    - 只读根内读 → 200；只读根内写 → 403；可写根内写 → 200。
    - copy 源/目的各查一边：任一边在根外 → 403。
    - 相对路径 `..` 逃出 → 403；相对路径在根内 → 200（B1-10 行为不变）。
    - ADS 路径、~ 路径、Windows 盘符路径（Linux 沙箱上）→ 403。
    - Registry 的 path 是注册表键，不进文件检查（审批门仍在）。
    - 根外 delete 不建审批请求（ACL 在审批门之前，批不掉 ACL）。
  风险 2（轮换窗口期桌面线 401）：
    - 慢重启 + 并发调用：轮换进行中调桌面线 → 200，不再 401（复现：
      修前同一时序必 401——新令牌发给还拿旧 key 的子进程）。
    - 轮换进行中文件线不受影响（不拿轮换锁，立即 200）。
    - 轮换锁拿不到满超时 → 503（可重试），不 401、不挂死。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from notebook_agent.entry import (
    check_desktop_fs_paths, resolve_desktop_fs_path,
)
from notebook_agent.main import start_service
from test_b1_9 import _req
from test_b1_12 import _free_port


def _wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class _ServiceFixture(unittest.TestCase):
    """起一份带两个根的服务：demo（可读写）+ ro（只读）。

    desktop_dir 默认取首根（demo），与 /agent/v1/locations/desktop
    取首根的口径一致；outside 目录真实存在但不是授权根。
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.demo_dir = os.path.join(cls.tmp, "roots", "demo")
        cls.ro_dir = os.path.join(cls.tmp, "roots", "ro")
        cls.outside_dir = os.path.join(cls.tmp, "outside")
        for d in (cls.demo_dir, cls.ro_dir, cls.outside_dir):
            os.makedirs(d)
        with open(os.path.join(cls.demo_dir, "hello.txt"), "w") as f:
            f.write("hello demo")
        with open(os.path.join(cls.ro_dir, "readonly.txt"), "w") as f:
            f.write("readonly")
        with open(os.path.join(cls.outside_dir, "secret.txt"), "w") as f:
            f.write("outside roots")
        cfg = {
            "profile": "development", "port": 0,
            "child_port": _free_port(),
            "token_file": os.path.join(cls.tmp, "token"),
            "log_file": os.path.join(cls.tmp, "audit.log"),
            "allowlist": ["127.0.0.1/32"],
            "roots": {
                "demo": {"path": cls.demo_dir, "read": True, "write": True},
                "ro": {"path": cls.ro_dir, "read": True, "write": False},
            },
        }
        cls.handle = start_service(base_dir=cls.tmp, cfg=cfg)
        cls.base = f"http://127.0.0.1:{cls.handle.port}"
        cls.token = cls.handle.store.current()

    @classmethod
    def tearDownClass(cls):
        cls.handle.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _call_tool(self, name, arguments=None, approval_id=None):
        params = {"name": name, "arguments": arguments or {}}
        if approval_id is not None:
            params["_approval_id"] = approval_id
        return _req("POST", self.base + "/desktop/mcp", token=self.token,
                    body={"jsonrpc": "2.0", "id": 1,
                          "method": "tools/call", "params": params})

    def _denied_entries(self):
        return [e for e in self.handle.log.read_all()
                if e.get("kind") == "desktop"
                and e.get("result") == "denied" and e.get("code") == 403]


class Risk1AclTests(_ServiceFixture):
    """风险 1：桌面线 FileSystem 路径须落在授权根内（入口侧强制）。"""

    def test_write_outside_roots_denied(self):
        # 复现：修前入口直接转发，stub 回 200；修后 403 且不转发。
        target = os.path.join(self.outside_dir, "evil.txt")
        before = len(self._denied_entries())
        code, body = self._call_tool(
            "FileSystem", {"mode": "write", "path": target,
                           "content": "pwned"})
        self.assertEqual(code, 403)
        self.assertIn("outside authorized roots", json.loads(body)["error"])
        self.assertFalse(os.path.exists(target))
        self.assertTrue(_wait_for(
            lambda: len(self._denied_entries()) > before),
            "denied audit entry missing")

    def test_read_inside_readonly_root_allowed(self):
        code, _ = self._call_tool(
            "FileSystem",
            {"mode": "read",
             "path": os.path.join(self.ro_dir, "readonly.txt")})
        self.assertEqual(code, 200)

    def test_write_inside_readonly_root_denied(self):
        code, body = self._call_tool(
            "FileSystem",
            {"mode": "write",
             "path": os.path.join(self.ro_dir, "x.txt"), "content": "x"})
        self.assertEqual(code, 403)
        self.assertIn("outside authorized roots", json.loads(body)["error"])

    def test_write_inside_demo_root_allowed(self):
        code, _ = self._call_tool(
            "FileSystem",
            {"mode": "write",
             "path": os.path.join(self.demo_dir, "new.txt"),
             "content": "ok"})
        self.assertEqual(code, 200)

    def test_copy_destination_outside_denied(self):
        code, _ = self._call_tool(
            "FileSystem",
            {"mode": "copy",
             "path": os.path.join(self.demo_dir, "hello.txt"),
             "destination": os.path.join(self.outside_dir, "copy.txt")})
        self.assertEqual(code, 403)

    def test_copy_source_outside_denied(self):
        code, _ = self._call_tool(
            "FileSystem",
            {"mode": "copy",
             "path": os.path.join(self.outside_dir, "secret.txt"),
             "destination": os.path.join(self.demo_dir, "copy.txt")})
        self.assertEqual(code, 403)

    def test_relative_dotdot_escape_denied(self):
        # 相对路径按桌面目录（首根 demo）解析，.. 逃出根外即拒。
        # 逃出后落在任何授权根外，报错是 "path outside authorized roots"
        #（pin 的 "path escapes root" 是 relpath 仍含 .. 时的分支，
        # normpath 之后到不了，见 entry._check_within_roots）。
        code, body = self._call_tool(
            "FileSystem",
            {"mode": "read", "path": "../outside/secret.txt"})
        self.assertEqual(code, 403)
        self.assertIn("path outside authorized roots",
                      json.loads(body)["error"])

    def test_relative_inside_allowed(self):
        # B1-10 行为不变：相对路径在根内 → 200。
        code, _ = self._call_tool(
            "FileSystem", {"mode": "read", "path": "hello.txt"})
        self.assertEqual(code, 200)

    def test_ads_path_denied(self):
        code, body = self._call_tool(
            "FileSystem", {"mode": "read", "path": "file.txt:secret"})
        self.assertEqual(code, 403)
        self.assertIn("invalid path", json.loads(body)["error"])

    def test_tilde_path_denied(self):
        # ~ 解析到 home，在任何授权根外 → 403。
        code, _ = self._call_tool(
            "FileSystem", {"mode": "read", "path": "~/secret.txt"})
        self.assertEqual(code, 403)

    def test_windows_absolute_path_denied_on_linux(self):
        # Windows 盘符路径在 Linux 沙箱上显性识别为绝对路径，
        # 落不到任何 Linux 根内 → 403（fail closed，不静默拼桌面目录）。
        code, _ = self._call_tool(
            "FileSystem",
            {"mode": "read", "path": "C:\\Users\\x\\f.txt"})
        self.assertEqual(code, 403)

    def test_missing_path_arg_denied(self):
        code, body = self._call_tool("FileSystem", {"mode": "write"})
        self.assertEqual(code, 403)
        self.assertIn("missing path argument", json.loads(body)["error"])

    def test_registry_path_not_filesystem_checked(self):
        # Registry 的 path 是注册表键，不进文件检查：应走到审批门
        # （403 approval required + 审批 id），批后 200。
        code, body = self._call_tool(
            "Registry",
            {"mode": "set", "path": "HKCU\\Software\\x", "name": "v"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(self.handle.entry_cfg.approvals.approve(pid))
        code, _ = self._call_tool(
            "Registry",
            {"mode": "set", "path": "HKCU\\Software\\x", "name": "v"},
            approval_id=pid)
        self.assertEqual(code, 200)

    def test_delete_outside_roots_issues_no_approval(self):
        # ACL 在审批门之前：根外 delete 直接 403，不建审批请求。
        code, body = self._call_tool(
            "FileSystem",
            {"mode": "delete",
             "path": os.path.join(self.outside_dir, "evil.txt")})
        self.assertEqual(code, 403)
        self.assertNotIn("approval_id", json.loads(body))

    def test_check_function_unit(self):
        roots = {"demo": {"path": self.demo_dir,
                           "read": True, "write": True}}
        self.assertIsNone(check_desktop_fs_paths(
            roots, self.demo_dir, "Click", {"x": 1}))
        self.assertIsNone(check_desktop_fs_paths(
            roots, self.demo_dir, "FileSystem", {"mode": "bogus"}))
        self.assertIsNone(check_desktop_fs_paths(
            roots, self.demo_dir, "FileSystem",
            {"mode": "read", "path": "hello.txt"}))
        self.assertIsNotNone(check_desktop_fs_paths(
            roots, self.demo_dir, "FileSystem",
            {"mode": "read", "path": "/etc/passwd"}))
        # 解析语义与真实工具一致：相对路径接桌面目录。
        self.assertEqual(
            resolve_desktop_fs_path("a/b.txt", "/desk"), "/desk/a/b.txt")
        self.assertEqual(
            resolve_desktop_fs_path("/abs/c.txt", "/desk"), "/abs/c.txt")


class Risk2RotationTests(unittest.TestCase):
    """风险 2：轮换窗口期桌面线不再 401（轮换门）。"""

    def _start(self):
        d = tempfile.mkdtemp()
        cfg = {
            "profile": "development", "port": 0,
            "child_port": _free_port(),
            "token_file": os.path.join(d, "token"),
            "log_file": os.path.join(d, "audit.log"),
            "allowlist": ["127.0.0.1/32"],
            "roots": {"demo": {"path": os.path.join(d, "roots", "demo"),
                               "read": True, "write": True}},
        }
        handle = start_service(base_dir=d, cfg=cfg)
        # 等桌面线就绪：start_service 不等子进程绑端口就返回，
        # 全量跑负载大时直接调 tools/list 会撞上子进程未就绪（502），
        # 与轮换门无关的偶发失败（修前基线跑里已出现过一次）。
        # 等到 200 才把 handle 交给测试体；10 秒未就绪即明确失败。
        base = f"http://127.0.0.1:{handle.port}"
        token = handle.store.current()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            code, _ = _req(
                "POST", base + "/desktop/mcp", token=token,
                body={"jsonrpc": "2.0", "id": 1,
                      "method": "tools/list", "params": {}})
            if code == 200:
                break
            time.sleep(0.1)
        else:
            handle.stop()
            shutil.rmtree(d, ignore_errors=True)
            raise AssertionError("desktop line did not come up in 10s")
        return d, handle

    def _slow_restart(self, handle, delay=2.0):
        """把重启拖慢：store.rotate() 已换新令牌、旧子进程还活着、
        还拿旧 key 的窗口人为拉长到 delay 秒，调用必落进窗口。"""
        orig = handle.supervisor.restart_with_command

        def slow(command, **kw):
            time.sleep(delay)
            return orig(command, **kw)

        handle.supervisor.restart_with_command = slow

    def test_no_401_during_slow_rotation(self):
        # 复现：修前同一时序必 401（新令牌发给还拿旧 key 的子进程）；
        # 修后轮换门等子进程就绪再转发 → 200。
        d, handle = self._start()
        try:
            base = f"http://127.0.0.1:{handle.port}"
            old = handle.store.current()
            self._slow_restart(handle, delay=2.0)
            result = {}

            def do_rotate():
                result["new"] = handle.rotate_token(ready_timeout=15)

            t = threading.Thread(target=do_rotate, daemon=True)
            t.start()
            # 等令牌翻成新值（轮换已开始、旧子进程还活着），再调桌面线。
            self.assertTrue(_wait_for(
                lambda: handle.store.current() != old, timeout=5.0),
                "token did not rotate")
            new = handle.store.current()
            t0 = time.monotonic()
            code, _ = _req(
                "POST", base + "/desktop/mcp", token=new,
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "FileSystem",
                                 "arguments": {"mode": "read",
                                               "path": "hello.txt"}}})
            elapsed = time.monotonic() - t0
            t.join(timeout=20)
            self.assertEqual(code, 200)
            # 调用确实等了轮换完成才转发（不是碰巧滑过窗口）。
            self.assertGreaterEqual(elapsed, 1.0)
            self.assertEqual(result.get("new"), new)
        finally:
            handle.stop()
            shutil.rmtree(d, ignore_errors=True)

    def test_file_line_not_blocked_during_rotation(self):
        # 文件线不拿轮换锁：轮换进行中调文件线应立即 200，不等子进程。
        d, handle = self._start()
        try:
            base = f"http://127.0.0.1:{handle.port}"
            old = handle.store.current()
            self._slow_restart(handle, delay=2.0)
            t = threading.Thread(
                target=lambda: handle.rotate_token(ready_timeout=15),
                daemon=True)
            t.start()
            self.assertTrue(_wait_for(
                lambda: handle.store.current() != old, timeout=5.0),
                "token did not rotate")
            new = handle.store.current()
            t0 = time.monotonic()
            code, _ = _req("GET", base + "/agent/v1/roots", token=new)
            elapsed = time.monotonic() - t0
            t.join(timeout=20)
            self.assertEqual(code, 200)
            self.assertLess(elapsed, 1.5)
        finally:
            handle.stop()
            shutil.rmtree(d, ignore_errors=True)

    def test_rotation_gate_timeout_returns_503(self):
        # 锁被占住满超时 → 503（可重试），不 401、不挂死；放锁后恢复 200。
        d, handle = self._start()
        try:
            base = f"http://127.0.0.1:{handle.port}"
            token = handle.store.current()
            handle.entry_cfg.rotation_wait_timeout = 0.5
            acquired = handle.entry_cfg.rotation_lock.acquire()
            self.assertTrue(acquired)
            try:
                code, body = _req(
                    "POST", base + "/desktop/mcp", token=token,
                    body={"jsonrpc": "2.0", "id": 1,
                          "method": "tools/list", "params": {}})
                self.assertEqual(code, 503)
                self.assertIn("rotating", json.loads(body)["error"])
            finally:
                handle.entry_cfg.rotation_lock.release()
            code, _ = _req(
                "POST", base + "/desktop/mcp", token=token,
                body={"jsonrpc": "2.0", "id": 1,
                      "method": "tools/list", "params": {}})
            self.assertEqual(code, 200)
        finally:
            handle.stop()
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
