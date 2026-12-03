"""B2-5 第二轮补修测试 —— CI 运行 #5 的 smoke 单项失败
（no leftover stub child after stop -> pid=6992）：

  cd ~/workspace/notebook-agent && python3 -m unittest discover -s tests -v

覆盖（本单改的三处）：
  1. supervisor 的 JobObject 代码只在 win32 上启用（Linux 上不碰
     ctypes.windll、不建 job）。
  2. smoke 的 _find_stub_pids 同时匹配两种 stub 写法：--module 的
     stub_child 与打包 exe 的 --stub-child。
  3. smoke 的 _find_service_pid：onefile exe 的服务是 bootloader
     的子进程（非 stub 的直接子进程）；--module 下 proc 本身就是
     服务，没有符合条件的子进程，返回 None。
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging"))

import smoke_windows
from notebook_agent import supervisor as supervisor_mod
from notebook_agent import token as token_mod
from notebook_agent.supervisor import Supervisor
from test_b1_12 import _free_port

TOKEN = "x" * 43


def _wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class JobGatingTests(unittest.TestCase):
    """JobObject 代码只在 win32 上启用（Linux 上不碰 Windows API）。"""

    def test_no_win32_names_on_linux(self):
        if sys.platform == "win32":
            self.skipTest("win32 only check runs on Windows")
        self.assertFalse(hasattr(supervisor_mod, "_kernel32"))
        self.assertFalse(hasattr(supervisor_mod, "_create_kill_on_close_job"))

    def test_supervisor_start_stop_leaves_job_none_on_linux(self):
        if sys.platform == "win32":
            self.skipTest("win32 only check runs on Windows")
        d = tempfile.mkdtemp()
        try:
            token_file = os.path.join(d, "token")
            token_mod.save(token_file, TOKEN)
            sup = Supervisor(
                [sys.executable, "-m", "notebook_agent.stub_child",
                 "--port", str(_free_port()), "--token-file", token_file],
                env=dict(os.environ))
            sup.start()
            try:
                self.assertTrue(_wait_for(sup.is_alive, timeout=5.0))
                self.assertIsNone(sup._job)
                self.assertFalse(sup._job_failed)
            finally:
                sup.stop()
                self.assertFalse(sup.is_alive())
                self.assertIsNone(sup._job)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)


class FindStubPidsTests(unittest.TestCase):
    """_find_stub_pids 同时匹配 stub_child 与 --stub-child 两种写法。"""

    def test_matches_module_stub(self):
        d = tempfile.mkdtemp()
        port = _free_port()
        token_file = os.path.join(d, "token")
        token_mod.save(token_file, TOKEN)
        proc = subprocess.Popen(
            [sys.executable, "-m", "notebook_agent.stub_child",
             "--port", str(port), "--token-file", token_file],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(_wait_for(
                lambda: proc.pid in smoke_windows._find_stub_pids(port),
                timeout=5.0),
                "module stub not found by _find_stub_pids")
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_matches_frozen_stub(self):
        # 打包 exe 的 stub 命令行是 `notebook-agent --stub-child ...`
        #（没有 stub_child 子串）；修前 Linux 的 pgrep 模式只认
        # stub_child，冻住的 exe 下第 11 项找不到 stub、第 14 项
        # 恒过（空找）。
        port = _free_port()
        proc = subprocess.Popen(
            ["bash", "-c",
             f'exec -a "notebook-agent --stub-child --port {port} '
             f'--token-file /tmp/x" sleep 30'])
        try:
            self.assertTrue(_wait_for(
                lambda: proc.pid in smoke_windows._find_stub_pids(port),
                timeout=5.0),
                "frozen stub not found by _find_stub_pids")
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class FindServicePidTests(unittest.TestCase):
    """_find_service_pid：找 proc 的直接子进程里不是 stub 的那个。"""

    def test_returns_non_stub_child(self):
        # bash 派生 sleep：sleep 不是 stub，应被找回。
        proc = subprocess.Popen(["bash", "-c", "sleep 60 & wait"])
        try:
            self.assertTrue(_wait_for(
                lambda: smoke_windows._find_service_pid(proc.pid) is not None,
                timeout=5.0))
            child = smoke_windows._find_service_pid(proc.pid)
            self.assertIsNotNone(child)
            self.assertNotEqual(child, proc.pid)
            with open(f"/proc/{child}/cmdline", "rb") as f:
                self.assertIn(b"sleep", f.read())
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_stub_child_is_filtered_out(self):
        # 直接子进程只有 stub：返回 None（调用方直接停 proc 本身，
        # 即 --module 模式）。
        d = tempfile.mkdtemp()
        port = _free_port()
        token_file = os.path.join(d, "token")
        token_mod.save(token_file, TOKEN)
        stub = subprocess.Popen(
            [sys.executable, "-m", "notebook_agent.stub_child",
             "--port", str(port), "--token-file", token_file],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(_wait_for(
                lambda: stub.pid in smoke_windows._find_stub_pids(port),
                timeout=5.0))
            self.assertIsNone(
                smoke_windows._find_service_pid(os.getpid()))
        finally:
            stub.terminate()
            stub.wait(timeout=5)
            import shutil
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
