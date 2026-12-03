"""B1-13 测试 —— 标准库 unittest，可直接跑：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖（方案 §⑤之二 + 拆分 B1-13 行 + brief 6 步）：
  1. 状态落盘：fresh 默认值、installed.json 往返、坏文件回全新态、
     should_show_guide（完成前弹、完成后不弹）。
  2. 第 1 步：tailscale_outcome 四分支（ok/没装/未登录/没探过）；
     run_step1 注入 probe：ok → done 且进第 2 步；没装/未登录/
     没探过 → blocked，不静默跳过。
  3. 第 2 步：dry-run 7 步全过 → install done；安装写 marker 后
     guide 一节还在（installer._marker 保留 guide 键）；没给
     payload → blocked，错在 copy 步。
  4. 第 3 步：默认 demo 根 → done、目录建好、config.json 落盘；
     空 dict → blocked；不存在的目录 → blocked；加一个已存在的
     目录 → done 且写进 config。
  5. 第 4 步（真跑 stub 服务）：读 demo 文件内容逐字对上 +
     Screenshot 有 result；错令牌 401 → blocked；服务停了 → blocked。
  6. 第 5 步：健康服务 diagnose → ok；子进程停了 → child_down；
     轮换后旧令牌 → token_rotated；吊销后 → token_revoked；
     Tailscale 未登录 → tailscale_down（优先）；引导表 7 项全有
     原因/下一步/动作，动作只取三样；未知 kind 抛错。
  7. 第 6 步：1–5 步走通才能 complete（没走完抛错）；完成后
     installed.json completed=true、should_show_guide False；
     reopen() → 完成态清掉、reopen_count+1、从第 1 步重走。
  8. status_summary：形状对、不含令牌原文。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 让 test_b1_9 可 import

from notebook_agent import token as token_mod
from notebook_agent.guide import (
    DEMO_FILE_CONTENT, DEMO_FILENAME, Guide, GuideError, fresh_guide_state,
    load_guide_state, recovery_guidance, save_guide_state,
    should_show_guide, tailscale_outcome,
)
from notebook_agent.main import start_service
from test_b1_9 import _req

PROBE_OK = {"installed": True, "logged_in": True, "checked": True,
            "guidance": ""}
PROBE_NOT_INSTALLED = {"installed": False, "logged_in": False,
                       "checked": True, "guidance": "没装"}
PROBE_NOT_LOGGED_IN = {"installed": True, "logged_in": False,
                       "checked": True, "guidance": "未登录"}
PROBE_NOT_CHECKED = {"installed": None, "logged_in": None, "checked": False,
                     "guidance": "没探过"}


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cfg(base_dir, **over):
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


class StateTests(unittest.TestCase):
    def test_fresh_defaults(self):
        state = fresh_guide_state()
        self.assertFalse(state["completed"])
        self.assertIsNone(state["completed_at"])
        self.assertEqual(state["current_step"], "tailscale")
        self.assertEqual(state["reopen_count"], 0)
        self.assertEqual(len(state["steps"]), 6)
        for step_id in ("tailscale", "install", "roots", "first-task",
                        "recovery", "done"):
            self.assertEqual(state["steps"][step_id]["status"], "pending")

    def test_save_load_roundtrip_and_should_show(self):
        d = tempfile.mkdtemp()
        try:
            marker = os.path.join(d, "installed.json")
            self.assertTrue(should_show_guide(marker))  # 没有文件就该弹
            state = fresh_guide_state()
            state["steps"]["tailscale"] = {"status": "done",
                                           "detail": "已装已登录"}
            state["current_step"] = "install"
            save_guide_state(marker, state)
            loaded = load_guide_state(marker)
            self.assertEqual(loaded["steps"]["tailscale"]["status"], "done")
            self.assertEqual(loaded["current_step"], "install")
            self.assertFalse(loaded["completed"])
            self.assertTrue(should_show_guide(marker))
            state["completed"] = True
            save_guide_state(marker, state)
            self.assertFalse(should_show_guide(marker))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_corrupt_marker_gives_fresh(self):
        d = tempfile.mkdtemp()
        try:
            marker = os.path.join(d, "installed.json")
            with open(marker, "w", encoding="utf-8") as f:
                f.write("{not json")
            state = load_guide_state(marker)
            self.assertFalse(state["completed"])
            self.assertEqual(state["current_step"], "tailscale")
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TailscaleTests(unittest.TestCase):
    def test_outcome_four_branches(self):
        outcome, guidance = tailscale_outcome(PROBE_OK)
        self.assertEqual(outcome, "ok")
        outcome, guidance = tailscale_outcome(PROBE_NOT_INSTALLED)
        self.assertEqual(outcome, "not-installed")
        self.assertIn("tailscale.com/download", guidance)
        outcome, guidance = tailscale_outcome(PROBE_NOT_LOGGED_IN)
        self.assertEqual(outcome, "not-logged-in")
        self.assertIn("登账号", guidance)
        outcome, guidance = tailscale_outcome(PROBE_NOT_CHECKED)
        self.assertEqual(outcome, "not-checked")
        self.assertIn("真机", guidance)

    def test_step1_ok_advances(self):
        d = tempfile.mkdtemp()
        try:
            guide = Guide(install_dir=d,
                          tailscale_probe=lambda: dict(PROBE_OK))
            result = guide.run_step1()
            self.assertTrue(result["ok"])
            self.assertEqual(guide.state["steps"]["tailscale"]["status"],
                             "done")
            self.assertEqual(guide.state["current_step"], "install")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_step1_blocked_branches(self):
        for probe, outcome in ((PROBE_NOT_INSTALLED, "not-installed"),
                               (PROBE_NOT_LOGGED_IN, "not-logged-in"),
                               (PROBE_NOT_CHECKED, "not-checked")):
            d = tempfile.mkdtemp()
            try:
                guide = Guide(install_dir=d,
                              tailscale_probe=lambda p=probe: dict(p))
                result = guide.run_step1()
                self.assertFalse(result["ok"])
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(
                    guide.state["steps"]["tailscale"]["status"], "blocked")
                self.assertEqual(guide.state["current_step"], "tailscale")
            finally:
                shutil.rmtree(d, ignore_errors=True)


class InstallStepTests(unittest.TestCase):
    def test_step2_dry_run_ok_and_marker_keeps_guide(self):
        d = tempfile.mkdtemp()
        try:
            payload = os.path.join(d, "fake-payload.bin")
            with open(payload, "wb") as f:
                f.write(b"x" * 1024)
            guide = Guide(install_dir=d,
                          tailscale_probe=lambda: dict(PROBE_OK))
            self.assertTrue(guide.run_step1()["ok"])
            result = guide.run_step2(payload_path=payload, dry_run=True)
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["steps"]), 7)
            self.assertTrue(all(s.ok for s in result["steps"]))
            self.assertEqual(guide.state["steps"]["install"]["status"],
                             "done")
            # 安装写 marker 后，第 1 步的状态还在（installer 保留 guide 键）
            with open(os.path.join(d, "installed.json"),
                      encoding="utf-8") as f:
                marker = json.load(f)
            self.assertEqual(marker["guide"]["steps"]["tailscale"]["status"],
                             "done")
            self.assertEqual(marker["guide"]["steps"]["install"]["status"],
                             "done")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_step2_no_payload_blocked(self):
        d = tempfile.mkdtemp()
        try:
            guide = Guide(install_dir=d,
                          tailscale_probe=lambda: dict(PROBE_OK))
            guide.run_step1()
            result = guide.run_step2(payload_path=None, dry_run=True)
            self.assertFalse(result["ok"])
            self.assertIn("payload", result["error"])
            self.assertEqual(guide.state["steps"]["install"]["status"],
                             "blocked")
        finally:
            shutil.rmtree(d, ignore_errors=True)


class RootsTests(unittest.TestCase):
    def test_step3_default_demo_root(self):
        d = tempfile.mkdtemp()
        try:
            guide = Guide(install_dir=os.path.join(d, "install"),
                          base_dir=os.path.join(d, "run"),
                          tailscale_probe=lambda: dict(PROBE_OK))
            result = guide.run_step3()
            self.assertTrue(result["ok"])
            demo = os.path.join(d, "run", "roots", "demo")
            self.assertTrue(os.path.isdir(demo))
            with open(os.path.join(d, "run", "config.json"),
                      encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertEqual(cfg["roots"]["demo"]["path"], demo)
            self.assertEqual(guide.state["steps"]["roots"]["status"], "done")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_step3_empty_selection_blocked(self):
        d = tempfile.mkdtemp()
        try:
            guide = Guide(install_dir=d,
                          tailscale_probe=lambda: dict(PROBE_OK))
            result = guide.run_step3(roots={})
            self.assertFalse(result["ok"])
            self.assertIn("至少授权一个目录", result["error"])
            self.assertEqual(guide.state["steps"]["roots"]["status"],
                             "blocked")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_step3_missing_dir_blocked_and_extra_dir_ok(self):
        d = tempfile.mkdtemp()
        try:
            guide = Guide(install_dir=d,
                          tailscale_probe=lambda: dict(PROBE_OK))
            missing = os.path.join(d, "no-such-dir")
            result = guide.run_step3(roots={"x": {"path": missing,
                                                  "read": True,
                                                  "write": False}})
            self.assertFalse(result["ok"])
            self.assertIn("no-such-dir", result["error"])
            extra = os.path.join(d, "extra")
            os.makedirs(extra)
            roots = dict(guide.default_roots())
            roots["extra"] = {"path": extra, "read": True, "write": True}
            result = guide.run_step3(roots=roots)
            self.assertTrue(result["ok"])
            self.assertIn("extra", result["roots"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class _LiveServiceFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.base_dir = os.path.join(self.tmp, "run")
        self.install_dir = os.path.join(self.tmp, "install")
        self.handle = start_service(base_dir=self.base_dir,
                                    cfg=_cfg(self.base_dir))
        self.base = f"http://127.0.0.1:{self.handle.port}"
        self.token = self.handle.store.current()
        self.guide = Guide(install_dir=self.install_dir,
                           base_dir=self.base_dir,
                           tailscale_probe=lambda: dict(PROBE_OK))

    def tearDown(self):
        try:
            self.handle.stop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class FirstTaskTests(_LiveServiceFixture):
    def test_step4_reads_demo_file_and_screenshots(self):
        result = self.guide.run_step4(self.base, self.token)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["file"],
                         {"root": "demo", "path": DEMO_FILENAME})
        self.assertEqual(result["screenshot"],
                         {"tool": "Screenshot", "tier": 1})
        # 读回来的确是种子内容（服务侧真读了文件，不是引导自己编的）
        code, raw = _req("GET", self.base + "/agent/v1/read?root=demo&path="
                         + urllib.parse.quote(DEMO_FILENAME, safe=""),
                         token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["content"], DEMO_FILE_CONTENT)
        self.assertEqual(self.guide.state["steps"]["first-task"]["status"],
                         "done")

    def test_step4_wrong_token_blocked(self):
        result = self.guide.run_step4(self.base, "x" * 43)
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 401", result["error"])
        self.assertEqual(self.guide.state["steps"]["first-task"]["status"],
                         "blocked")

    def test_step4_service_down_blocked(self):
        self.handle.stop()
        result = self.guide.run_step4(self.base, self.token)
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 0", result["error"])


class RecoveryTests(_LiveServiceFixture):
    def test_guidance_table_complete(self):
        for kind in ("ok", "tailscale_down", "service_down", "child_down",
                     "token_rotated", "token_revoked", "token_401"):
            row = recovery_guidance(kind)
            self.assertTrue(row["reason"])
            self.assertTrue(row["next"])
            self.assertTrue(row["actions"])
            for action in row["actions"]:
                self.assertIn(action, ("一键重连", "重开向导", "看日志"))
        with self.assertRaises(GuideError):
            recovery_guidance("no-such-kind")

    def test_step5_healthy_is_ok(self):
        result = self.guide.run_step5(self.base, self.token,
                                      handle=self.handle)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["diagnosis"]["kind"], "ok")
        self.assertEqual(self.guide.state["steps"]["recovery"]["status"],
                         "done")

    def test_diagnose_child_down(self):
        self.handle.supervisor.stop()
        result = self.guide.run_step5(self.base, self.token,
                                      handle=self.handle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["diagnosis"]["kind"], "child_down")
        self.assertIn("一键重连", result["diagnosis"]["actions"])

    def test_diagnose_token_rotated_and_revoked(self):
        old = self.token
        new = self.handle.rotate_token()
        self.assertNotEqual(old, new)
        result = self.guide.run_step5(self.base, old, handle=self.handle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["diagnosis"]["kind"], "token_rotated")
        self.handle.store.revoke()
        result = self.guide.run_step5(self.base, new, handle=self.handle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["diagnosis"]["kind"], "token_revoked")

    def test_diagnose_tailscale_down_first(self):
        from notebook_agent.guide import diagnose
        diag = diagnose(self.base, self.token, handle=self.handle,
                        tailscale_probe=lambda: dict(PROBE_NOT_LOGGED_IN))
        self.assertEqual(diag["kind"], "tailscale_down")

    def test_reconnect_after_fix(self):
        probe_state = {"ok": False}
        probe = lambda: (dict(PROBE_OK) if probe_state["ok"]
                         else dict(PROBE_NOT_LOGGED_IN))
        guide = Guide(install_dir=self.install_dir, base_dir=self.base_dir,
                      tailscale_probe=probe)
        result = guide.run_step5(self.base, self.token, handle=self.handle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["diagnosis"]["kind"], "tailscale_down")
        probe_state["ok"] = True
        result = guide.reconnect(self.base, self.token, handle=self.handle)
        self.assertTrue(result["ok"])
        self.assertEqual(result["diagnosis"]["kind"], "ok")


class CompleteTests(_LiveServiceFixture):
    def _walk_to_done(self):
        self.assertTrue(self.guide.run_step1()["ok"])
        payload = os.path.join(self.tmp, "fake-payload.bin")
        with open(payload, "wb") as f:
            f.write(b"x" * 1024)
        self.assertTrue(self.guide.run_step2(payload_path=payload,
                                             dry_run=True)["ok"])
        self.assertTrue(self.guide.run_step3()["ok"])
        self.assertTrue(self.guide.run_step4(self.base, self.token)["ok"])
        self.assertTrue(self.guide.run_step5(self.base, self.token,
                                             handle=self.handle)["ok"])

    def test_complete_requires_all_steps(self):
        with self.assertRaises(GuideError):
            self.guide.complete()

    def test_full_walk_then_complete_and_reopen(self):
        self._walk_to_done()
        state = self.guide.complete()
        self.assertTrue(state["completed"])
        self.assertIsNotNone(state["completed_at"])
        self.assertEqual(state["current_step"], "done")
        with open(os.path.join(self.install_dir, "installed.json"),
                  encoding="utf-8") as f:
            marker = json.load(f)
        self.assertTrue(marker["guide"]["completed"])
        self.assertFalse(should_show_guide(
            os.path.join(self.install_dir, "installed.json")))
        state = self.guide.reopen()
        self.assertFalse(state["completed"])
        self.assertEqual(state["reopen_count"], 1)
        self.assertEqual(state["current_step"], "tailscale")
        self.assertTrue(should_show_guide(
            os.path.join(self.install_dir, "installed.json")))

    def test_reopen_goes_to_first_undone_step(self):
        self.guide.run_step1()
        self.guide.state["completed"] = True  # 假装完成过（只测重开定位）
        self.guide._save()
        state = self.guide.reopen()
        self.assertEqual(state["current_step"], "install")

    def test_status_summary_has_no_token(self):
        summary = self.guide.status_summary()
        self.assertEqual(set(summary), {"completed", "current_step",
                                        "reopen_count", "steps"})
        self.assertEqual(len(summary["steps"]), 6)
        self.assertNotIn(self.token, json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
