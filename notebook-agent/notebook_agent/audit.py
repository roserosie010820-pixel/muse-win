"""统一操作日志 —— B1-11 实现（接口定稿见 B1-9）。

方案 §④口径：
  - 文件审计条目复用 pin 版 MuseLink audit.rs，不重写：
    AuditEntry 字段 ts / client / method / endpoint / authed / root /
    path / code / bytes（另有 search_backend / search_ms 可选）。
    轮转机制照抄 pin rotate_if_needed（pin audit.rs L275；B1-7 复核）：
    文件 >= max_bytes 即轮转，保留 keep 个旧文件（最旧的删掉，
    .1→.2→…→.keep 依次改名，当前文件改名为 .1）。
    LOG_CACHE_LIMIT = 1000（pin 常量，audit.rs L10）。
  - 桌面操作条目全新写（两家原版均未见审计日志模块），字段：
    tool / target / tier / result / approval / duration_ms / error /
    detail；21 处 @mcp.tool 插桩在 stub_child.py（本骨架）与
    windows-mcp.exe（出货）里逐项填，见 B1-11 交回的插桩清单。
  - 两条线汇成一份按时间排的统一日志，工作台日志区、托盘小窗、
    设置页只读这一份（tail(n) / read_all() 读文件本身，不读
    各进程私有的内存缓冲，见下）。

跨进程说明（本骨架 Python 版，入口与子进程是两个进程）：
  - 同一份日志文件由两个进程写：入口（文件线 + 代理层占位条目）
    与子进程（21 处工具插桩的详细条目）。写文件时用 fcntl 锁
    （<path>.lock）串行化“轮转检查 + 追加”这一段，避免一个进程
    在另一个进程轮转时写丢；fcntl 不可用时退化为无锁（出货的
    Rust 壳是单进程写日志，不受此限，B1-12 移植时按 pin 的单进程
    模型写，不用照搬本锁）。
  - seq 由 <path>.seq 共享计数文件统一分配（B1-12）：入口与子进程
    写同一份日志时 seq 全局唯一、单调递增；时间顺序仍以文件行的
    追加顺序为准。seq 文件与日志文件共用同一把 <path>.lock 锁，
    分配与追加在同一锁内完成，不丢号、不重号；seq 文件不可用时
    退化为各写进程私有的计数器（不阻塞写日志）。出货的 Rust 壳
    是单进程写日志，按 pin 的单进程模型写，不用照搬本锁。
  - tail(n) / read_all() 读磁盘文件：托盘小窗（经入口进程读）能
    看见子进程写的条目；重启后旧条目仍在（文件未删），不依赖
    各进程的内存缓冲。

不记什么：不记令牌原文（43 字符 base64url 形状与 mfa_ 形状一律
涂黑，见 redact；与 pin 的 redact_agent_tokens 同规则，标记文字
不同：pin 用 "[已隐藏令牌]"，本骨架用 "<redacted-token>"，B1-12
移植 Rust 壳时按 pin 的标记写）、不记文件内容全文（只记路径与
字节数）、不记打字内容 / 剪贴板内容 / 注册表值（见 B1-11 交回
的“永不记”表，插桩层只传目标描述，不传载荷）。

默认轮转参数（B1-9 的选择）：max_bytes 10MB，keep 5。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass

try:
    import fcntl
except ImportError:  # Windows：本骨架只在 Linux 沙箱跑，出货 Rust 壳不用本锁
    fcntl = None

LOG_CACHE_LIMIT = 1000
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_KEEP = 5

# 43 字符 base64url 形状（令牌、轮换后的旧令牌、mfa_ 引用同理涂黑）。
_TOKEN_SHAPE = re.compile(r"\b[A-Za-z0-9_-]{43}\b")
_MFA_SHAPE = re.compile(r"\bmfa_[A-Za-z0-9_-]+\b")

# 读文件尾部时每次向前读的块大小（tail 用；日志文件轮转后 <= 10MB+一行）。
_TAIL_CHUNK = 65536


def redact(text: str) -> str:
    """涂黑日志文本里的令牌形状字符串；绝不把令牌原文写进日志。"""
    text = _MFA_SHAPE.sub("<redacted-token>", text)
    return _TOKEN_SHAPE.sub("<redacted-token>", text)


@dataclass
class AuditEntry:
    """统一日志条目。文件线字段与 pin audit.rs 一字相同；桌面线
    扩展字段（tool/target/tier/result/approval/duration_ms/error/
    detail）由 21 处插桩填。"""

    ts: str  # ISO-8601 UTC，如 2026-12-01T15:30:00Z
    client: str  # 调用方标识（muse / tray / setup）
    method: str  # GET / POST / tools/call / view / system 等
    endpoint: str | None = None
    authed: bool = False
    root: str | None = None
    path: str | None = None
    code: int = 0
    bytes: int | None = None
    # ---- 桌面线扩展字段（B1-11；文件线不填）----
    tool: str | None = None
    target: str | None = None  # 目标描述（坐标/标签/路径），永不含载荷内容
    tier: int | None = None  # 1 只读 / 2 交互 / 3 破坏性
    result: str | None = None  # success / failed / denied / approval-blocked
    approval: str | None = None  # 审批记录：谁点的批、几点批的（只记标识，不记令牌）
    duration_ms: float | None = None  # 工具执行耗时（毫秒）
    error: str | None = None  # 失败/被拒的完整报错原文（已涂黑）
    detail: dict | None = None  # 结构化补充（如 Snapshot 的元素计数）
    kind: str = "file"  # file | desktop | system


def _now_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class _FileLock:
    """跨进程文件锁（<path>.lock）；fcntl 不可用时退化为无操作。"""

    def __init__(self, lock_path: str):
        self.lock_path = lock_path
        self._fd = None

    def __enter__(self):
        if fcntl is None:
            return self
        try:
            self._fd = open(self.lock_path, "a")
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except OSError:
            self._fd = None
        return self

    def __exit__(self, *exc):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                self._fd.close()
            except OSError:
                pass
            self._fd = None
        return False


class UnifiedLog:
    """统一日志：内存有界缓冲（LOG_CACHE_LIMIT）+ 文件追加 + 轮转。

    轮转照抄 pin rotate_if_needed：文件 >= max_bytes 时，最旧的
    .keep 删掉，.1→.2→… 依次改名，当前文件改名为 .1。
    """

    def __init__(self, path: str, max_bytes: int = DEFAULT_MAX_BYTES,
                 keep: int = DEFAULT_KEEP):
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()
        self._seq = 0
        self._buffer: list[dict] = []
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def record(self, entry: AuditEntry) -> dict:
        """写一条；返回带序号的记录字典（UI 订阅按序号补齐，见 pin audit.rs）。

        None 值的可选字段不进文件（与 pin 的 skip_serializing_if
        同款做法），只留有值的字段；seq 由 <path>.seq 共享计数文件
        统一分配（B1-12；见模块 docstring），与追加在同一把锁内完成。
        """
        with self._lock:
            fields = {key: value for key, value in asdict(entry).items()
                      if value is not None}
            with _FileLock(self.path + ".lock"):
                seq = self._next_seq_locked()
                row = {"seq": seq, **fields}
                line = redact(json.dumps(row, ensure_ascii=False))
                self._rotate_if_needed()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            self._buffer.append(json.loads(line))
            if len(self._buffer) > LOG_CACHE_LIMIT:
                self._buffer = self._buffer[-LOG_CACHE_LIMIT:]
            return row

    def _next_seq_locked(self) -> int:
        """在 _FileLock 内分配下一个 seq（调用方须已持锁）。

        读 <path>.seq → +1 → 写回；seq 文件不存在或内容坏了时
        从 0 起算。写失败时退化为进程内计数（self._seq），不阻塞
        写日志；两个写进程各退化时可能重号——时间顺序仍以文件行
        的追加顺序为准，不以 seq 为准。
        """
        seq_path = self.path + ".seq"
        try:
            try:
                with open(seq_path, "r", encoding="utf-8") as f:
                    n = int((f.read() or "0").strip())
            except (OSError, ValueError):
                n = 0
            n += 1
            with open(seq_path, "w", encoding="utf-8") as f:
                f.write(str(n))
            self._seq = n
            return n
        except OSError:
            self._seq += 1
            return self._seq

    def record_file(self, *, client: str, method: str, endpoint: str,
                    authed: bool, root: str | None = None,
                    path: str | None = None, code: int = 0,
                    nbytes: int | None = None) -> dict:
        return self.record(AuditEntry(
            ts=_now_ts(), client=client, method=method, endpoint=endpoint,
            authed=authed, root=root, path=path, code=code, bytes=nbytes,
            kind="file",
        ))

    def record_desktop(self, *, client: str, tool: str,
                       target: str | None = None, tier: int | None = None,
                       result: str = "success", code: int = 0,
                       approval: str | None = None,
                       duration_ms: float | None = None,
                       error: str | None = None,
                       detail: dict | None = None) -> dict:
        """桌面线条目（B1-11 完整形态）。入口代理层自 B1-12 起不再记
        桌面线占位条目（B1-11 §七：去掉入口侧 record_desktop 占位
        调用，只留文件审计 + 子进程插桩）；21 处工具插桩传全套
        （target/tier/duration_ms/error/detail/approval）。入口只在
        子进程没见到的调用上记桌面线条目：approval-blocked（被拒，
        没转发）、failed 502（子进程连不上）、denied（无法定级）。"""
        return self.record(AuditEntry(
            ts=_now_ts(), client=client, method="tools/call",
            endpoint="/desktop/mcp", authed=True, code=code,
            tool=tool, target=target, tier=tier, result=result,
            approval=approval, duration_ms=duration_ms, error=error,
            detail=detail, kind="desktop",
        ))

    def record_system(self, *, text: str, code: int = 0) -> dict:
        """系统事件（子进程起停、重启、令牌轮换等），kind=system。"""
        return self.record(AuditEntry(
            ts=_now_ts(), client="supervisor", method="system",
            endpoint=None, authed=False, code=code, kind="system",
            result=text,
        ))

    def record_view(self, *, client: str, scope: str = "tail",
                    count: int | None = None) -> dict:
        """日志查看本身也要记一条（方案 §④）：谁看了日志、看了
        哪一段（tail 全量 / 最近 n 条）。B1-14 的日志查看入口调用；
        本单只提供方法，不接路由。"""
        what = f"log-view:{scope}" + (f":{count}" if count is not None else "")
        return self.record(AuditEntry(
            ts=_now_ts(), client=client, method="view",
            endpoint="/agent/v1/log", authed=True, code=200,
            kind="system", result=what,
        ))

    def tail(self, n: int = 100) -> list[dict]:
        """最近 n 条。读磁盘文件本身（不是本进程的内存缓冲），所以
        能看见另一个进程（子进程）写的条目，重启后旧条目仍在。
        文件读不到时退回内存缓冲。"""
        lines = self._read_last_lines(n)
        if lines:
            out = []
            for ln in lines:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
            return out
        with self._lock:
            return list(self._buffer[-n:])

    def read_all(self) -> list[dict]:
        """当前日志文件的全部条目（按文件顺序 = 时间顺序；坏行跳过）。
        供 B1-14 设置页翻全量与测试验收用；轮转掉的旧文件（.1…）不在内。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return []
        out = []
        for ln in lines:
            if not ln.strip():
                continue
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out

    def _read_last_lines(self, n: int) -> list[str]:
        """从文件尾部倒读最近 n 行（坏行不处理，调用方跳过）。"""
        try:
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                data = b""
                pos = size
                while pos > 0 and data.count(b"\n") <= n:
                    step = min(_TAIL_CHUNK, pos)
                    pos -= step
                    f.seek(pos)
                    data = f.read(step) + data
        except OSError:
            return []
        lines = data.split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()
        return [ln.decode("utf-8", "replace") for ln in lines[-n:]]

    def _rotate_if_needed(self) -> None:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.max_bytes:
            return
        oldest = f"{self.path}.{self.keep}"
        if os.path.exists(oldest):
            os.remove(oldest)
        for n in range(self.keep - 1, 0, -1):
            src, dst = f"{self.path}.{n}", f"{self.path}.{n + 1}"
            if os.path.exists(src):
                os.rename(src, dst)
        os.rename(self.path, f"{self.path}.1")
