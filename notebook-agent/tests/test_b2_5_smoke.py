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

第三轮补修（CI 第 8 跑 4 败）：
  - Windows 的 CIM 模式只写了 '--stub-child' / 'stub-child'，
    --module 的 stub_child 在 Windows 上永远找不到、也滤不掉：
    两处都改成正则 stub[-_]child；_find_service_pid 补 -ne $PID
    自排除（旧字面模式顺带滤掉查询自身 powershell，新正则不
    会，必须显式排除）。
  - 测试的 spawn 改跨平台：冻住 stub 用 python -c + marker 参数
    （不用 bash exec -a 伪造 argv[0]）；非 stub 子进程用 python
    父子进程（不用 bash + /proc）；等待预算 5 秒 → 15 秒
    （Windows 上一次 CIM 全枚举 + powershell 启动就要几秒，
    断言本身没动，没放宽）。
"""
import os
import signal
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


def _cmdline_of(pid: int) -> str:
    """跨平台读一个进程的命令行（只供测试断言用）：
    Windows 用 CIM 按 pid 查 CommandLine，Linux 读 /proc。"""
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process -Filter 'ProcessId = %d' | "
              "Select-Object -ExpandProperty CommandLine" % pid)
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15)
            return out.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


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
                timeout=15.0),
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
        # 跨平台模拟：不用 bash 的 exec -a 伪造 argv[0]（那是 Linux
        # 专属手法，Windows 上 Git Bash 的 exec -a 造出的命令行进
        # 不了 Win32 CommandLine，CI 第 8 跑就是这么败的）；改用
        # python -c + marker 参数——进程自己的命令行里就带着
        # `--stub-child --port <port>`，两个平台的 finder 都按
        # 命令行文本匹配，测的正是 finder 该找的东西。
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)",
             "--stub-child", "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(_wait_for(
                lambda: proc.pid in smoke_windows._find_stub_pids(port),
                timeout=15.0),
                "frozen stub not found by _find_stub_pids")
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class FindServicePidTests(unittest.TestCase):
    """_find_service_pid：找 proc 的直接子进程里不是 stub 的那个。"""

    def test_returns_non_stub_child(self):
        # 父进程派生一个非 stub 子进程（sleep）：应被找回。
        # 跨平台写法：父子都是 python -c（旧版用 `bash -c "sleep 60
        # & wait"` + 读 /proc，Windows runner 上 bash 子进程的父子
        # 关系与命令行不可靠，CI 第 8 跑就是这么败的）。
        parent_src = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', "
            "'import time; time.sleep(60)  # service-child-marker']); "
            "time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", parent_src])
        child = None
        try:
            self.assertTrue(_wait_for(
                lambda: smoke_windows._find_service_pid(proc.pid) is not None,
                timeout=15.0))
            child = smoke_windows._find_service_pid(proc.pid)
            self.assertIsNotNone(child)
            self.assertNotEqual(child, proc.pid)
            self.assertIn("service-child-marker", _cmdline_of(child))
        finally:
            if child is not None:
                try:
                    os.kill(child, signal.SIGTERM)
                except OSError:
                    pass
            else:
                # 断言失败时也别留孤儿：再找一次子进程杀掉。
                try:
                    leftover = smoke_windows._find_service_pid(proc.pid)
                except Exception:
                    leftover = None
                if leftover is not None:
                    try:
                        os.kill(leftover, signal.SIGTERM)
                    except OSError:
                        pass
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
                timeout=15.0))
            self.assertIsNone(
                smoke_windows._find_service_pid(os.getpid()))
        finally:
            stub.terminate()
            stub.wait(timeout=5)
            import shutil
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
