"""B1-10 测试 —— 标准库 unittest，可直接跑：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖（方案 §③ + 拆分 B1-10 行）：
  1. 令牌：设置页显示只给前 4 位 + 省略号；TokenStore 轮换（旧令牌
     立即失效）与吊销（之后一律 401）。
  2. 白名单校验：IP/CIDR 通过；主机名、乱写、空表、0.0.0.0/0 拒绝启动。
  3. 授权目录校验：不存在 / 不是目录拒绝启动。
  4. 三级分级：21 个桌面工具逐项定级（含 FileSystem/Clipboard/
     Process/Registry 的 mode 再分）；未知工具、未知 mode 拒绝。
  5. 本地审批：申请 → 批准 → 消耗（单次有效）；批错目标、批后
     过期、拒绝、超时按拒绝算；远端不能自己批（批准接口不在 HTTP 上）。
  6. 入口集成：tier3 无审批 403（带审批 id）→ 本地批准 → 重发
     200 → 同一 id 再用 403；tier1/tier2 不用审批；search 补单测
     （B1-9 留下的缺口）。
"""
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

from notebook_agent import token as token_mod
from notebook_agent import path_guard  # noqa: F401  (B1-10 不动它，列出以示复用）
from notebook_agent.audit import UnifiedLog
from notebook_agent.child import DEFAULT_CHILD_PORT, build_stub_command, child_env
from notebook_agent.entry import (
    AllowlistError, ApprovalManager, ConfigError, EntryConfig, EntryServer,
    classify_desktop_tool, validate_allowlist, validate_roots,
)
from notebook_agent.supervisor import Supervisor

TOKEN = "a" * 43  # 固定测试令牌（形状合法；绝不用于生产）
TOKEN2 = "b" * 43


def _wait_for_log(log, predicate, timeout=2.0):
    """等日志条目落盘：入口先回响应、后写日志，立即读可能读不到，
    轮询等最多 2 秒（条目没出现即测试失败，不静默放过）。"""
    deadline = time.monotonic() + timeout
    while True:
        rows = log.tail(100)
        if any(predicate(r) for r in rows):
            return rows
        if time.monotonic() > deadline:
            return rows
        time.sleep(0.05)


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


def _desktop_call(base, token, name, arguments, approval_id=None):
    params = {"name": name, "arguments": arguments}
    if approval_id is not None:
        params["_approval_id"] = approval_id
    return _req("POST", base + "/desktop/mcp", token=token,
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": params})


class TokenDisplayAndStoreTests(unittest.TestCase):
    def test_display_only_first_4(self):
        self.assertEqual(token_mod.display_token(TOKEN), "aaaa…")
        self.assertNotIn(TOKEN, token_mod.display_token(TOKEN))

    def test_store_ensure_rotate_revoke(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "token")
            store = token_mod.TokenStore(p)
            self.assertIsNone(store.current())
            first = store.ensure()
            self.assertEqual(len(first), 43)
            self.assertEqual(store.current(), first)
            self.assertEqual(store.ensure(), first)  # 已有不重生成
            second = store.rotate()
            self.assertNotEqual(second, first)
            self.assertEqual(store.current(), second)
            self.assertEqual(token_mod.load(p), second)  # 文件里也是新的
            if sys.platform == "win32":
                # Windows 没有 POSIX 权限位：chmod 只影响只读标志，
                # stat 恒为 0o666，不断言模式（CI 运行 #1 的失败 1）。
                self.assertTrue(os.path.isfile(p))
            else:
                self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
            store.revoke()
            self.assertIsNone(store.current())
            self.assertFalse(os.path.exists(p))
            store.revoke()  # 重复吊销不报错
            self.assertIsNone(store.current())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_store_rejects_bad_shape(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "token")
            with open(p, "w") as f:
                f.write("too-short")
            with self.assertRaises(ValueError):
                token_mod.TokenStore(p)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class AllowlistValidationTests(unittest.TestCase):
    def test_valid(self):
        nets = validate_allowlist(["127.0.0.1/32", "100.64.1.2",
                                   "100.64.0.0/10"])
        self.assertEqual([str(n) for n in nets],
                         ["127.0.0.1/32", "100.64.1.2/32", "100.64.0.0/10"])

    def test_bad_format_rejected(self):
        for bad in (["example.com"], ["not-an-ip"], [""], ["127.0.0.1/33"],
                    ["10.0.0.0/8", "oops"]):
            with self.assertRaises(AllowlistError):
                validate_allowlist(bad)

    def test_open_range_rejected(self):
        with self.assertRaises(AllowlistError) as cm:
            validate_allowlist(["0.0.0.0/0"])
        self.assertIn("0.0.0.0/0", str(cm.exception))

    def test_empty_rejected(self):
        with self.assertRaises(AllowlistError):
            validate_allowlist([])


class RootsValidationTests(unittest.TestCase):
    def test_missing_dir_rejected(self):
        d = tempfile.mkdtemp()
        try:
            with self.assertRaises(ConfigError):
                validate_roots({"demo": {"path": os.path.join(d, "nope"),
                                         "read": True}})
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_file_as_root_rejected(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "afile")
            with open(p, "w") as f:
                f.write("x")
            with self.assertRaises(ConfigError):
                validate_roots({"demo": {"path": p, "read": True}})
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_existing_dir_ok(self):
        d = tempfile.mkdtemp()
        try:
            validate_roots({"demo": {"path": d, "read": True}})
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TierClassificationTests(unittest.TestCase):
    def test_tier1_tools(self):
        for name in ("Snapshot", "Screenshot", "ControlStatus",
                     "DisplayInventory", "Notification", "Wait", "WaitFor"):
            self.assertEqual(classify_desktop_tool(name, {}), 1, name)

    def test_tier2_tools(self):
        for name in ("Click", "Type", "Move", "Scroll", "Shortcut",
                     "MultiEdit", "MultiSelect", "Scrape"):
            self.assertEqual(classify_desktop_tool(name, {}), 2, name)

    def test_tier3_tools(self):
        for name in ("App", "PowerShell"):
            self.assertEqual(classify_desktop_tool(name, {}), 3, name)

    def test_mode_dependent_tools(self):
        self.assertEqual(classify_desktop_tool("Clipboard", {"mode": "get"}), 1)
        self.assertEqual(classify_desktop_tool("Clipboard", {"mode": "set"}), 2)
        for mode, want in (("read", 1), ("list", 1), ("search", 1),
                           ("info", 1), ("write", 2), ("copy", 2),
                           ("move", 2), ("delete", 3)):
            self.assertEqual(
                classify_desktop_tool("FileSystem", {"mode": mode}), want,
                f"FileSystem:{mode}")
        self.assertEqual(classify_desktop_tool("Process", {"mode": "list"}), 1)
        self.assertEqual(classify_desktop_tool("Process", {"mode": "kill"}), 3)
        self.assertEqual(classify_desktop_tool("Registry", {"mode": "get"}), 1)
        self.assertEqual(classify_desktop_tool("Registry", {"mode": "list"}), 1)
        self.assertEqual(classify_desktop_tool("Registry", {"mode": "set"}), 3)
        self.assertEqual(classify_desktop_tool("Registry", {"mode": "delete"}), 3)

    def test_unknown_denied(self):
        self.assertIsNone(classify_desktop_tool("NoSuchTool", {}))
        self.assertIsNone(classify_desktop_tool("FileSystem", {"mode": "explode"}))
        self.assertIsNone(classify_desktop_tool("FileSystem", {}))  # mode 缺失
        self.assertIsNone(classify_desktop_tool("Clipboard", {}))


class ApprovalManagerTests(unittest.TestCase):
    def test_approve_consume_single_use(self):
        mgr = ApprovalManager()
        pid = mgr.request(tool="PowerShell", target="PowerShell:",
                          tier=3, client="muse")
        self.assertEqual(mgr.status(pid), "pending")
        self.assertFalse(mgr.consume(pid, tool="PowerShell",
                                     target="PowerShell:"))  # 未批不能用
        self.assertTrue(mgr.approve(pid))
        self.assertEqual(mgr.status(pid), "approved")
        self.assertTrue(mgr.consume(pid, tool="PowerShell",
                                    target="PowerShell:"))
        self.assertEqual(mgr.status(pid), "used")
        self.assertFalse(mgr.consume(pid, tool="PowerShell",
                                     target="PowerShell:"))  # 单次有效

    def test_wrong_target_cannot_use(self):
        mgr = ApprovalManager()
        pid = mgr.request(tool="FileSystem", target="FileSystem:delete:a.txt",
                          tier=3, client="muse")
        self.assertTrue(mgr.approve(pid))
        self.assertFalse(mgr.consume(pid, tool="FileSystem",
                                     target="FileSystem:delete:b.txt"))
        self.assertFalse(mgr.consume(pid, tool="Process",
                                     target="FileSystem:delete:a.txt"))

    def test_deny_and_unknown(self):
        mgr = ApprovalManager()
        pid = mgr.request(tool="App", target="App:", tier=3, client="muse")
        self.assertTrue(mgr.deny(pid))
        self.assertEqual(mgr.status(pid), "denied")
        self.assertFalse(mgr.consume(pid, tool="App", target="App:"))
        self.assertFalse(mgr.approve(pid))  # 已决不能再批
        self.assertIsNone(mgr.status("deadbeef"))
        self.assertFalse(mgr.approve("deadbeef"))

    def test_expiry_counts_as_denied(self):
        mgr = ApprovalManager(ttl_seconds=0.05)
        pid = mgr.request(tool="PowerShell", target="PowerShell:",
                          tier=3, client="muse")
        time.sleep(0.1)
        self.assertEqual(mgr.status(pid), "expired")
        self.assertFalse(mgr.approve(pid))  # 过期了批不上
        self.assertFalse(mgr.consume(pid, tool="PowerShell",
                                     target="PowerShell:"))


def _free_port() -> int:
    """找一个当前空闲的 loopback 端口（给 stub 子进程用）。

    不用固定端口：B1-11 的夹具也用了 18798/18098，固定端口会在
    两份测试同跑、或上轮残留子进程未清时撞车（曾导致整类 setUp
    报错、测试数忽多忽少）。入口本身传 port=0 由系统分配。
    """
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _EntryFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.server = None
        cls.supervisor = None
        try:
            cls.root_dir = os.path.join(cls.tmp, "demo")
            os.makedirs(cls.root_dir)
            os.makedirs(os.path.join(cls.root_dir, "sub"))
            with open(os.path.join(cls.root_dir, "hello.txt"), "w") as f:
                f.write("hello entry\n")
            with open(os.path.join(cls.root_dir, "sub", "notes.md"), "w") as f:
                f.write("notes\n")
            cls.token_file = os.path.join(cls.tmp, "token")
            token_mod.save(cls.token_file, TOKEN)
            cls.store = token_mod.TokenStore(cls.token_file)
            cls.log = UnifiedLog(os.path.join(cls.tmp, "audit.log"))
            cls.child_port = _free_port()
            cls.supervisor = Supervisor(
                build_stub_command(port=cls.child_port,
                                   token_file=cls.token_file),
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
            cls.cfg = EntryConfig(token=TOKEN, port=0,
                                  child_port=cls.child_port,
                                  roots={"demo": {"path": cls.root_dir,
                                                  "read": True,
                                                  "write": True}},
                                  allowlist=["127.0.0.1/32"], log=cls.log,
                                  token_store=cls.store)
            cls.server = EntryServer(cls.cfg)
            cls.server.start()
            cls.base = f"http://127.0.0.1:{cls.server.port}"
        except Exception:
            # setUp 中途失败时 tearDownClass 不跑：这里先收掉已起的
            # 服务/子进程再抛，否则 stub 子进程泄漏、占住端口拖垮下轮。
            cls._teardown_quietly()
            raise

    @classmethod
    def _teardown_quietly(cls):
        for obj in (getattr(cls, "server", None),
                    getattr(cls, "supervisor", None)):
            try:
                if obj is not None:
                    obj.stop()
            except Exception:
                pass
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    @classmethod
    def tearDownClass(cls):
        cls._teardown_quietly()


class EntryApprovalTests(_EntryFixture):
    def test_tier1_and_tier2_need_no_approval(self):
        code, _ = _desktop_call(self.base, TOKEN, "Snapshot", {})
        self.assertEqual(code, 200)
        code, _ = _desktop_call(self.base, TOKEN, "Click",
                                {"x": 10, "y": 10})
        self.assertEqual(code, 200)
        code, _ = _desktop_call(self.base, TOKEN, "FileSystem",
                                {"mode": "read", "path": "hello.txt"})
        self.assertEqual(code, 200)

    def test_tier3_flow_approve_then_execute_once(self):
        # 无审批 → 403 + 审批 id，调用不执行。
        code, body = _desktop_call(self.base, TOKEN, "PowerShell",
                                   {"command": "echo hi"})
        self.assertEqual(code, 403)
        data = json.loads(body)
        self.assertEqual(data["error"], "approval required")
        pid = data["approval_id"]
        self.assertEqual(data["tier"], 3)
        # 本地批准（模拟托盘弹窗点“允许”）→ 重发带 id → 200。
        self.assertTrue(self.cfg.approvals.approve(pid))
        code, _ = _desktop_call(self.base, TOKEN, "PowerShell",
                                {"command": "echo hi"}, approval_id=pid)
        self.assertEqual(code, 200)
        # 同一 id 再用 → 403（单次有效）。
        code, body = _desktop_call(self.base, TOKEN, "PowerShell",
                                   {"command": "echo hi"}, approval_id=pid)
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(body)["error"], "approval required")

    def test_tier3_wrong_approval_id_rejected(self):
        code, _ = _desktop_call(self.base, TOKEN, "PowerShell",
                                {"command": "echo hi"}, approval_id="deadbeef")
        self.assertEqual(code, 403)

    def test_tier3_approval_bound_to_target(self):
        code, body = _desktop_call(
            self.base, TOKEN, "FileSystem",
            {"mode": "delete", "path": "a.txt"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(self.cfg.approvals.approve(pid))
        # 批的是删 a.txt，拿去删 b.txt → 403（另给新审批 id）。
        code, body = _desktop_call(
            self.base, TOKEN, "FileSystem",
            {"mode": "delete", "path": "b.txt"}, approval_id=pid)
        self.assertEqual(code, 403)
        self.assertNotEqual(json.loads(body)["approval_id"], pid)
        # 删 a.txt 用该 id → 200。
        code, _ = _desktop_call(
            self.base, TOKEN, "FileSystem",
            {"mode": "delete", "path": "a.txt"}, approval_id=pid)
        self.assertEqual(code, 200)

    def test_unknown_tool_denied(self):
        code, body = _desktop_call(self.base, TOKEN, "NoSuchTool", {})
        self.assertEqual(code, 403)
        self.assertIn("unknown tool", json.loads(body)["error"])

    def test_filesystem_delete_needs_approval(self):
        code, _ = _desktop_call(self.base, TOKEN, "FileSystem",
                                {"mode": "delete", "path": "x.txt"})
        self.assertEqual(code, 403)

    def test_approval_blocked_logged(self):
        _desktop_call(self.base, TOKEN, "PowerShell", {"command": "echo hi"})
        rows = _wait_for_log(
            self.log,
            lambda r: r.get("result") == "approval-blocked")
        blocked = [r for r in rows
                   if r.get("result") == "approval-blocked"]
        self.assertTrue(blocked, "统一日志里应有 approval-blocked 条目")
        self.assertEqual(blocked[-1]["tool"], "PowerShell")
        self.assertEqual(blocked[-1]["tier"], 3)

    def test_write_outside_root_denied_and_logged(self):
        # 授权目录外写操作：path_guard 拦下（403），统一日志留条。
        code, body = _req("POST", self.base + "/agent/v1/write",
                          token=TOKEN,
                          body={"root": "demo", "path": "../escape.txt",
                                "content": "x"})
        self.assertEqual(code, 403)
        self.assertIn("escape", json.loads(body)["error"].lower())
        rows = _wait_for_log(
            self.log,
            lambda r: r.get("endpoint") == "/agent/v1/write"
            and r.get("code") == 403)
        denied = [r for r in rows
                  if r.get("endpoint") == "/agent/v1/write"
                  and r.get("code") == 403]
        self.assertTrue(denied, "统一日志里应有 /agent/v1/write 403 条目")

    def test_search_tests(self):
        # B1-9 留下的缺口：search 补单测。
        code, body = _req("POST", self.base + "/agent/v1/search",
                          token=TOKEN,
                          body={"root": "demo", "query": "hello"})
        self.assertEqual(code, 200)
        hits = json.loads(body)["hits"]
        self.assertEqual([h["path"] for h in hits], ["hello.txt"])
        code, body = _req("POST", self.base + "/agent/v1/search",
                          token=TOKEN,
                          body={"root": "demo", "query": "notes"})
        self.assertEqual([h["path"] for h in json.loads(body)["hits"]],
                         ["sub/notes.md"])
        code, body = _req("POST", self.base + "/agent/v1/search",
                          token=TOKEN,
                          body={"root": "demo", "query": "zzz-no-such"})
        self.assertEqual(json.loads(body)["hits"], [])
        code, _ = _req("POST", self.base + "/agent/v1/search",
                       body={"root": "demo", "query": "hello"})
        self.assertEqual(code, 401)
        code, _ = _req("POST", self.base + "/agent/v1/search",
                       token=TOKEN,
                       body={"root": "nope", "query": "hello"})
        self.assertEqual(code, 404)


class EntryTokenStoreTests(_EntryFixture):
    def test_rotate_old_token_dead_new_token_works(self):
        new = self.store.rotate()
        try:
            self.assertNotEqual(new, TOKEN)
            code, _ = _req("GET", self.base + "/agent/v1/roots", token=TOKEN)
            self.assertEqual(code, 401)  # 旧令牌立即失效
            code, _ = _req("GET", self.base + "/agent/v1/roots", token=new)
            self.assertEqual(code, 200)
        finally:
            # 恢复：把令牌换回固定值，保证后续测试与 teardown 不受影响。
            token_mod.save(self.token_file, TOKEN)
            self.store._token = TOKEN

    def test_revoke_blocks_everything(self):
        self.store.revoke()
        try:
            code, _ = _req("GET", self.base + "/agent/v1/roots", token=TOKEN)
            self.assertEqual(code, 401)
            code, _ = _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                           body={"jsonrpc": "2.0", "id": 1,
                                 "method": "tools/list", "params": {}})
            self.assertEqual(code, 401)
        finally:
            token_mod.save(self.token_file, TOKEN)
            self.store._token = TOKEN


class EntryConfigValidationTests(unittest.TestCase):
    def test_bad_allowlist_refuses_start(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            with self.assertRaises(AllowlistError):
                EntryConfig(token=TOKEN, port=18797, child_port=18097,
                            roots={"demo": {"path": d, "read": True}},
                            allowlist=["not-an-ip"], log=log)
            with self.assertRaises(AllowlistError):
                EntryConfig(token=TOKEN, port=18797, child_port=18097,
                            roots={"demo": {"path": d, "read": True}},
                            allowlist=["0.0.0.0/0"], log=log)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_missing_root_refuses_start(self):
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            with self.assertRaises(ConfigError):
                EntryConfig(token=TOKEN, port=18797, child_port=18097,
                            roots={"demo": {"path": os.path.join(d, "nope"),
                                            "read": True}},
                            allowlist=["127.0.0.1/32"], log=log)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_non_allowlisted_client_gets_403(self):
        # 白名单不含本机回环地址时：带合法令牌调需鉴权接口仍 403；
        # 健康检查不设门，仍 200（证明服务在跑，只是被白名单挡住）。
        d = tempfile.mkdtemp()
        try:
            log = UnifiedLog(os.path.join(d, "audit.log"))
            cfg = EntryConfig(token=TOKEN, port=0, child_port=_free_port(),
                              roots={"demo": {"path": d, "read": True}},
                              allowlist=["10.9.9.9/32"], log=log)
            server = EntryServer(cfg)
            server.start()
            try:
                base = f"http://127.0.0.1:{server.port}"
                code, _ = _req("GET", base + "/agent/v1/roots", token=TOKEN)
                self.assertEqual(code, 403)
                code, _ = _req("GET", base + "/api/health")
                self.assertEqual(code, 200)
            finally:
                server.stop()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
