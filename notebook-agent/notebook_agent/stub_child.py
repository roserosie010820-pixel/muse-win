"""沙箱 stub 子进程 —— 只实现 JSON-RPC 的形状，不执行真实桌面操作。

用途：让 B1-9 的入口路由、令牌校验、子进程监管在 Linux 沙箱里
可跑通、可测试。tools/list 返回的 21 个工具名与 pin 版 Windows-MCP
（提交 10c2564）逐项对过原文（tools/*.py 的 @mcp.tool，共 21 处）：
  App, Click, Clipboard, ControlStatus, DisplayInventory, FileSystem,
  Move, MultiEdit, MultiSelect, Notification, PowerShell, Process,
  Registry, Scrape, Scroll, Screenshot, Shortcut, Snapshot, Type,
  Wait, WaitFor
tools/call 一律返回 stub 结果并注明 "stub": true，不碰桌面、不跑命令、
不读写任何文件。Snapshot 返回的 UIA 树是写死的假数据，仅供路由测试。

出货形态不用本文件：子进程是打包好的 windows-mcp.exe（见 child.py）。

B1-11 插桩（本单）：
  - 21 处 @mcp.tool 入口全量插桩：tools/call 在 _dispatch_tool
    里包一层——查 tier、算目标描述、计时，执行 stub 结果后记
    详细条目（result / duration_ms / error / detail）。
  - tools/list 与 initialize 不属于 21 个工具，不在工具级记日志
    （入口代理层已经记了代理调用）。
  - 日志与入口写同一份 audit.log：默认从 token-file 同目录推导
    （main.py 把 token 与 audit.log 放同一 base_dir）；也可用
    --audit-log 或环境变量 NOTEBOOK_AGENT_AUDIT_LOG 指定。
  - tier 表与 entry.classify_desktop_tool 逐项一致（Notification
    tier1、Scrape tier2 是 B1-10 的定稿值，见 entry.py；本表只
    抄，不另定）；test_b1_11.py 逐项断言两表一致，任一处改动须
    同步改另一处。
  - 本 stub 不再设 tier-3 审批门：审批门只在入口（entry.py 的
    ApprovalManager），入口已批的调用才转发到这里；入口转发时
    把 _approval_id 剥掉，只把 _audit_approval_id（B1-12）带过来
    供子进程写日志——子进程把审批 id 记进详细条目的 approval
    字段（B1-11 §六-1），不凭它再判一次。子进程信任入口是唯一
    调用方（只听 loopback、只认统一令牌，B1-10 定稿②）。被拒的
    三级操作（无审批调 PowerShell）由入口记 result="approval-blocked"
    的条目，见 B1-11 交回；子进程侧只记它实际执行的调用。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import token as token_mod
from .audit import UnifiedLog

TOOL_NAMES = [
    "App", "Click", "Clipboard", "ControlStatus", "DisplayInventory",
    "FileSystem", "Move", "MultiEdit", "MultiSelect", "Notification",
    "PowerShell", "Process", "Registry", "Scrape", "Scroll",
    "Screenshot", "Shortcut", "Snapshot", "Type", "Wait", "WaitFor",
]

# ---- tier 定级表（B1-11；与 entry.classify_desktop_tool 逐项一致）----
#   tier 1 只读：Snapshot / Screenshot / ControlStatus / DisplayInventory /
#     Notification / Wait / WaitFor；Clipboard.get、FileSystem.read/list/
#     search/info、Process.list、Registry.get/list。
#   tier 2 交互：Click / Type / Move / Scroll / Shortcut / MultiEdit /
#     MultiSelect / Scrape；Clipboard.set、FileSystem.write/copy/move。
#   tier 3 破坏性：App / PowerShell；FileSystem.delete、Process.kill、
#     Registry.set/delete。
#   未知工具或未知 mode → None（无法定级，入口 403 拒绝，本 stub
#   经入口转发时到不了这条；直接调 stub 时记 failed 条目并返回
#   JSON-RPC -32602）。
_TIER1_TOOLS = frozenset({
    "ControlStatus", "DisplayInventory", "Notification", "Screenshot",
    "Snapshot", "Wait", "WaitFor",
})
_TIER2_TOOLS = frozenset({
    "Click", "Move", "MultiEdit", "MultiSelect", "Scrape", "Scroll",
    "Shortcut", "Type",
})
_TIER3_TOOLS = frozenset({"App", "PowerShell"})
_MODE_TIERS = {
    "Clipboard": {"get": 1, "set": 2},
    "FileSystem": {"read": 1, "list": 1, "search": 1, "info": 1,
                   "write": 2, "copy": 2, "move": 2, "delete": 3},
    "Process": {"list": 1, "kill": 3},
    "Registry": {"get": 1, "list": 1, "set": 3, "delete": 3},
}

# PowerShell 命令记进日志的上限字符数（过 redact）。
_PS_MAX_CHARS = 2000

_LOG: UnifiedLog | None = None  # 进程内唯一日志实例（main() 里建）


def tier_for(name: str, arguments: dict | None) -> int | None:
    """工具的 tier，与 entry.classify_desktop_tool 同值；未知工具或
    未知 mode 返回 None。"""
    if name in _TIER1_TOOLS:
        return 1
    if name in _TIER2_TOOLS:
        return 2
    if name in _TIER3_TOOLS:
        return 3
    modes = _MODE_TIERS.get(name)
    if modes is None:
        return None
    mode = (arguments or {}).get("mode")
    return modes.get(mode)  # mode 缺失或不在表里 → None


def _short(value, limit: int = 100) -> str:
    """截断显示用（标题等）；非字符串先转字符串。"""
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _loc(arguments: dict | None) -> str:
    """坐标/标签引用：只记 loc / label，不记元素名。"""
    if not isinstance(arguments, dict):
        return ""
    parts = []
    for key in ("loc", "label", "from_loc"):
        value = arguments.get(key)
        if value is not None:
            parts.append(f"{key}={value}")
    return " ".join(parts)


def _target_for(name: str, arguments: dict | None) -> str:
    """目标归一化：只记识别目标所需参数，永不记载荷内容。
    任何参数缺失/类型不对都不抛错，退化为只记工具名。"""
    if not isinstance(arguments, dict):
        return name
    if name == "App":
        return (f"App mode={arguments.get('mode')} "
                f"name={_short(arguments.get('name'))} "
                f"executable={_short(arguments.get('executable'))}").strip()
    if name == "Click":
        return f"Click {_loc(arguments)} button={arguments.get('button')} clicks={arguments.get('clicks')}".strip()
    if name == "Clipboard":
        if arguments.get("mode") == "set":
            text = arguments.get("text")
            n = len(text) if isinstance(text, str) else 0
            return f"Clipboard mode=set chars={n}"
        return "Clipboard mode=get"
    if name == "ControlStatus":
        return "ControlStatus release"
    if name == "DisplayInventory":
        return "DisplayInventory"
    if name == "FileSystem":
        mode = arguments.get("mode")
        path = _short(arguments.get("path"))
        if mode == "write":
            content = arguments.get("content")
            n = len(content) if isinstance(content, str) else 0
            return f"FileSystem mode=write path={path} bytes={n}"
        if mode in ("copy", "move"):
            return (f"FileSystem mode={mode} path={path} "
                    f"destination={_short(arguments.get('destination'))}")
        return f"FileSystem mode={mode} path={path}".strip()
    if name == "Move":
        return f"Move {_loc(arguments)}".strip()
    if name == "MultiEdit":
        locs = arguments.get("locs") or arguments.get("labels")
        count = len(locs) if isinstance(locs, list) else 0
        return f"MultiEdit targets={count}"
    if name == "MultiSelect":
        locs = arguments.get("locs") or arguments.get("labels")
        count = len(locs) if isinstance(locs, list) else 0
        return f"MultiSelect targets={count} press_ctrl={arguments.get('press_ctrl')}"
    if name == "Notification":
        message = arguments.get("message")
        n = len(message) if isinstance(message, str) else 0
        return (f"Notification title={_short(arguments.get('title'))} "
                f"message_chars={n} app_id={_short(arguments.get('app_id'))}").strip()
    if name == "PowerShell":
        command = arguments.get("command")
        text = command if isinstance(command, str) else ""
        return "PowerShell command=" + _short(text, _PS_MAX_CHARS)
    if name == "Process":
        return (f"Process mode={arguments.get('mode')} "
                f"name={_short(arguments.get('name'))} "
                f"pid={arguments.get('pid')} force={arguments.get('force')}").strip()
    if name == "Registry":
        return (f"Registry mode={arguments.get('mode')} "
                f"path={_short(arguments.get('path'))} "
                f"name={_short(arguments.get('name'))} "
                f"type={arguments.get('type')}").strip()
    if name == "Scrape":
        return f"Scrape url={_short(arguments.get('url'))}"
    if name == "Screenshot":
        return (f"Screenshot display={arguments.get('display')} "
                f"region={arguments.get('region')} "
                f"save_path={_short(arguments.get('save_path'))}").strip()
    if name == "Scroll":
        return (f"Scroll {_loc(arguments)} type={arguments.get('type')} "
                f"direction={arguments.get('direction')} "
                f"wheel_times={arguments.get('wheel_times')}").strip()
    if name == "Shortcut":
        return f"Shortcut shortcut={_short(arguments.get('shortcut'))}"
    if name == "Snapshot":
        return (f"Snapshot use_vision={arguments.get('use_vision')} "
                f"use_dom={arguments.get('use_dom')} "
                f"use_annotation={arguments.get('use_annotation')} "
                f"use_ui_tree={arguments.get('use_ui_tree')} "
                f"display={arguments.get('display')} "
                f"region={arguments.get('region')}").strip()
    if name == "Type":
        text = arguments.get("text")
        n = len(text) if isinstance(text, str) else 0
        return (f"Type {_loc(arguments)} chars={n} "
                f"clear={arguments.get('clear')} "
                f"press_enter={arguments.get('press_enter')}").strip()
    if name == "Wait":
        return f"Wait duration={arguments.get('duration')}"
    if name == "WaitFor":
        return (f"WaitFor condition={_short(arguments.get('condition'))} "
                f"window_name={_short(arguments.get('window_name'))} "
                f"timeout={arguments.get('timeout')}").strip()
    return name


def _detail_for(name: str, arguments: dict | None, content: dict) -> dict | None:
    """结构化补充（只记计数/形态，不记内容）。"""
    if name == "Snapshot":
        elements = content.get("elements") if isinstance(content, dict) else None
        n = len(elements) if isinstance(elements, list) else 0
        return {"elements": n}
    if name == "PowerShell":
        return {"timeout": arguments.get("timeout") if isinstance(arguments, dict) else None}
    return None


def _log_tool(*, tool: str, target: str, tier: int | None, result: str,
              duration_ms: float | None = None, error: str | None = None,
              detail: dict | None = None, approval: str | None = None) -> None:
    """工具级日志：日志写失败绝不拖垮工具调用本身。

    approval 是入口批了的审批 id（B1-11 §六-1；入口转发时以
    _audit_approval_id 带过来），只记进日志，不作二次判定。"""
    if _LOG is None:
        return
    try:
        _LOG.record_desktop(client="muse", tool=tool, target=target,
                            tier=tier, result=result, code=0,
                            duration_ms=duration_ms, error=error,
                            detail=detail, approval=approval)
    except Exception as exc:  # 日志失败只报 stderr，不中断调用
        print(f"[stub] audit log failed: {exc}", file=sys.stderr)


def _dispatch_tool(name: str, arguments: dict | None, req_id,
                   approval_id: str | None = None) -> dict:
    """tools/call 包一层：查 tier → 计时 → 执行 stub → 记详细条目。
    审批门不在本层（入口已把关，见模块 docstring）；approval_id
    只记进日志的 approval 字段（B1-11 §六-1）。"""
    t0 = time.monotonic()
    tier = tier_for(name, arguments)
    target = _target_for(name, arguments)
    if tier is None:
        error = f"unknown tool or mode: {name}"
        _log_tool(tool=name, target=target, tier=None, result="failed",
                  duration_ms=round((time.monotonic() - t0) * 1000, 1),
                  error=error, approval=approval_id)
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32602, "message": error}}
    try:
        content = _stub_result(name, arguments)
    except Exception as exc:  # stub 内部出错也记 failed
        error = str(exc)
        _log_tool(tool=name, target=target, tier=tier, result="failed",
                  duration_ms=round((time.monotonic() - t0) * 1000, 1),
                  error=error, approval=approval_id)
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32603, "message": error}}
    _log_tool(tool=name, target=target, tier=tier, result="success",
              duration_ms=round((time.monotonic() - t0) * 1000, 1),
              detail=_detail_for(name, arguments, content),
              approval=approval_id)
    return {"jsonrpc": "2.0", "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(content)}]}}


def _stub_result(name: str, arguments: dict | None) -> dict:
    """原有 stub 结果（B1-9 定稿，未改形状）。"""
    if name == "Snapshot":
        return {"stub": True, "note": "sandbox stub UIA tree, not a real desktop",
                "elements": [{"id": 1, "name": "stub-window", "x": 0, "y": 0}]}
    return {"stub": True, "tool": name,
            "note": "sandbox stub: no real desktop action executed"}


def _resolve_audit_log(token_file: str, explicit: str | None) -> str:
    """日志路径：--audit-log > NOTEBOOK_AGENT_AUDIT_LOG >
    token-file 同目录下的 audit.log（main.py 默认把 token 与
    audit.log 放同一 base_dir）。"""
    if explicit:
        return explicit
    env = os.environ.get("NOTEBOOK_AGENT_AUDIT_LOG")
    if env:
        return env
    return os.path.join(os.path.dirname(token_file) or ".", "audit.log")


def make_handler(expected_token: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # 安静
            pass

        def _send_json(self, code: int, obj) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self) -> bool:
            return token_mod.check_auth_header(
                self.headers.get("Authorization"), expected_token)

        def do_GET(self):
            if self.path == "/health":
                return self._send_json(200, {"status": "ok"})
            return self._send_json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/mcp/":
                return self._send_json(404, {"error": "not found"})
            if not self._authed():
                return self._send_json(401, {"error": "unauthorized"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, OSError):
                return self._send_json(400, {"error": "bad json"})
            method = req.get("method")
            req_id = req.get("id")
            if method == "initialize":
                return self._send_json(200, {
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "stub-windows-mcp", "version": "0.0-stub"},
                    },
                })
            if method == "notifications/initialized":
                return self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            if method == "tools/list":
                return self._send_json(200, {
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {"tools": [
                        {"name": name, "description": f"stub tool {name}",
                         "inputSchema": {"type": "object", "properties": {}}}
                        for name in TOOL_NAMES
                    ]},
                })
            if method == "tools/call":
                params = req.get("params") or {}
                # B1-11 §六-1：入口把批了的审批 id 以 _audit_approval_id
                # 带过来，子进程只记进日志，不再判一次。
                return self._send_json(200, _dispatch_tool(
                    params.get("name"), params.get("arguments"), req_id,
                    approval_id=params.get("_audit_approval_id")))
            return self._send_json(400, {"error": f"unknown method {method}"})

    return Handler


def main() -> None:
    global _LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--audit-log", default=None,
                    help="统一日志文件路径；默认从 token-file 同目录推导 audit.log")
    args = ap.parse_args()
    expected = token_mod.load(args.token_file)
    log_path = _resolve_audit_log(args.token_file, args.audit_log)
    try:
        _LOG = UnifiedLog(log_path)
        print(f"stub child listening on 127.0.0.1:{args.port} (audit log: {log_path})", flush=True)
    except Exception as exc:
        _LOG = None
        print(f"stub child listening on 127.0.0.1:{args.port} "
              f"(audit log unavailable: {exc}; tools still served, "
              "no child-side audit entries)", file=sys.stderr, flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                 make_handler(expected))
    server.serve_forever()


if __name__ == "__main__":
    main()
