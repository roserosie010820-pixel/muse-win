"""统一入口 —— 一个入口、一个令牌、两条线（方案 §②）。

绑定面（写死，不可配）：
  - 只绑 127.0.0.1（常量 BIND_HOST；非 loopback 绑定拒绝启动——
    沿用 pin 版 service.rs L757 `TcpListener::bind(("127.0.0.1", port))`；
    出货时 Tailscale Serve 在 127.0.0.1:18790 前终结 TLS，只走内网）。
  - 端口：port_override（CLI --port / 环境变量 NOTEBOOK_AGENT_PORT）
    > config.port > profile 默认（生产 18790 / 开发 18795）。
    与 pin 版一致：config.rs L9 DEFAULT_PORT = 18790；
    profile.rs default_port()：开发态 18795，否则 18790（B1-7 已核）。

路由（路径分发，调用方只认一个地址、一个令牌）：
  - GET  /api/health            免鉴权、免白名单，只返回 {"status":"ok"}
                                （沿用 pin /health：只证明“服务在”，
                                不返回任何数据）。
  - GET  /agent/v1/roots        文件线（muse-file-bridge v0.3 协议）
  - GET  /agent/v1/list?root=&path=
  - GET  /agent/v1/read?root=&path=[&raw=1]
  - POST /agent/v1/write        {root, path, content}
  - POST /agent/v1/mkdir        {root, path}
  - POST /agent/v1/search       {root, query}（B1-9：文件名子串搜索；
                                Everything 索引语义不在 B1-9 范围）
  - GET  /agent/v1/locations/desktop
  - POST /desktop/mcp           桌面线：JSON-RPC 代理到子进程
                                （initialize / tools/list / tools/call）
  - /api/list 等 legacy 路由默认不启用（pin 默认行为：
    legacy_routes_are_not_found_until_explicitly_enabled）。
  - /agent/v1/exec 不暴露（B1-10 待定：Shell 执行走桌面线
    PowerShell 工具还是保留 MuseLink exec 端口，由 B1-10 定）。

校验顺序（一次校验，进任何一条线之前）：
  1. allowlist：对端 IP 须在 allowlist 内（默认仅 127.0.0.1/32；
     配置可加 Tailscale /32 条目），否则 403。
     诚实注记：Tailscale Serve 在前时，入口看到的对端是 loopback；
     Tailnet 成员身份由 Serve 本身 enforcement（只走内网、不开
     Funnel）；桌面子进程的 allowlist "127.0.0.1/32" 是硬边界。
  2. 令牌：check_auth_header（Bearer 前缀 + 常数时间比较），
     不过直接 401，不进任何一条线。
  3. 文件线再过 roots ACL + path_guard（见 path_guard.py）。
  4. 桌面线 FileSystem 工具的路径参数须落在授权根内（B2-7 风险 1：
     入口侧强制；相对路径按真实工具语义从桌面目录解析，见
     resolve_desktop_fs_path；根外路径、缺失路径、ADS、保留设备名
     一律 403，不转发；ACL 检查在 tier3 审批门之前——批不掉 ACL）。
  5. 轮换门（B2-7 风险 2）：ServiceHandle.rotate_token() 全程持有
     rotation_lock；桌面线转发前先拿锁（拿不到等
     rotation_wait_timeout 秒，超时 503），不把新令牌发给还拿旧
     key 的子进程。

每条请求都记统一日志（audit.UnifiedLog；桌面线只留文件审计 +
子进程 21 处插桩的详细条目，入口自 B1-12 起不再记桌面线占位条目，
见 _handle_desktop_proxy；B1-11 §七）。令牌原文绝不进日志
（audit.redact）。
"""
from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import secrets
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import path_guard
from . import token as token_mod
from .audit import UnifiedLog

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 18790
DEV_PORT = 18795


class AllowlistError(ValueError):
    """白名单配置非法：拒绝启动，消息即托盘小窗要报的原因。"""


class ConfigError(ValueError):
    """入口配置非法（授权目录等）：拒绝启动，消息即托盘小窗要报的原因。"""


def validate_allowlist(entries: list[str]) -> list:
    """白名单校验（方案 §③硬性校验：格式非法一律拒收，不降级）。

    只认 IP / CIDR 格式：每项须能解析为 IP 或 CIDR；解析不了的
    （主机名、乱写、空串）即非法。另硬性拒绝 0.0.0.0/0（方案 §③：
    不放整个网段、不放 0.0.0.0/0）。空表也拒（等于谁都连不上，
    配置一定写错了）。返回解析后的网络对象列表。
    """
    if not entries:
        raise AllowlistError("allowlist 为空：至少须放一条（默认 127.0.0.1/32）")
    parsed = []
    bad = []
    for raw in entries:
        try:
            net = ipaddress.ip_network(str(raw).strip(), strict=False)
        except ValueError:
            bad.append(str(raw))
            continue
        if str(net) == "0.0.0.0/0":
            bad.append(f"{raw}（不允许放 0.0.0.0/0）")
            continue
        parsed.append(net)
    if bad:
        raise AllowlistError(
            "allowlist 格式非法，拒绝启动："
            + "；".join(bad)
            + "（只接受 IP / CIDR 格式）")
    return parsed


def validate_roots(roots: dict) -> None:
    """授权目录校验（方案 §③硬性校验）：每个根须存在且是真实目录。

    不存在 / 不是目录的根即拒收，不降级、不放行、不事后补。
    调用方（安装器 / B1-12）须先建好目录再起服务。
    """
    bad = []
    for alias, entry in (roots or {}).items():
        path = (entry or {}).get("path", "")
        if not path or not os.path.isdir(path):
            bad.append(f"{alias}={path!r}（不存在或不是目录）")
    if bad:
        raise ConfigError(
            "授权目录不存在或不是真实目录，拒绝启动："
            + "；".join(bad))


# ---------------------------------------------------------------------------
# 三级分级（方案 §③；工具分级对照 winremote-mcp tiers.py，B1-4 已核）
#
# 桌面线 21 个工具（pin 版 Windows-MCP tools/*.py 的 @mcp.tool，
# B1-9 已逐项对过原文）按操作性质分级；带 mode 参数的工具按 mode
# 再分（mode 未知 / 缺失时分级为 None = 拒绝，宁可错杀不放行）：
#   tier1 只读：Snapshot / Screenshot / ControlStatus / DisplayInventory /
#     Notification / Wait / WaitFor；Clipboard.get、FileSystem.read/list/
#     search/info、Process.list、Registry.get/list。
#   tier2 交互：Click / Type / Move / Scroll / Shortcut / MultiEdit /
#     MultiSelect / Scrape；Clipboard.set、FileSystem.write/copy/move。
#   tier3 破坏性：App / PowerShell；FileSystem.delete、Process.kill、
#     Registry.set/delete。
# 文件线：list/read/search = tier1，write/mkdir = tier2；文件线不设
# 删除端点（删文件只走桌面线 FileSystem.delete，tier3 审批）。
# ---------------------------------------------------------------------------
TIER1_TOOLS = frozenset({
    "ControlStatus", "DisplayInventory", "Notification", "Screenshot",
    "Snapshot", "Wait", "WaitFor",
})
TIER2_TOOLS = frozenset({
    "Click", "Move", "MultiEdit", "MultiSelect", "Scrape", "Scroll",
    "Shortcut", "Type",
})
TIER3_TOOLS = frozenset({"App", "PowerShell"})

# 带 mode 的工具：mode → tier（mode 不在表里即未知，拒绝）。
MODE_TIERS = {
    "Clipboard": {"get": 1, "set": 2},
    "FileSystem": {"read": 1, "list": 1, "search": 1, "info": 1,
                   "write": 2, "copy": 2, "move": 2, "delete": 3},
    "Process": {"list": 1, "kill": 3},
    "Registry": {"get": 1, "list": 1, "set": 3, "delete": 3},
}


def classify_desktop_tool(name: str, arguments: dict | None) -> int | None:
    """桌面工具调用定级：返回 1 / 2 / 3；未知工具或未知 mode 返回 None。

    None = 无法定级，入口拒绝转发（403），不猜、不放行。
    """
    if name in TIER1_TOOLS:
        return 1
    if name in TIER2_TOOLS:
        return 2
    if name in TIER3_TOOLS:
        return 3
    modes = MODE_TIERS.get(name)
    if modes is None:
        return None
    mode = (arguments or {}).get("mode")
    return modes.get(mode)  # mode 缺失或不在表里 → None（拒绝）


def approval_target(name: str, arguments: dict | None) -> str:
    """审批绑定目标：工具名 + mode + 关键路径参数。

    审批单只对同一工具、同一目标有效（批了删 A 文件不能拿去删 B 文件）。
    """
    args = arguments or {}
    mode = args.get("mode", "")
    key = args.get("path") or args.get("name") or args.get("pid") or ""
    parts = [name]
    if mode:
        parts.append(str(mode))
    if key:
        parts.append(str(key))
    return ":".join(parts)


# ---------------------------------------------------------------------------
# 桌面线 FileSystem 路径检查（B2-7 风险 1：入口侧强制）
#
# 为什么是入口侧、不是“把 roots 传给子进程”：
#   真实子进程 windows-mcp.exe 是第三方二进制，不认 roots——把 roots
#   传给它无法强制，只在沙箱 stub 上生效等于假修。子进程只通过入口
#    reachable（loopback + 统一令牌 + allowlist，B1-10 定稿②），
#   入口是唯一边界，在这里强制对 stub 与真实子进程同样生效。
#   Rust 壳移植（B2-13）须在代理层原样照搬本节规则。
#
# 路径语义按真实工具原文（pin tools/filesystem.py L13-22 + L55-58）：
#   _resolve_path：`~` 开头 → home；相对路径 → 接在桌面目录后
#   （default_dir = platformdirs user_desktop_dir()）；绝对路径原样；
#   destination 同样解析。入口的 desktop_dir 即该桌面目录。
# ---------------------------------------------------------------------------
# FileSystem mode →（路径参数，需要的操作）。search 的 pattern 是
# glob 表达式不是路径，不进检查；write 的 content 是文件内容，不进检查。
DESKTOP_FS_PATH_ARGS = {
    "read": (("path", "read"),),
    "list": (("path", "read"),),
    "search": (("path", "read"),),
    "info": (("path", "read"),),
    "write": (("path", "write"),),
    "copy": (("path", "read"), ("destination", "write")),
    "move": (("path", "read"), ("destination", "write")),
    "delete": (("path", "write"),),
}

ROTATION_WAIT_TIMEOUT = 35.0  # 轮换门等待上限（秒；rotate 默认 ready 30 秒 + 5 秒余量）


def resolve_desktop_fs_path(path: str, desktop_dir: str) -> str:
    """按真实 FileSystem 工具的 _resolve_path 语义解析路径。

    `~` 开头 → home；相对路径 → 接在桌面目录后；绝对路径 → 原样。
    另显性识别 Windows 绝对路径（盘符 `X:` / UNC `\\\\`）：在 Linux
    沙箱上 os.path.isabs 认不出它们，显性识别后一律按绝对路径处理，
    后续 containment 在非 Windows 平台上自然不通过（fail closed），
    不静默拼到桌面目录后。

    返回值分隔符统一为 "/"（平台无关）：Windows 上 normpath 会出
    反斜杠，调用方做字符串比较会跨平台不一致（CI 运行 #1 的失败 5），
    这里归一化；containment 检查内部仍走 os.path 机制（_check_within_roots
    会再 normpath），不受影响。
    """
    if path == "~" or path.startswith("~/") or path.startswith("~\\"):
        path = os.path.expanduser(path)
    if os.path.isabs(path):
        return os.path.normpath(path).replace(os.sep, "/")
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return os.path.normpath(path).replace(os.sep, "/")  # Windows 盘符绝对路径
    if path.startswith("\\\\"):
        return os.path.normpath(path).replace(os.sep, "/")  # Windows UNC 绝对路径
    return os.path.normpath(os.path.join(desktop_dir, path)).replace(os.sep, "/")


def _check_within_roots(roots: dict, target_abs: str, operation: str) -> str | None:
    """目标绝对路径须落在某个对应操作被允许的授权根内。

    返回 None 表示通过；返回错误串表示拒绝。先找包含它的根（不同
    盘符 / 混用绝对相对时 commonpath 抛 ValueError，按不在此根内
    处理）；找到后再过 pin 路径规则（ADS / 保留设备名 / 尾点空格），
    违规即拒（错误串与 pin 版一字相同）。
    """
    target = os.path.normpath(target_abs)
    for _alias, entry in (roots or {}).items():
        if not entry.get(operation, False):
            continue
        root = os.path.normpath(entry.get("path", "") or "")
        if not root:
            continue
        try:
            common = os.path.commonpath([root, target])
        except ValueError:
            continue  # 不同盘符 / 混用绝对相对：不在此根内
        if common != root:
            continue
        rel = os.path.relpath(target, root)
        try:
            path_guard.validate_relative(rel)
        except path_guard.PathGuardError as e:
            return str(e)
        return None
    return "path outside authorized roots"


def check_desktop_fs_paths(roots: dict, desktop_dir: str, name: str,
                           arguments: dict | None) -> str | None:
    """桌面线 FileSystem 调用路径检查（B2-7 风险 1）。

    返回 None 表示通过；返回错误串表示拒绝（入口 403，不转发）。
    只查 FileSystem 工具（Registry 的 path 是注册表键，不是文件
    系统路径，不进本检查）；未知 mode 由定级门拒绝（tier None），
    这里不重复判。缺失路径参数、相对路径解析后逃出、根外路径、
    pin 规则违规一律拒绝。
    """
    if name != "FileSystem":
        return None
    spec = DESKTOP_FS_PATH_ARGS.get((arguments or {}).get("mode"))
    if spec is None:
        return None  # 未知 mode：定级门已拒绝（tier None → 403）
    for arg, operation in spec:
        value = (arguments or {}).get(arg)
        if not isinstance(value, str) or value == "":
            return f"FileSystem missing path argument: {arg}"
        resolved = resolve_desktop_fs_path(value, desktop_dir)
        err = _check_within_roots(roots, resolved, operation)
        if err is not None:
            return err
    return None


APPROVAL_TTL_SECONDS = 120  # pin exec_runtime.rs APPROVAL_TTL（L23）原样


class ApprovalManager:
    """三级操作本地审批（方案 §③/§⑦③）。

    流程（单次有效、超时按拒绝算）：
      1. 入口收到 tier3 调用 → request() 建一条 pending，返回审批 id，
         调用不执行（403 approval required）。
      2. 本地用户在托盘弹窗点“允许” → approve(id)；点“拒绝” → deny(id)。
         沙箱里没有托盘，测试直接调这两个方法模拟本地用户点批。
         远端调用方（Muse）永远不能自己批自己的 tier3 调用——批准
         接口只在进程内，不暴露为 HTTP 端点（B1-14 的托盘同进程调用）。
      3. 调用方重发同一调用并带 _approval_id → consume() 校验：
         已批准 + 未过期 + 工具与目标一致，才放行；放行即消耗（单次有效）。
      4. 超过 APPROVAL_TTL_SECONDS 无人点 → 按拒绝算（consume 失败）。

    审批记录（谁点的批、几点批的）写进统一日志的 approval 字段（B1-11
    的 record_desktop 形态，本单只传值）。
    """

    def __init__(self, ttl_seconds: int = APPROVAL_TTL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}

    def request(self, *, tool: str, target: str, tier: int,
                client: str) -> str:
        """建一条待审批，返回审批 id。"""
        approval_id = secrets.token_hex(4)
        with self._lock:
            self._pending[approval_id] = {
                "tool": tool, "target": target, "tier": tier,
                "client": client, "status": "pending",
                "approver": None, "decided_at": None,
                "expires_at": time.monotonic() + self.ttl_seconds,
            }
        return approval_id

    def _sweep(self, rec: dict) -> str:
        if rec["status"] == "pending" and time.monotonic() > rec["expires_at"]:
            rec["status"] = "expired"
        return rec["status"]

    def status(self, approval_id: str) -> str | None:
        """审批状态：pending / approved / denied / expired / used；无此 id 返回 None。"""
        with self._lock:
            rec = self._pending.get(approval_id)
            if rec is None:
                return None
            return self._sweep(rec)

    def approve(self, approval_id: str, approver: str = "local-user") -> bool:
        """本地用户点“允许”。只有 pending 且未过期的才能批。"""
        with self._lock:
            rec = self._pending.get(approval_id)
            if rec is None or self._sweep(rec) != "pending":
                return False
            rec["status"] = "approved"
            rec["approver"] = approver
            rec["decided_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return True

    def deny(self, approval_id: str, approver: str = "local-user") -> bool:
        """本地用户点“拒绝”。只有 pending 且未过期的才能拒。"""
        with self._lock:
            rec = self._pending.get(approval_id)
            if rec is None or self._sweep(rec) != "pending":
                return False
            rec["status"] = "denied"
            rec["approver"] = approver
            rec["decided_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return True

    def consume(self, approval_id: str, *, tool: str, target: str) -> bool:
        """校验并消耗一次批准：已批准 + 未过期 + 工具与目标一致才放行。

        放行即标记 used，同一审批 id 不能用第二次。
        """
        with self._lock:
            rec = self._pending.get(approval_id)
            if rec is None or self._sweep(rec) != "approved":
                return False
            if rec["tool"] != tool or rec["target"] != target:
                return False
            rec["status"] = "used"
            return True

CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".svg": "image/svg+xml", ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jsonl": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8", ".zip": "application/zip",
}


def resolve_port(*, config_port: int | None, port_override: int | None,
                 profile: str) -> int:
    """端口取值：override > config.port > profile 默认（pin 行为）。"""
    if port_override is not None:
        return port_override
    if config_port is not None:
        return config_port
    return DEV_PORT if profile == "development" else DEFAULT_PORT


class EntryConfig:
    """入口配置（由 main.py 从 config.json + CLI 组装）。

    构造时即做硬性校验（方案 §③）：白名单格式非法、授权目录不
    存在或不是真实目录、令牌形状非法，一律抛错拒绝启动，不降级。
    抛出的 AllowlistError / ConfigError / ValueError 消息即托盘
    小窗要报的原因（B1-14 呈现；沙箱里见 stderr）。
    """

    def __init__(self, *, token: str, port: int, child_port: int,
                 roots: dict, allowlist: list[str], log: UnifiedLog,
                 client_name: str = "muse", token_store=None,
                 desktop_dir: str | None = None,
                 rotation_wait_timeout: float = ROTATION_WAIT_TIMEOUT):
        if token_store is not None:
            self.token_store = token_store
            self.token = token_store.current()
        else:
            self.token_store = None
            self.token = token
        if self.token is not None and not token_mod.is_valid_shape(self.token):
            raise ValueError("token has invalid shape, refusing to start")
        self.port = port
        self.child_port = child_port
        validate_roots(roots)  # 授权目录不存在或不是真实目录 → 拒绝启动
        self.roots = roots  # alias -> {"path": str, "read": bool, "write": bool}
        self.allowlist = validate_allowlist(allowlist)  # 格式非法 → 拒绝启动
        self.log = log
        self.client_name = client_name
        self.approvals = ApprovalManager()  # 三级操作本地审批（方案 §③）
        # 桌面目录（B2-7 风险 1）：真实 FileSystem 工具的相对路径按
        # platformdirs user_desktop_dir() 解析；骨架默认取第一个授权
        # 根（与 /agent/v1/locations/desktop 取首根的口径一致）。
        # 出货时安装器须把真实桌面目录传进来（Rust 壳同款要求）。
        # 无根时为空串：相对路径无法解析，一律拒绝（fail closed）。
        if desktop_dir is not None:
            self.desktop_dir = desktop_dir
        else:
            first = next(iter(roots.values()), None)
            self.desktop_dir = (first or {}).get("path", "") or ""
        # 轮换门（B2-7 风险 2）：rotate_token() 全程持有本锁；桌面线
        # 转发前先拿锁，拿不到等 rotation_wait_timeout 秒，超时 503。
        self.rotation_lock = threading.Lock()
        self.rotation_wait_timeout = rotation_wait_timeout

    def current_token(self) -> str | None:
        """当前有效令牌：接 TokenStore 时每次现取（轮换/吊销立即生效），
        否则返回构造时传入的令牌。"""
        if self.token_store is not None:
            return self.token_store.current()
        return self.token


def make_handler(cfg: EntryConfig):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        # -- 通用 ------------------------------------------------------
        def _send(self, code: int, body: bytes,
                  content_type: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _read_json_body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw or b"{}")
            except (ValueError, OSError):
                return {}

        def _peer_ip(self) -> str:
            return self.client_address[0]

        def _allowlist_ok(self) -> bool:
            try:
                ip = ipaddress.ip_address(self._peer_ip())
            except ValueError:
                return False
            return any(ip in net for net in cfg.allowlist)

        def _authed(self) -> bool:
            token = cfg.current_token()
            if token is None:
                return False  # 令牌已吊销：任何鉴权调用一律 401
            return token_mod.check_auth_header(
                self.headers.get("Authorization"), token)

        def _audit(self, *, method: str, endpoint: str, authed: bool,
                   code: int, root: str | None = None,
                   path: str | None = None, nbytes: int | None = None) -> None:
            cfg.log.record_file(client=cfg.client_name, method=method,
                                endpoint=endpoint, authed=authed, root=root,
                                path=path, code=code, nbytes=nbytes)

        def _require_entry(self, endpoint: str):
            """入口两道门：allowlist → 令牌。返回 None 表示通过，
            否则返回已发送的 (code, error)。"""
            if not self._allowlist_ok():
                self._send_json(403, {"error": "Forbidden: client not in allowlist"})
                self._audit(method=self.command, endpoint=endpoint,
                            authed=False, code=403)
                return (403, "allowlist")
            if not self._authed():
                self._send_json(401, {"error": "unauthorized"})
                self._audit(method=self.command, endpoint=endpoint,
                            authed=False, code=401)
                return (401, "unauthorized")
            return None

        def _root_entry(self, alias: str, operation: str):
            """roots ACL：别名须存在，且该操作（read/write）须被允许。"""
            entry = cfg.roots.get(alias)
            if entry is None:
                return None, (404, "unknown root")
            if not entry.get(operation, False):
                return None, (403, f"root {alias} does not allow {operation}")
            return entry, None

        # -- 路由 ------------------------------------------------------
        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/health":
                # 免鉴权、免白名单；只返回“服务在”，不返回任何数据。
                return self._send_json(200, {"status": "ok"})
            gate = self._require_entry(path)
            if gate is not None:
                return
            qs = parse_qs(parsed.query)
            q = {k: v[0] for k, v in qs.items()}
            if path == "/agent/v1/roots":
                return self._handle_roots()
            if path == "/agent/v1/list":
                return self._handle_list(q)
            if path == "/agent/v1/read":
                return self._handle_read(q)
            if path == "/agent/v1/locations/desktop":
                return self._handle_desktop_location()
            self._send_json(404, {"error": "not found"})
            self._audit(method="GET", endpoint=path, authed=True, code=404)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path
            gate = self._require_entry(path)
            if gate is not None:
                return
            if path == "/agent/v1/write":
                return self._handle_write(self._read_json_body())
            if path == "/agent/v1/mkdir":
                return self._handle_mkdir(self._read_json_body())
            if path == "/agent/v1/search":
                return self._handle_search(self._read_json_body())
            if path == "/desktop/mcp":
                return self._handle_desktop_proxy()
            self._send_json(404, {"error": "not found"})
            self._audit(method="POST", endpoint=path, authed=True, code=404)

        # -- 文件线（muse-file-bridge v0.3：roots/list/read/write/mkdir/search）
        def _handle_roots(self):
            roots = {
                op: sorted(a for a, e in cfg.roots.items() if e.get(op))
                for op in ("search", "read", "write")
            }
            self._send_json(200, {"version": "1", "roots": roots})
            self._audit(method="GET", endpoint="/agent/v1/roots",
                        authed=True, code=200)

        def _handle_list(self, q: dict):
            alias, rel = q.get("root", ""), q.get("path", "")
            entry, err = self._root_entry(alias, "read")
            if err is not None:
                code, msg = err
                self._send_json(code, {"error": msg})
                return self._audit(method="GET", endpoint="/agent/v1/list",
                                   authed=True, code=code, root=alias, path=rel)
            try:
                target = path_guard.resolve_within(entry["path"], rel)
            except path_guard.PathGuardError as e:
                self._send_json(403, {"error": str(e)})
                return self._audit(method="GET", endpoint="/agent/v1/list",
                                   authed=True, code=403, root=alias, path=rel)
            if not os.path.isdir(target):
                self._send_json(404, {"error": "not a directory"})
                return self._audit(method="GET", endpoint="/agent/v1/list",
                                   authed=True, code=404, root=alias, path=rel)
            items = []
            for name in sorted(os.listdir(target)):
                full = os.path.join(target, name)
                items.append({"name": name,
                              "type": "dir" if os.path.isdir(full) else "file",
                              "size": os.path.getsize(full)})
            self._send_json(200, {"root": alias, "path": rel, "items": items})
            self._audit(method="GET", endpoint="/agent/v1/list", authed=True,
                        code=200, root=alias, path=rel)

        def _handle_read(self, q: dict):
            alias, rel = q.get("root", ""), q.get("path", "")
            entry, err = self._root_entry(alias, "read")
            if err is not None:
                code, msg = err
                self._send_json(code, {"error": msg})
                return self._audit(method="GET", endpoint="/agent/v1/read",
                                   authed=True, code=code, root=alias, path=rel)
            try:
                target = path_guard.resolve_within(entry["path"], rel)
            except path_guard.PathGuardError as e:
                self._send_json(403, {"error": str(e)})
                return self._audit(method="GET", endpoint="/agent/v1/read",
                                   authed=True, code=403, root=alias, path=rel)
            if not os.path.isfile(target):
                self._send_json(404, {"error": "not a file"})
                return self._audit(method="GET", endpoint="/agent/v1/read",
                                   authed=True, code=404, root=alias, path=rel)
            with open(target, "rb") as f:
                data = f.read()
            st = os.stat(target)
            etag = f"{st.st_size}-{st.st_mtime_ns}"
            ctype = CONTENT_TYPES.get(
                os.path.splitext(target)[1].lower(), "application/octet-stream")
            raw = q.get("raw") in ("1", "true", "True", "TRUE")
            if raw or not _is_text(data):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-File-Etag", etag)
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send_json(200, {"root": alias, "path": rel,
                                      "content": data.decode("utf-8"),
                                      "etag": etag})
            self._audit(method="GET", endpoint="/agent/v1/read", authed=True,
                        code=200, root=alias, path=rel, nbytes=len(data))

        def _handle_write(self, body: dict):
            alias, rel = body.get("root", ""), body.get("path", "")
            entry, err = self._root_entry(alias, "write")
            if err is not None:
                code, msg = err
                self._send_json(code, {"error": msg})
                return self._audit(method="POST", endpoint="/agent/v1/write",
                                   authed=True, code=code, root=alias, path=rel)
            try:
                target = path_guard.resolve_within(entry["path"], rel)
            except path_guard.PathGuardError as e:
                self._send_json(403, {"error": str(e)})
                return self._audit(method="POST", endpoint="/agent/v1/write",
                                   authed=True, code=403, root=alias, path=rel)
            content = body.get("content")
            if content is None:
                self._send_json(400, {"error": "content is required"})
                return self._audit(method="POST", endpoint="/agent/v1/write",
                                   authed=True, code=400, root=alias, path=rel)
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            os.makedirs(os.path.dirname(target) or entry["path"], exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
            self._send_json(200, {"root": alias, "path": rel, "bytes": len(data)})
            self._audit(method="POST", endpoint="/agent/v1/write", authed=True,
                        code=200, root=alias, path=rel, nbytes=len(data))

        def _handle_mkdir(self, body: dict):
            alias, rel = body.get("root", ""), body.get("path", "")
            entry, err = self._root_entry(alias, "write")
            if err is not None:
                code, msg = err
                self._send_json(code, {"error": msg})
                return self._audit(method="POST", endpoint="/agent/v1/mkdir",
                                   authed=True, code=code, root=alias, path=rel)
            try:
                target = path_guard.resolve_within(entry["path"], rel)
            except path_guard.PathGuardError as e:
                self._send_json(403, {"error": str(e)})
                return self._audit(method="POST", endpoint="/agent/v1/mkdir",
                                   authed=True, code=403, root=alias, path=rel)
            os.makedirs(target, exist_ok=True)
            self._send_json(200, {"root": alias, "path": rel})
            self._audit(method="POST", endpoint="/agent/v1/mkdir", authed=True,
                        code=200, root=alias, path=rel)

        def _handle_search(self, body: dict):
            alias = body.get("root", "")
            query = body.get("query", "")
            entry, err = self._root_entry(alias, "read")
            if err is not None:
                code, msg = err
                self._send_json(code, {"error": msg})
                return self._audit(method="POST", endpoint="/agent/v1/search",
                                   authed=True, code=code, root=alias)
            hits = []
            needle = query.lower()
            for dirpath, _dirs, files in os.walk(entry["path"]):
                for name in files:
                    if needle in name.lower():
                        full = os.path.join(dirpath, name)
                        hits.append({"root": alias,
                                     "path": os.path.relpath(full, entry["path"]).replace(os.sep, "/")})
            self._send_json(200, {"root": alias, "query": query, "hits": hits})
            self._audit(method="POST", endpoint="/agent/v1/search", authed=True,
                        code=200, root=alias)

        def _handle_desktop_location(self):
            # pin agent_desktop 返回 {"root": <alias>, "path": ""} 形状。
            alias = next(iter(cfg.roots), "desktop")
            self._send_json(200, {"root": alias, "path": ""})
            self._audit(method="GET", endpoint="/agent/v1/locations/desktop",
                        authed=True, code=200)

        # -- 桌面线：JSON-RPC 代理到子进程 -------------------------------
        def _handle_desktop_proxy(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                req = json.loads(raw or b"{}")
            except (ValueError, OSError):
                self._send_json(400, {"error": "bad json"})
                return self._audit(method="POST", endpoint="/desktop/mcp",
                                   authed=True, code=400)
            # 轮换门（B2-7 风险 2）：轮换进行中时等子进程就绪再转发，
            # 不把新令牌发给还拿旧 key 的子进程（否则 401）。拿不到锁
            # 等 rotation_wait_timeout 秒，超时 503（可重试），不 401。
            # 文件线不走这把锁（入口直接校验令牌，轮换中文件线照常用）。
            if not cfg.rotation_lock.acquire(
                    timeout=cfg.rotation_wait_timeout):
                self._send_json(503, {"error": "desktop child rotating, retry later"})
                cfg.log.record_desktop(client=cfg.client_name, tool="",
                                       tier=None, result="failed", code=503)
                return self._audit(method="POST", endpoint="/desktop/mcp",
                                   authed=True, code=503)
            try:
                return self._handle_desktop_proxy_locked(req, raw)
            finally:
                cfg.rotation_lock.release()

        def _handle_desktop_proxy_locked(self, req, raw):
            tool = ""
            tier = None
            if req.get("method") == "tools/call":
                params = req.get("params") or {}
                tool = params.get("name", "")
                args = params.get("arguments") or {}
                # 三级分级门（方案 §③）：先定级，再决定放行还是要审批。
                # initialize / tools/list 是只读探针，不进此门。
                tier = classify_desktop_tool(tool, args)
                if tier is None:
                    # 未知工具或未知 mode：无法定级，拒绝转发，不猜、不放行。
                    # tier=None 显性传（B1-11 §六-2）：条目里无 tier 键 =
                    # 无法定级，不是不小心漏填；子进程侧同款（见 stub_child）。
                    self._send_json(403, {"error": f"unknown tool or mode: {tool}"})
                    cfg.log.record_desktop(client=cfg.client_name, tool=tool,
                                           tier=None, result="denied", code=403)
                    return self._audit(method="POST", endpoint="/desktop/mcp",
                                       authed=True, code=403)
                # B2-7 风险 1：桌面线 FileSystem 路径须落在授权根内。
                # ACL 在审批门之前——批不掉 ACL；被拒的不建审批请求。
                acl_err = check_desktop_fs_paths(cfg.roots, cfg.desktop_dir,
                                                 tool, args)
                if acl_err is not None:
                    self._send_json(403, {"error": acl_err})
                    cfg.log.record_desktop(
                        client=cfg.client_name, tool=tool,
                        target=approval_target(tool, args),
                        tier=tier, result="denied", code=403)
                    return self._audit(method="POST", endpoint="/desktop/mcp",
                                       authed=True, code=403)
                if tier == 3:
                    # 三级破坏性：默认关，每次执行须本地审批。
                    # 调用方重发时带 _approval_id（入口收到即剥掉，不转发给子进程）。
                    approval_id = params.pop("_approval_id", None)
                    target = approval_target(tool, args)
                    if approval_id is None or not cfg.approvals.consume(
                            approval_id, tool=tool, target=target):
                        pid = cfg.approvals.request(
                            tool=tool, target=target, tier=3,
                            client=cfg.client_name)
                        self._send_json(403, {
                            "error": "approval required",
                            "approval_id": pid, "tool": tool,
                            "tier": 3, "target": target})
                        cfg.log.record_desktop(
                            client=cfg.client_name, tool=tool, target=target,
                            tier=3, result="approval-blocked", code=403,
                            approval=pid)
                        return self._audit(method="POST",
                                           endpoint="/desktop/mcp",
                                           authed=True, code=403)
                    # 批准已消耗：重序列化（_approval_id 已剥掉）再转发。
                    # 审批 id 随转发带给子进程（B1-11 §六-1）：params 里的
                    # _audit_approval_id 只供子进程写日志用（记进详细条目
                    # 的 approval 字段），子进程不凭它再判一次——审批门
                    # 只在入口。真实 windows-mcp.exe 会忽略 params 里不认
                    # 识的键；出货的 21 处插桩须按 B1-11 §二/§三把 approval
                    # 记进 record_desktop（B2 复核）。
                    params["_audit_approval_id"] = approval_id
                    raw = json.dumps(req).encode("utf-8")
            child_url = f"http://127.0.0.1:{cfg.child_port}/mcp/"
            # 连不上子进程时有界重试（3 次、间隔 0.5 秒）：子进程正由
            # 监管器重启的窗口期是正常情况，不应立刻 502；3 次仍不通
            # 才 502。只重试连接类错误，不重试子进程已返回的 HTTP 错误。
            payload, code = None, None
            last_error = None
            for _attempt in range(3):
                try:
                    creq = urllib.request.Request(
                        child_url, data=raw, method="POST",
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {cfg.current_token()}"})
                    with urllib.request.urlopen(creq, timeout=30) as resp:
                        payload = resp.read()
                        code = resp.status
                    break
                except urllib.error.HTTPError as e:
                    payload = e.read()
                    code = e.code
                    break
                except (urllib.error.URLError, TimeoutError, OSError) as e:
                    last_error = e
                    time.sleep(0.5)
            if payload is None:
                self._send_json(502, {"error": f"desktop child unreachable: {last_error}"})
                cfg.log.record_desktop(client=cfg.client_name, tool=tool,
                                       tier=tier, result="failed", code=502)
                return self._audit(method="POST", endpoint="/desktop/mcp",
                                   authed=True, code=502)
            self._send(code, payload)
            # B1-12（B1-11 §七）：入口不再记桌面线占位条目——同一操作
            # 只留文件审计（下行 _audit）+ 子进程的详细条目，不重复记。
            # 结果的唯一来源是子进程的详细条目：子进程在 JSON-RPC 体里
            # 返回 error 时 HTTP 仍是 200，入口不再据 HTTP 码断言
            # success；要查结果读子进程的详细条目（result=failed +
            # error 字段）。tools/list 与 initialize 是探针，不是 21 个
            # 工具，子进程侧不记工具级条目（B1-11 §五⑥），只留文件审计。
            self._audit(method="POST", endpoint="/desktop/mcp", authed=True,
                        code=code)

    return Handler


def _is_text(data: bytes) -> bool:
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


class EntryServer:
    """统一入口服务器（只绑 loopback；线程化，标准库实现）。"""

    def __init__(self, cfg: EntryConfig):
        self.cfg = cfg
        self.httpd = ThreadingHTTPServer((BIND_HOST, cfg.port), make_handler(cfg))
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    @property
    def bind_host(self) -> str:
        return self.httpd.server_address[0]

    def start(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever,
                                        name="entry-server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
