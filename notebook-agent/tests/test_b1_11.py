"""B1-11 测试 —— 标准库 unittest，可直接跑：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖：
  1. tier 表：stub 的 tier_for 与 entry.classify_desktop_tool 逐项
     一致（21 个工具 × 各 mode；未知工具/mode 都是 None）。
  2. 目标归一化：打字内容、剪贴板内容、文件内容、注册表值一律
     不进 target；PowerShell 命令全文记、令牌形状涂黑。
  3. 统一日志：record_desktop 完整形态、record_view、tail 跨进程
     可见、重启后旧条目还在、两进程交错写 + 轮转不丢行。
  4. 集成（入口 + stub 真跑）：读文件、写文件、Click、被拒的
     PowerShell 四条在统一日志里按时间顺序排好；批了的 tier-3
     能执行且记 success；令牌原文不进子进程侧日志；重启后旧日志还在。
"""
import glob
import json
import os
import shutil
import tempfile
import time
import unittest
import urllib.request
import urllib.error

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 让 test_b1_9 可 import

from notebook_agent import token as token_mod
from notebook_agent.audit import UnifiedLog
from notebook_agent.child import build_stub_command, child_env
from notebook_agent.entry import EntryConfig, EntryServer, classify_desktop_tool
from notebook_agent.stub_child import TOOL_NAMES, _target_for, tier_for
from notebook_agent.supervisor import Supervisor
from test_b1_9 import TOKEN, _req

# 端口一律现找不用固定：B1-10 的教训——固定端口在两份测试同跑、
# 或上轮残留子进程未清时会撞车（本单首轮 discover run 即因此丢了
# 子进程的详细条目：入口绑上了旧残留、子进程没起来，健康检查却
# 打到了残留进程上）。入口传 port=0 由系统分配，子进程用 _free_port()。


def _free_port() -> int:
    """找一个当前空闲的 loopback 端口（给 stub 子进程用）。"""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TierTests(unittest.TestCase):
    def test_all_21_tools_classified(self):
        self.assertEqual(len(TOOL_NAMES), 21)
        valid_args = {
            "Clipboard": {"mode": "get"}, "FileSystem": {"mode": "read"},
            "Process": {"mode": "list"}, "Registry": {"mode": "get"},
        }
        for name in TOOL_NAMES:
            # 带 mode 的工具须给合法 mode（缺 mode 时定级 None 是对的，
            # 入口同样拒绝转发，见 test_stub_tier_matches_entry）。
            self.assertIsNotNone(tier_for(name, valid_args.get(name, {})), name)

    def test_stub_tier_matches_entry(self):
        cases = [(name, {}) for name in TOOL_NAMES]
        cases += [
            ("Clipboard", {"mode": "get"}), ("Clipboard", {"mode": "set"}),
            ("Clipboard", {"mode": "bogus"}),
            ("FileSystem", {"mode": "read"}), ("FileSystem", {"mode": "list"}),
            ("FileSystem", {"mode": "search"}), ("FileSystem", {"mode": "info"}),
            ("FileSystem", {"mode": "write"}), ("FileSystem", {"mode": "copy"}),
            ("FileSystem", {"mode": "move"}), ("FileSystem", {"mode": "delete"}),
            ("FileSystem", {"mode": "bogus"}), ("FileSystem", {}),
            ("Process", {"mode": "list"}), ("Process", {"mode": "kill"}),
            ("Process", {"mode": "bogus"}),
            ("Registry", {"mode": "get"}), ("Registry", {"mode": "list"}),
            ("Registry", {"mode": "set"}), ("Registry", {"mode": "delete"}),
            ("Registry", {"mode": "bogus"}),
            ("NoSuchTool", {}),
        ]
        for name, args in cases:
            self.assertEqual(tier_for(name, args),
                             classify_desktop_tool(name, args),
                             (name, args))

    def test_entry_authoritative_values(self):
        # B1-10 定稿值：Notification tier1、Scrape tier2（本单只抄不另定）。
        self.assertEqual(tier_for("Notification", {}), 1)
        self.assertEqual(tier_for("Scrape", {}), 2)
        self.assertEqual(tier_for("PowerShell", {}), 3)
        self.assertEqual(tier_for("App", {}), 3)
        self.assertEqual(tier_for("FileSystem", {"mode": "delete"}), 3)


class TargetTests(unittest.TestCase):
    def test_type_text_never_logged(self):
        target = _target_for("Type", {"label": 7, "text": "secret-password-123",
                                      "clear": True, "press_enter": False})
        self.assertNotIn("secret-password-123", target)
        self.assertIn("chars=19", target)
        self.assertIn("label=7", target)

    def test_clipboard_content_never_logged(self):
        target = _target_for("Clipboard", {"mode": "set", "text": "my secret"})
        self.assertNotIn("my secret", target)
        self.assertIn("chars=9", target)
        self.assertEqual(_target_for("Clipboard", {"mode": "get"}),
                         "Clipboard mode=get")

    def test_file_content_never_logged(self):
        target = _target_for("FileSystem", {"mode": "write",
                                            "path": "demo/secret.txt",
                                            "content": "TOP SECRET CONTENT"})
        self.assertNotIn("TOP SECRET CONTENT", target)
        self.assertIn("bytes=18", target)
        self.assertIn("demo/secret.txt", target)

    def test_registry_value_never_logged(self):
        target = _target_for("Registry", {"mode": "set",
                                          "path": r"HKCU\Software\Demo",
                                          "name": "ApiKey",
                                          "value": "s3cr3t", "type": "REG_SZ"})
        self.assertNotIn("s3cr3t", target)
        self.assertIn("ApiKey", target)

    def test_powershell_command_logged_but_token_redacted_at_write(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            target = _target_for("PowerShell",
                                 {"command": f"echo {TOKEN}", "timeout": 30})
            self.assertIn("echo", target)
            log.record_desktop(client="muse", tool="PowerShell", target=target,
                               tier=3, result="success", code=0,
                               detail={"timeout": 30})
            with open(os.path.join(d, "audit.log")) as f:
                content = f.read()
            self.assertNotIn(TOKEN, content)
            self.assertIn("<redacted-token>", content)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_target_never_raises_on_garbage(self):
        self.assertEqual(_target_for("Type", None), "Type")
        self.assertEqual(_target_for("Snapshot", None), "Snapshot")
        self.assertIn("FileSystem", _target_for("FileSystem", {"mode": "write"}))
        self.assertEqual(_target_for("NoSuchTool", {"x": 1}), "NoSuchTool")


class AuditTests11(unittest.TestCase):
    def test_record_desktop_full_form(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            row = log.record_desktop(client="muse", tool="Click",
                                     target="Click label=7 button=left clicks=1",
                                     tier=2, result="success", code=0,
                                     duration_ms=12.5,
                                     detail={"button": "left"},
                                     approval="appr-1")
            for field in ("tool", "target", "tier", "result", "duration_ms",
                          "detail", "approval", "kind"):
                self.assertIn(field, row, field)
            self.assertEqual(row["kind"], "desktop")
            self.assertEqual(row["endpoint"], "/desktop/mcp")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_record_view(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            row = log.record_view(client="tray", scope="tail", count=100)
            self.assertEqual(row["result"], "log-view:tail:100")
            self.assertEqual(row["kind"], "system")
            self.assertEqual(row["endpoint"], "/agent/v1/log")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_tail_sees_other_process_entries(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "audit.log")
            a = UnifiedLog(path)
            for i in range(3):
                a.record_system(text=f"from A {i}")
            b = UnifiedLog(path)  # 模拟另一个进程（重启后的新实例）
            got = b.tail(10)
            self.assertEqual(len(got), 3)
            self.assertEqual([g["result"] for g in got],
                             ["from A 0", "from A 1", "from A 2"])
            self.assertEqual([g["result"] for g in b.read_all()],
                             ["from A 0", "from A 1", "from A 2"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_two_writers_interleaved_rotation_loses_nothing(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "audit.log")
            a = UnifiedLog(path, max_bytes=150, keep=20)
            b = UnifiedLog(path, max_bytes=150, keep=20)
            for i in range(20):
                (a if i % 2 == 0 else b).record_system(text=f"line {i} " + "x" * 40)
            total = 0
            for f in glob.glob(path + "*"):
                if f.endswith(".lock") or f.endswith(".seq"):
                    # .lock 是锁文件，.seq 是 B1-12 的共享 seq 计数文件，
                    # 都不是日志行，不计数。
                    continue
                with open(f) as fh:
                    for ln in fh:
                        if ln.strip():
                            json.loads(ln)  # 坏行/半行直接抛错
                            total += 1
            self.assertEqual(total, 20)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class _EntryFixture11(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.server = None
        cls.supervisor = None
        cls.root_dir = os.path.join(cls.tmp, "demo")
        os.makedirs(cls.root_dir)
        with open(os.path.join(cls.root_dir, "hello.txt"), "w") as f:
            f.write("hello entry\n")
        cls.token_file = os.path.join(cls.tmp, "token")
        token_mod.save(cls.token_file, TOKEN)
        cls.log = UnifiedLog(os.path.join(cls.tmp, "audit.log"))
        cls._start_all()

    @classmethod
    def _start_all(cls):
        cls.child_port = _free_port()
        cls.supervisor = Supervisor(
            build_stub_command(port=cls.child_port, token_file=cls.token_file),
            env=child_env())
        cls.supervisor.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{cls.child_port}/health",
                        timeout=2) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                pass
            time.sleep(0.1)
        assert cls.supervisor.is_alive(), "stub child did not start"
        cfg = EntryConfig(token=TOKEN, port=0, child_port=cls.child_port,
                          roots={"demo": {"path": cls.root_dir,
                                          "read": True, "write": True}},
                          allowlist=["127.0.0.1/32"], log=cls.log)
        cls.server = EntryServer(cfg)
        cls.server.start()
        cls.base = f"http://127.0.0.1:{cls.server.port}"

    @classmethod
    def _restart_all(cls):
        cls.server.stop()
        cls.supervisor.stop()
        time.sleep(0.3)
        cls._start_all()

    @classmethod
    def tearDownClass(cls):
        if cls.server is not None:
            cls.server.stop()
        if cls.supervisor is not None:
            cls.supervisor.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _call_tool(self, name, arguments=None, approval_id=None):
        params = {"name": name, "arguments": arguments or {}}
        if approval_id is not None:
            params["_approval_id"] = approval_id
        return _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                    body={"jsonrpc": "2.0", "id": 1,
                          "method": "tools/call", "params": params})

    def _wait_log_len(self, n, timeout=5.0):
        """等日志文件长到 n 行：入口的审计写在响应发送之后（同线程），
        立刻读文件会抢跑；轮询等它落盘，最多等 timeout 秒。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.log.read_all()) >= n:
                return True
            time.sleep(0.05)
        return len(self.log.read_all()) >= n


class IntegrationTests11(_EntryFixture11):
    def test_approved_tier3_succeeds_and_logs(self):
        before = len(self.log.read_all())
        code, body = self._call_tool("PowerShell", {"command": "echo hi"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(self.server.cfg.approvals.approve(pid),
                        "local approve failed")
        code, body = self._call_tool("PowerShell", {"command": "echo hi"},
                                     approval_id=pid)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(
            json.loads(body)["result"]["content"][0]["text"])["stub"])
        # 被拒 2 条（文件审计 1 + approval-blocked 1）+ 批后执行 2 条
        # （文件审计 1 + 子进程详细 1；B1-12 去掉了入口占位条目）。
        self.assertTrue(self._wait_log_len(before + 4),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]
        detailed = [e for e in entries
                    if e.get("kind") == "desktop" and e.get("tool") == "PowerShell"
                    and e.get("result") == "success"
                    and e.get("duration_ms") is not None]
        self.assertEqual(len(detailed), 1)
        self.assertEqual(detailed[0]["tier"], 3)
        self.assertIn("echo hi", detailed[0]["target"])
        # B1-11 §六-1：批后执行的详细条目带审批 id。
        self.assertEqual(detailed[0].get("approval"), pid)
        # B1-12：入口不再记成功路径的占位条目（无 duration_ms 的
        # success 条目应为 0 条）。
        placeholder = [e for e in entries
                       if e.get("kind") == "desktop"
                       and e.get("tool") == "PowerShell"
                       and e.get("result") == "success"
                       and e.get("duration_ms") is None]
        self.assertEqual(len(placeholder), 0)

    def test_four_ops_in_order(self):
        before = len(self.log.read_all())
        code, _ = _req("GET", self.base + "/agent/v1/read?root=demo&path=hello.txt",
                       token=TOKEN)
        self.assertEqual(code, 200)
        code, _ = _req("POST", self.base + "/agent/v1/write", token=TOKEN,
                       body={"root": "demo", "path": "note.txt",
                             "content": "b1-11"})
        self.assertEqual(code, 200)
        code, _ = self._call_tool("Click", {"label": 1, "button": "left",
                                            "clicks": 1})
        self.assertEqual(code, 200)
        code, body = self._call_tool("PowerShell", {"command": "echo no-approval"})
        self.assertEqual(code, 403)
        self.assertIn("approval_id", json.loads(body))
        # 读 1 + 写 1 + Click 2（文件审计 1 + 子进程详细 1；B1-12
        # 去掉了入口占位条目）+ 被拒 2（文件审计 1 + approval-blocked 1）
        self.assertTrue(self._wait_log_len(before + 6),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]

        def idx(pred):
            hits = [i for i, e in enumerate(entries) if pred(e)]
            self.assertEqual(len(hits), 1, [e for e in entries if pred(e)])
            return hits[0]

        i_read = idx(lambda e: e.get("kind") == "file"
                     and e.get("endpoint") == "/agent/v1/read")
        i_write = idx(lambda e: e.get("kind") == "file"
                      and e.get("endpoint") == "/agent/v1/write")
        i_click = idx(lambda e: e.get("kind") == "desktop"
                      and e.get("tool") == "Click"
                      and e.get("duration_ms") is not None)
        i_denied = idx(lambda e: e.get("kind") == "desktop"
                       and e.get("tool") == "PowerShell"
                       and e.get("result") == "approval-blocked")
        self.assertLess(i_read, i_write)
        self.assertLess(i_write, i_click)
        self.assertLess(i_click, i_denied)
        # 被拒条目带审批 id 与目标（入口侧记的）
        denied = entries[i_denied]
        self.assertEqual(denied["tier"], 3)
        self.assertEqual(denied["code"], 403)
        self.assertTrue(denied.get("approval"))

    def test_restart_keeps_old_log(self):
        before = self.log.read_all()
        self.assertGreater(len(before), 0)
        n_before = len(before)
        self._restart_all()
        code, _ = _req("GET", self.base + "/agent/v1/read?root=demo&path=hello.txt",
                       token=TOKEN)
        self.assertEqual(code, 200)
        self.assertTrue(self._wait_log_len(n_before + 1),
                        "log did not grow after restart")
        after = self.log.read_all()
        self.assertGreater(len(after), n_before)
        self.assertEqual(after[:n_before], before)  # 旧条目原位不动

    def test_token_never_in_child_log(self):
        code, body = self._call_tool("PowerShell",
                                     {"command": f"echo {TOKEN}"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(self.server.cfg.approvals.approve(pid))
        code, _ = self._call_tool("PowerShell", {"command": f"echo {TOKEN}"},
                                  approval_id=pid)
        self.assertEqual(code, 200)
        # 子进程的详细条目在 200 返回前已同步写盘（_dispatch_tool 内记），
        # 令牌涂黑可直接断言；入口成功路径自 B1-12 起不再记桌面线条目，
        # 只有文件审计条目，也不含令牌。
        with open(os.path.join(self.tmp, "audit.log")) as f:
            content = f.read()
        self.assertNotIn(TOKEN, content)
        self.assertIn("<redacted-token>", content)


if __name__ == "__main__":
    unittest.main()
