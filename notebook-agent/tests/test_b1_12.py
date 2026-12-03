"""B1-12 测试 —— 标准库 unittest，可直接跑：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖（方案 §⑤ + 拆分 B1-12 行 + B1-10 接线清单 + B1-11 移植清单）：
  1. seq 统一分配：两个 UnifiedLog 写同一份日志，seq 全局唯一且
     递增；轮转后 seq 继续涨，不重号。
  2. 启动接线（main.start_service）：TokenStore 接入（无令牌生成、
     已有复用）；默认 demo 根启动前自动建好；base_dir 外的根缺了
     拒绝启动；白名单非法 → 抛错；main() 校验失败返回 2、stderr
     只有一行原因、无 traceback；--tray 旗标被接受并起服务。
  3. 轮换重启（ServiceHandle.rotate_token）：旧令牌立即失效、
     新令牌通文件线 + 桌面线（子进程已带新 key 重启）、日志留条。
  4. 审批弹窗接线（main.approve_request / deny_request）：托盘
     点“允许”→ 重发 200，点“拒绝”→ 重发 403；批准接口不在
     HTTP 上（POST /agent/v1/approve → 404）。
  5. B1-11 移植清单：批后执行的详细条目带审批 id；入口成功路径
     不再记占位条目（tools/list 只留文件审计）；未知工具被拒条目
     无 tier 键（tier=None 显性化）；子进程 JSON-RPC 报错原样
     转发，入口不据 HTTP 码断言结果。
  6. 安装一行（installer.Installer）：dry-run 7 步全过；令牌只
     显示一次；Tailscale 前置不过停住；--skip-tailscale-check
     只供 CI 且记进 installed.json；自启是计划任务 onlogon
     （非 Windows 服务）；卸载删 exe/marker、留用户数据。
"""
import glob
import json
import os
import shutil
import subprocess
import sys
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
from notebook_agent.entry import (
    AllowlistError, ConfigError, EntryConfig, EntryServer,
)
from notebook_agent.installer import (
    EXE_NAME, InstallError, Installer, build_autostart_command,
    run_install_timing,
)
from notebook_agent.main import (
    approve_request, deny_request, main as agent_main,
    report_startup_error, start_service,
)
from notebook_agent.supervisor import Supervisor
from test_b1_9 import TOKEN, _req

import io
import contextlib


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _read_seqs(path: str) -> list[int]:
    """读一份日志文件（含轮转出的 .N）的全部 seq。"""
    seqs = []
    for f in sorted(glob.glob(path + "*")):
        if f.endswith((".lock", ".seq")):
            continue
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(row.get("seq"), int):
                    seqs.append(row["seq"])
    return seqs


class SeqTests(unittest.TestCase):
    def test_two_writers_share_one_seq(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "audit.log")
            a = UnifiedLog(path)
            b = UnifiedLog(path)  # 模拟另一个进程（子进程）
            for i in range(10):
                (a if i % 2 == 0 else b).record_system(text=f"line {i}")
            rows = UnifiedLog(path).read_all()
            seqs = [r["seq"] for r in rows]
            self.assertEqual(len(seqs), 10)
            self.assertEqual(len(set(seqs)), 10)  # 无重号
            self.assertEqual(seqs, sorted(seqs))  # 文件顺序即递增
            self.assertEqual(seqs, list(range(1, 11)))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_seq_keeps_growing_across_rotation(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "audit.log")
            a = UnifiedLog(path, max_bytes=150, keep=20)
            b = UnifiedLog(path, max_bytes=150, keep=20)
            for i in range(20):
                (a if i % 2 == 0 else b).record_system(text=f"line {i} " + "x" * 40)
            seqs = _read_seqs(path)
            self.assertEqual(len(seqs), 20)
            self.assertEqual(len(set(seqs)), 20)
            self.assertEqual(max(seqs), 20)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class StartupWiringTests(unittest.TestCase):
    def _cfg(self, base_dir, **over):
        cfg = {
            "profile": "development", "port": 0,
            "child_port": _free_port(),
            "token_file": os.path.join(base_dir, "token"),
            "log_file": os.path.join(base_dir, "audit.log"),
            "allowlist": ["127.0.0.1/32"],
            "roots": {"demo": {"path": os.path.join(base_dir, "roots", "demo"),
                               "read": True, "write": True}},
        }
        cfg.update(over)
        return cfg

    def test_token_store_wired_reuse(self):
        d = tempfile.mkdtemp()
        try:
            cfg = self._cfg(d)
            handle = start_service(base_dir=d, cfg=cfg)
            try:
                token = handle.store.current()
                self.assertTrue(token_mod.is_valid_shape(token))
                if sys.platform == "win32":
                    # Windows 没有 POSIX 权限位：chmod 只影响只读标志，
                    # stat 恒为 0o666，不断言模式（CI 运行 #1 的失败 1）。
                    self.assertTrue(os.path.isfile(cfg["token_file"]))
                else:
                    self.assertEqual(oct(os.stat(cfg["token_file"]).st_mode & 0o777),
                                     "0o600")
                base = f"http://127.0.0.1:{handle.port}"
                code, _ = _req("GET", base + "/agent/v1/roots", token=token)
                self.assertEqual(code, 200)
            finally:
                handle.stop()
            # 第二次启动复用同一令牌（不重生成）。
            handle2 = start_service(base_dir=d, cfg=cfg)
            try:
                self.assertEqual(handle2.store.current(), token)
            finally:
                handle2.stop()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_demo_root_created_before_start(self):
        d = tempfile.mkdtemp()
        try:
            demo = os.path.join(d, "roots", "demo")
            self.assertFalse(os.path.exists(demo))
            handle = start_service(base_dir=d, cfg=self._cfg(d))
            try:
                self.assertTrue(os.path.isdir(demo))
            finally:
                handle.stop()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_root_outside_base_dir_not_created(self):
        d = tempfile.mkdtemp()
        other = tempfile.mkdtemp()  # base_dir 外的另一处
        try:
            outside = os.path.join(other, "outside-root")
            cfg = self._cfg(d, roots={"demo": {"path": outside,
                                               "read": True, "write": True}})
            with self.assertRaises(ConfigError):
                start_service(base_dir=d, cfg=cfg)
            self.assertFalse(os.path.exists(outside))  # base_dir 外不自动建
        finally:
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(other, ignore_errors=True)

    def test_bad_allowlist_raises(self):
        d = tempfile.mkdtemp()
        try:
            cfg = self._cfg(d, allowlist=["not-an-ip"])
            with self.assertRaises(AllowlistError):
                start_service(base_dir=d, cfg=cfg)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_main_returns_2_with_clean_stderr(self):
        d = tempfile.mkdtemp()
        try:
            cfg_path = os.path.join(d, "config.json")
            cfg = self._cfg(d, allowlist=["0.0.0.0/0"])
            with open(cfg_path, "w") as f:
                json.dump(cfg, f)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = agent_main(["--config", cfg_path, "--base-dir", d])
            self.assertEqual(rc, 2)
            text = err.getvalue()
            self.assertIn("startup error:", text)
            self.assertIn("0.0.0.0/0", text)
            self.assertNotIn("Traceback", text)  # 干净报错，不打 traceback
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_tray_flag_accepted_and_starts(self):
        d = tempfile.mkdtemp()
        proc = None
        try:
            cfg = self._cfg(d, port=_free_port())
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w") as f:
                json.dump(cfg, f)
            env = dict(os.environ)
            pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env["PYTHONPATH"] = pkg_parent
            proc = subprocess.Popen(
                [sys.executable, "-m", "notebook_agent.main",
                 "--config", cfg_path, "--base-dir", d, "--tray"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, env=env)
            deadline = time.monotonic() + 10
            up = False
            while time.monotonic() < deadline:
                try:
                    code, body = _req(
                        "GET", f"http://127.0.0.1:{cfg['port']}/api/health")
                    if code == 200:
                        up = True
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            self.assertTrue(up, "service with --tray did not come up")
        finally:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            shutil.rmtree(d, ignore_errors=True)


class RotateTests(unittest.TestCase):
    def test_rotate_restarts_child_with_new_key(self):
        d = tempfile.mkdtemp()
        handle = None
        try:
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
            base = f"http://127.0.0.1:{handle.port}"
            old = handle.store.current()
            code, _ = _req("POST", base + "/desktop/mcp", token=old,
                           body={"jsonrpc": "2.0", "id": 1,
                                 "method": "tools/list", "params": {}})
            self.assertEqual(code, 200)
            new = handle.rotate_token(ready_timeout=15)
            self.assertNotEqual(new, old)
            # 旧令牌立即失效（文件线）。
            code, _ = _req("GET", base + "/agent/v1/roots", token=old)
            self.assertEqual(code, 401)
            # 新令牌通文件线。
            code, _ = _req("GET", base + "/agent/v1/roots", token=new)
            self.assertEqual(code, 200)
            # 新令牌通桌面线（子进程已带新 key 重启，不是旧 key 的 401）。
            code, body = _req("POST", base + "/desktop/mcp", token=new,
                              body={"jsonrpc": "2.0", "id": 1,
                                    "method": "tools/list", "params": {}})
            self.assertEqual(code, 200)
            self.assertEqual(len(json.loads(body)["result"]["tools"]), 21)
            # 轮换留条。
            self.assertTrue(any("token rotated" in (r.get("result") or "")
                                for r in handle.log.read_all()))
        finally:
            if handle is not None:
                handle.stop()
            shutil.rmtree(d, ignore_errors=True)


class _EntryFixture12(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.server = None
        cls.supervisor = None
        cls.root_dir = os.path.join(cls.tmp, "demo")
        os.makedirs(cls.root_dir)
        cls.token_file = os.path.join(cls.tmp, "token")
        token_mod.save(cls.token_file, TOKEN)
        cls.store = token_mod.TokenStore(cls.token_file)
        cls.log = UnifiedLog(os.path.join(cls.tmp, "audit.log"))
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
        cls.cfg = EntryConfig(token=TOKEN, port=0, child_port=cls.child_port,
                              roots={"demo": {"path": cls.root_dir,
                                              "read": True, "write": True}},
                              allowlist=["127.0.0.1/32"], log=cls.log,
                              token_store=cls.store)
        cls.server = EntryServer(cls.cfg)
        cls.server.start()
        cls.base = f"http://127.0.0.1:{cls.server.port}"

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
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.log.read_all()) >= n:
                return True
            time.sleep(0.05)
        return len(self.log.read_all()) >= n


class ApprovalPopupTests(_EntryFixture12):
    def test_tray_approve_then_resend_200(self):
        code, body = self._call_tool("PowerShell", {"command": "echo hi"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        # 托盘弹窗点“允许”（同进程调 approve_request）。
        self.assertTrue(approve_request(self.cfg.approvals, pid))
        code, _ = self._call_tool("PowerShell", {"command": "echo hi"},
                                  approval_id=pid)
        self.assertEqual(code, 200)

    def test_tray_deny_then_resend_403(self):
        code, body = self._call_tool("PowerShell", {"command": "echo hi"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(deny_request(self.cfg.approvals, pid))
        code, body = self._call_tool("PowerShell", {"command": "echo hi"},
                                     approval_id=pid)
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(body)["error"], "approval required")

    def test_no_approve_http_endpoint(self):
        # 批准接口绝不暴露为 HTTP 端点：POST /agent/v1/approve → 404。
        code, _ = _req("POST", self.base + "/agent/v1/approve",
                       token=TOKEN, body={"approval_id": "deadbeef"})
        self.assertEqual(code, 404)


class LogTransplantTests(_EntryFixture12):
    def test_approved_call_logs_approval_and_no_placeholder(self):
        before = len(self.log.read_all())
        code, body = self._call_tool("PowerShell", {"command": "echo hi"})
        self.assertEqual(code, 403)
        pid = json.loads(body)["approval_id"]
        self.assertTrue(self.cfg.approvals.approve(pid))
        code, _ = self._call_tool("PowerShell", {"command": "echo hi"},
                                  approval_id=pid)
        self.assertEqual(code, 200)
        # 被拒 2 条 + 批后执行 2 条（文件审计 1 + 子进程详细 1）。
        self.assertTrue(self._wait_log_len(before + 4),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]
        desktop = [e for e in entries if e.get("kind") == "desktop"]
        # 只有两条桌面线条目：approval-blocked + 详细 success。
        self.assertEqual(len(desktop), 2)
        detailed = [e for e in desktop if e.get("result") == "success"]
        self.assertEqual(len(detailed), 1)
        self.assertEqual(detailed[0].get("approval"), pid)  # B1-11 §六-1
        self.assertEqual(detailed[0]["tier"], 3)
        self.assertIsNotNone(detailed[0].get("duration_ms"))

    def test_tools_list_leaves_only_file_audit(self):
        before = len(self.log.read_all())
        code, _ = _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                       body={"jsonrpc": "2.0", "id": 1,
                             "method": "tools/list", "params": {}})
        self.assertEqual(code, 200)
        self.assertTrue(self._wait_log_len(before + 1),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]
        # tools/list 是探针：只留文件审计 1 条，桌面线 0 条。
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "file")
        self.assertEqual(entries[0]["endpoint"], "/desktop/mcp")

    def test_unknown_tool_denied_entry_has_no_tier(self):
        before = len(self.log.read_all())
        code, body = self._call_tool("NoSuchTool", {})
        self.assertEqual(code, 403)
        self.assertIn("unknown tool", json.loads(body)["error"])
        self.assertTrue(self._wait_log_len(before + 2),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]
        denied = [e for e in entries
                  if e.get("kind") == "desktop" and e.get("result") == "denied"]
        self.assertEqual(len(denied), 1)
        # B1-11 §六-2：tier=None 显性化——条目里无 tier 键，不是不小心漏填。
        self.assertNotIn("tier", denied[0])
        self.assertEqual(denied[0]["code"], 403)

    def test_child_jsonrpc_error_forwarded_as_is(self):
        before = len(self.log.read_all())
        # 子进程对未知 method 回 400 + JSON-RPC error 体；入口原样转发，
        # 不据 HTTP 码断言结果、不记桌面线条目。
        code, body = _req("POST", self.base + "/desktop/mcp", token=TOKEN,
                          body={"jsonrpc": "2.0", "id": 1,
                                "method": "bogus", "params": {}})
        self.assertEqual(code, 400)
        self.assertIn("unknown method", json.loads(body)["error"])
        self.assertTrue(self._wait_log_len(before + 1),
                        "log did not grow to expected size")
        entries = self.log.read_all()[before:]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "file")
        self.assertEqual(entries[0]["code"], 400)


class InstallerTests(unittest.TestCase):
    def _payload(self, d):
        p = os.path.join(d, "payload.exe")
        with open(p, "wb") as f:
            f.write(b"fake-exe-payload")
        return p

    def _probe_ok(self):
        return {"installed": True, "logged_in": True, "checked": True,
                "guidance": ""}

    def test_install_dry_run_seven_steps(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            installer = Installer(install_dir=install_dir,
                                  payload_path=self._payload(d),
                                  dry_run=True,
                                  tailscale_probe=self._probe_ok)
            steps = installer.install()
            self.assertEqual([s.name for s in steps],
                             ["tailscale", "copy", "marker", "autostart",
                              "token", "start-service", "workbench"])
            self.assertTrue(all(s.ok for s in steps))
            self.assertTrue(os.path.isfile(os.path.join(install_dir, EXE_NAME)))
            with open(os.path.join(install_dir, "installed.json")) as f:
                marker = json.load(f)
            self.assertEqual(marker["version"], "0.1.0")
            self.assertEqual(marker["tailscale_check"], "ok")
            self.assertEqual(marker["port"], 18795)
            self.assertTrue(token_mod.is_valid_shape(
                token_mod.load(os.path.join(install_dir, "token"))))
            if sys.platform == "win32":
                # Windows 没有 POSIX 权限位：chmod 只影响只读标志，
                # stat 恒为 0o666，不断言模式（CI 运行 #1 的失败 1）。
                self.assertTrue(os.path.isfile(
                    os.path.join(install_dir, "token")))
            else:
                self.assertEqual(
                    oct(os.stat(os.path.join(install_dir, "token")).st_mode & 0o777),
                    "0o600")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_token_shown_once(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            installer = Installer(install_dir=install_dir,
                                  payload_path=self._payload(d),
                                  dry_run=True,
                                  tailscale_probe=self._probe_ok)
            installer.install()
            first = installer.show_token_once()
            # install() 里 token 步已显示过一次：这里再调应返回 None。
            self.assertIsNone(first)
            # 全新安装器实例也一样（旗标在磁盘上）。
            installer2 = Installer(install_dir=install_dir,
                                   payload_path=self._payload(d),
                                   dry_run=True,
                                   tailscale_probe=self._probe_ok)
            self.assertIsNone(installer2.show_token_once())
            self.assertEqual(
                token_mod.display_token(token_mod.load(
                    os.path.join(install_dir, "token"))),
                token_mod.load(os.path.join(install_dir, "token"))[:4] + "…")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_token_first_show_returns_full_token(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            os.makedirs(install_dir)
            installer = Installer(install_dir=install_dir,
                                  payload_path=self._payload(d),
                                  dry_run=True,
                                  tailscale_probe=self._probe_ok)
            store = token_mod.TokenStore(os.path.join(install_dir, "token"))
            made = store.ensure()
            shown = installer.show_token_once()
            self.assertEqual(shown, made)  # 第一次完整显示
            self.assertEqual(len(shown), 43)
            self.assertIsNone(installer.show_token_once())  # 第二次不再给
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_tailscale_missing_blocks_install(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            installer = Installer(
                install_dir=install_dir, payload_path=self._payload(d),
                dry_run=True,
                tailscale_probe=lambda: {
                    "installed": False, "logged_in": False, "checked": True,
                    "guidance": "没装 Tailscale：先去下载安装并登录"})
            with self.assertRaises(InstallError) as cm:
                installer.install()
            self.assertIn("Tailscale", str(cm.exception))
            self.assertFalse(os.path.exists(
                os.path.join(install_dir, EXE_NAME)))  # 第 1 步就停住
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_skip_tailscale_check_is_ci_only_and_recorded(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            installer = Installer(
                install_dir=install_dir, payload_path=self._payload(d),
                dry_run=True, skip_tailscale_check=True,
                tailscale_probe=lambda: {
                    "installed": False, "logged_in": False, "checked": True,
                    "guidance": "没装"})
            steps = installer.install()
            self.assertTrue(all(s.ok for s in steps))
            self.assertIn("skipped", steps[0].detail)
            with open(os.path.join(install_dir, "installed.json")) as f:
                marker = json.load(f)
            self.assertEqual(marker["tailscale_check"], "skipped-by-flag")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_autostart_is_scheduled_task_not_service(self):
        cmd = build_autostart_command(r"C:\Users\x\AppData\Local\NotebookAgent\notebook-agent.exe")
        self.assertEqual(cmd[0], "schtasks")
        self.assertIn("/sc", cmd)
        self.assertIn("onlogon", cmd)
        self.assertIn("--tray", cmd[cmd.index("/tr") + 1])
        self.assertNotIn("sc", cmd)  # 不是 Windows 服务（无 sc create）
        self.assertNotIn("create-service", " ".join(cmd))

    def test_uninstall_removes_exe_keeps_user_data(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            installer = Installer(install_dir=install_dir,
                                  payload_path=self._payload(d),
                                  dry_run=True,
                                  tailscale_probe=self._probe_ok)
            installer.install()
            # 用户数据：roots + audit.log（模拟已跑过的服务留下的数据）。
            os.makedirs(os.path.join(install_dir, "roots", "demo"))
            with open(os.path.join(install_dir, "audit.log"), "w") as f:
                f.write("{}\n")
            # 非 dry-run 卸载（Linux 上任务删除记 simulated，文件真删）。
            real = Installer(install_dir=install_dir,
                             payload_path=self._payload(d),
                             dry_run=False,
                             tailscale_probe=self._probe_ok)
            steps = real.uninstall()
            self.assertTrue(all(s.ok for s in steps))
            self.assertFalse(os.path.exists(os.path.join(install_dir, EXE_NAME)))
            self.assertFalse(os.path.exists(
                os.path.join(install_dir, "installed.json")))
            self.assertFalse(os.path.exists(
                os.path.join(install_dir, ".token-shown")))
            # 用户数据保留。
            self.assertTrue(os.path.exists(os.path.join(install_dir, "token")))
            self.assertTrue(os.path.exists(os.path.join(install_dir, "audit.log")))
            self.assertTrue(os.path.isdir(os.path.join(install_dir, "roots")))
            self.assertIn("kept user data", steps[-1].detail)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_run_install_timing(self):
        d = tempfile.mkdtemp()
        try:
            install_dir = os.path.join(d, "install")
            # 计时测的是安装 mechanics，不是 Tailscale 门；Windows
            # runner 上没有 Tailscale，不跳过会在第 1 步就停住
            # （CI 运行 #1 的失败 6；workflow 的 timing 步同款传
            # --skip-tailscale-check）。Linux 上不跳过，顺带覆盖
            # “未探过”分支。
            steps = run_install_timing(
                install_dir, self._payload(d),
                skip_tailscale_check=(sys.platform == "win32"))
            self.assertEqual(len(steps), 7)
            self.assertTrue(all(s.ok for s in steps))
            self.assertTrue(all(s.ms >= 0 for s in steps))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
