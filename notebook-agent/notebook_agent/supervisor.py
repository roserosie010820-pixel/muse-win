"""受管子进程监管 —— 主进程管子进程的起停、挂了重启、回收干净。

方案 §②口径：桌面操作以受管子进程方式内嵌 Windows-MCP；
子进程只听本机 loopback；主进程管起停，子进程挂了主进程负责重启，
并在托盘小窗报状态（状态上报走 UnifiedLog.record_system()，
托盘读日志，B1-14）。

回收机制（平台相关，分开写死）：
  - Windows（出货形态，B2 真机验）：子进程放进一个 JobObject，
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE——主进程退出时子进程
    必被系统回收。机制已由 C1 spike 的 supervisor_check.py 在
    GitHub Actions Windows runner 上实测通过（retry 步四项全 PASS，
    含 jobobject-kill-on-close: PASS，见 B1-spike-结论-GH-Actions.md）。
    Rust 出货实现用 win32job AssignProcessToJobObject，本文件
    不模拟 Windows API。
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
        # Linux 沙箱：独立进程组（killpg 回收的模拟）；Windows 出货形态
        # 用 JobObject（见模块 docstring），由 Rust 壳实现，不在本文件。
        kwargs: dict = {}
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(
            self.command, env=self.env, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **kwargs)
        self._spawned_at = time.monotonic()
        self._emit("started", f"child pid={self.proc.pid} cmd={' '.join(self.command)}")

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
