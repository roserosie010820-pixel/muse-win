"""受管子进程监管 —— 主进程管子进程的起停、挂了重启、回收干净。

方案 §②口径：桌面操作以受管子进程方式内嵌 Windows-MCP；
子进程只听本机 loopback；主进程管起停，子进程挂了主进程负责重启，
并在托盘小窗报状态（状态上报走 UnifiedLog.record_system()，
托盘读日志，B1-14）。

回收机制（平台相关，分开写死）：
  - Windows：子进程放进一个 JobObject，
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE——主进程无论怎么死
    （正常 stop、taskkill /F、崩溃），句柄一关系统即回收 job
    里的子进程。实现用 ctypes 直调 Win32 API（标准库，不引
    pywin32；C1 spike 的 supervisor_check.py 用 win32job 同款
    API 在 GitHub Actions Windows runner 上实测通过，retry 步
    jobobject-kill-on-close: PASS，见 B1-spike-结论-GH-Actions.md）。
    Rust 出货实现用 win32job AssignProcessToJobObject，同一机制。
    建 job / 指派失败时只记事件、不抛错（best effort）：子进程
    照常跑，正常 stop() 路径仍能杀掉它；硬杀主进程才可能残留。
    必须有这道机制：打包的 exe 是 PyInstaller onefile，smoke
    起的是 bootloader、真正的服务是它的子进程；Windows 上
    TerminateProcess 无法转发，杀 bootloader 杀不掉服务，
    服务不死子进程就一直活着（CI 运行 #5 的 smoke 单项失败
    no leftover stub child after stop，pid=6992）。
  - Linux 沙箱（本骨架的模拟）：子进程 start_new_session=True 起
    独立进程组；停止时 os.killpg 发 SIGTERM，超时未退再 SIGKILL。
    这只是沙箱模拟，不是 JobObject 等价物——交回里写明，不冒充。

重启策略（B1-9 的选择）：
  - 意外退出（exit code != 0，或存活 < 5 秒即退）→ 退避重启，
    退避 1 / 2 / 4 / 8 / 15 / 30 秒递增、上限 30 秒。
  - 60 秒内意外重启超过 10 次 → 判定 crash loop，停住不再重启，
    记日志并报状态（托盘小窗报“桌面子进程起不来”，B1-14）。
  - 正常退出（主进程主动 stop，或 exit code 0）→ 不重启。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.windll.kernel32
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetLastError.argtypes = []
    _kernel32.GetLastError.restype = wintypes.DWORD

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JobObjectExtendedLimitInformation = 9

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount",
            "OtherOperationCount", "ReadTransferCount",
            "WriteTransferCount", "OtherTransferCount")]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _create_kill_on_close_job():
        """建 KILL_ON_JOB_CLOSE 的 JobObject；失败返回 None（不抛错）。"""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        ok = _kernel32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            _kernel32.CloseHandle(job)
            return None
        return job

# 退避序列（秒），上限 30 秒；crash loop 判定：60 秒窗口内 >10 次意外重启。
BACKOFF_SECONDS = [1, 2, 4, 8, 15, 30]
CRASH_LOOP_WINDOW = 60.0
CRASH_LOOP_MAX = 10
MIN_HEALTHY_SECONDS = 5.0


class Supervisor:
    """管一个子进程：起、看、挂了重启、停时回收干净。"""

    def __init__(self, command: list[str], *, env: dict | None = None,
                 on_event=None):
        self.command = command
        self.env = env
        self.on_event = on_event  # on_event(kind, text)，kind: started/stopped/restarted/crash-loop
        self.proc: subprocess.Popen | None = None
        self.restarts = 0
        self._stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._fail_times: list[float] = []
        self._lock = threading.Lock()
        self.state = "idle"  # idle | running | restarting | crash-loop | stopped
        # win32 JobObject 句柄（KILL_ON_JOB_CLOSE）：一生只建一个，
        # 每次起子进程都把新子进程指派进去；stop() 时关掉。
        # 非 win32 上恒为 None（本文件不碰 Windows API）。
        self._job = None
        self._job_failed = False  # 建 job 失败过：不再重试，每次起只记一次

    # -- 对外接口 ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            self._stop.clear()
            self.state = "running"
            self._spawn()
            self._watch_thread = threading.Thread(
                target=self._watch, name="child-watch", daemon=True)
            self._watch_thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self.state = "stopped"
        self._kill(timeout=timeout)
        self._close_job()
        if self._watch_thread is not None:
            self._watch_thread.join(timeout=timeout + 2)

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        return {
            "state": self.state,
            "restarts": self.restarts,
            "pid": self.proc.pid if self.proc is not None else None,
            "alive": self.is_alive(),
            "returncode": self.proc.returncode if self.proc is not None else None,
        }

    def restart_with_command(self, command: list[str], *,
                             ready_url: str | None = None,
                             ready_timeout: float = 30.0) -> bool:
        """换命令重启子进程（B1-12：令牌轮换后带新 --auth-key 重启）。

        顺序：stop()（停干净、watch 线程已收）→ 换命令 → start()
        → （给了 ready_url 时）轮询等子进程 /health 返回 200，
        超时返回 False。返回 True 表示新进程已起且已就绪。
        ready_url 用子进程的 /health（stub 与真实 windows-mcp 都有）；
        不给 ready_url 时只保证新进程已起，不等就绪。
        """
        self.stop()
        self.command = command
        self.start()
        if ready_url is None:
            return self.is_alive()
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if not self.is_alive():
                return False
            try:
                with urllib.request.urlopen(ready_url, timeout=2) as resp:
                    if resp.status == 200:
                        return True
            except OSError:
                pass
            time.sleep(0.2)
        return False

    # -- 内部 -------------------------------------------------------------
    def _emit(self, kind: str, text: str) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, text)
            except Exception:
                pass

    def _spawn(self) -> None:
        # Linux 沙箱：独立进程组（killpg 回收的模拟）；Windows：子进程
        # 进 KILL_ON_JOB_CLOSE 的 JobObject（见模块 docstring）。
        kwargs: dict = {}
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(
            self.command, env=self.env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **kwargs)
        self._spawned_at = time.monotonic()
        self._emit("started", f"child pid={self.proc.pid} cmd={' '.join(self.command)}")
        if sys.platform == "win32":
            self._assign_to_job()

    def _assign_to_job(self) -> None:
        """把刚起的子进程放进 KILL_ON_JOB_CLOSE 的 JobObject（win32）。

        主进程无论怎么死（正常 stop、taskkill /F、崩溃），句柄一关，
        系统即回收 job 里的子进程。onefile 的 stub 子进程本身也是
        bootloader + Python 两层：bootloader 解包要几十毫秒以上，
        指派发生在 Popen 返回后几微秒，远在它派生 Python 子进程
        之前；子进程的后代建进程时自动进同一个 job，不会漏。
        建 job / 指派失败时只记事件、不抛错：子进程照常跑，正常
        stop() 路径仍能杀掉它；硬杀主进程才可能残留（日志里看得见）。
        """
        if self._job is None and not self._job_failed:
            self._job = _create_kill_on_close_job()
            if self._job is None:
                self._job_failed = True
                self._emit("job-unavailable",
                           "could not create kill-on-close job object; "
                           "child may survive a hard kill of the parent")
                return
        if self._job is None:
            return
        handle = getattr(self.proc, "_handle", None)
        if handle is None:
            self._emit("job-assign-failed",
                       "no process handle for child; child not in job")
            return
        if not _kernel32.AssignProcessToJobObject(self._job, handle):
            err = _kernel32.GetLastError()
            self._emit("job-assign-failed",
                       f"AssignProcessToJobObject failed err={err}; "
                       "child may survive a hard kill of the parent")

    def _close_job(self) -> None:
        """关 job 句柄（stop() 时）：子进程已先由 _kill() 停掉；万一
        还有残留，句柄一关系统即按 KILL_ON_JOB_CLOSE 回收。"""
        if sys.platform != "win32":
            return
        job, self._job = self._job, None
        if job is not None:
            _kernel32.CloseHandle(job)

    def _kill(self, timeout: float = 10.0) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is not None:
            return
        try:
            if sys.platform != "win32":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                if sys.platform != "win32":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _watch(self) -> None:
        backoff_idx = 0
        while not self._stop.is_set():
            proc = self.proc
            if proc is None:
                return
            try:
                rc = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                continue
            if self._stop.is_set():
                return
            # 意外退出：重启；正常退出（rc==0 且存活够久）不重启。
            lived = time.monotonic() - getattr(self, "_spawned_at", 0)
            if rc == 0 and lived >= MIN_HEALTHY_SECONDS:
                self.state = "stopped"
                self._emit("stopped", f"child exited normally rc=0 after {lived:.1f}s")
                return
            now = time.monotonic()
            self._fail_times = [t for t in self._fail_times
                                if now - t < CRASH_LOOP_WINDOW]
            self._fail_times.append(now)
            if len(self._fail_times) > CRASH_LOOP_MAX:
                self.state = "crash-loop"
                self._emit("crash-loop",
                           f"child crash-loop: {len(self._fail_times)} unexpected exits in 60s, not restarting")
                return
            delay = BACKOFF_SECONDS[min(backoff_idx, len(BACKOFF_SECONDS) - 1)]
            backoff_idx += 1
            self.restarts += 1
            self.state = "restarting"
            self._emit("restarted",
                       f"child exited rc={rc} after {lived:.1f}s, restarting in {delay}s (#{self.restarts})")
            if self._stop.wait(timeout=delay):
                return
            with self._lock:
                if self._stop.is_set():
                    return
                self.state = "running"
                self._spawn()
