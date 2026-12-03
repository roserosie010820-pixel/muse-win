"""引导流程（方案 §⑤之二）—— 从打开安装包到连上能用，全链条引导着走。

6 步（brief 编号；与方案 §⑤之二的对应见交回文件 §一对照表）：
  1. tailscale   先问有没有 Tailscale（复用 Installer.preflight，不另起自检）
  2. install     下载 → 双击 → 贴令牌（复用 Installer.install 7 步）
  3. roots       授权文件夹（默认 demo 根；可加/改；validate_roots 校验）
  4. first-task  第一次真实任务（读 demo 文件 + 截一张图 tier1 只读）
  5. recovery    断线/异常引导（跑一次自检，确认断了能报出原因）
  6. done        引导完成（记进 installed.json，不再重复弹；设置页可重开）

状态机：每步 pending → done / blocked；第 5 步不是线性关卡——
  它在第 2 步装完后随时可用；run_step5 跑一次自检，确认诊断通路
  本身能工作。完成条件：第 1–5 步 done → 第 6 步 done；没走完
  complete() 拒绝，不假装完成。

形态三选一（安装向导页 / 工作台内分步提示 / 托盘状态）由 B1-14
  渲染稿 + 真人实测定，本单只做逻辑 + 文案 + 接口，不定形态。
  B1-14 用的接口：Guide.STEP_DEFS（文案）、status_summary()、
  recovery_guidance(kind)、diagnose()、reopen()（设置页“重新打开引导”）。

文案一律大白话：每步一句话说清“这一步干什么、卡住怎么办”。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .entry import validate_roots
from .installer import TAILSCALE_DOWNLOAD_URL, Installer, default_tailscale_probe
from .main import default_config, ensure_roots, load_config

DEMO_FILENAME = "欢迎.txt"
DEMO_FILE_CONTENT = ("欢迎使用 NotebookAgent！\n"
                     "这是引导任务的演示文件，读到它就说明文件线通了。\n")
GUIDE_VERSION = "0.1.0"


class GuideError(Exception):
    """引导流程错误：步数没走完就想完成、状态文件写不进去等。"""


# ---------------------------------------------------------------------------
# 步骤定义：大白话文案（B1-14 渲染时直接用，不另写文案）
# ---------------------------------------------------------------------------
STEP_DEFS = [
    {"id": "tailscale",
     "title": "先看有没有 Tailscale",
     "what": "这一步看电脑上有没有装 Tailscale、登没登录；它是连通的内网，"
             "没有它 Muse 够不着这台电脑。",
     "stuck": "没装就点链接去装，装完点“我已装好”；装了没登录就打开 "
              "Tailscale 登账号，登上点“我已登录”。"},
    {"id": "install",
     "title": "下载、双击、贴令牌",
     "what": "这一步把程序装上：复制文件、注册开机自启、生成令牌、打开工作台。"
             "令牌可以复制、粘贴，也可以点「扫码」用手机扫码拿到。",
     "stuck": "哪一步失败就报哪一步的原因，修好重来；令牌只在设置页显示一次，"
              "扫码也在那一次里，贴给 Muse 就连上。"},
    {"id": "roots",
     "title": "授权文件夹",
     "what": "这一步选 Muse 能读写哪些文件夹；默认有个 demo 文件夹给你试手，"
             "不用自己找文件。",
     "stuck": "想加自己的文件夹就选一个存在的目录；选了不存在的目录就停在这步，"
              "换一个再选；一个都不选也停在这步。"},
    {"id": "first-task",
     "title": "第一次真实任务",
     "what": "这一步让 Muse 真做一次事：读一个 demo 文件，再截一张图，"
             "工作区里看得到结果，证明连上且能用。",
     "stuck": "走不通就停在这步报原因，不假装完成；修好点“再试一次”。"},
    {"id": "recovery",
     "title": "断线了怎么办",
     "what": "这一步先自检一次：确认以后断线时能报出原因、给下一步，"
             "不把你丢在报错前。",
     "stuck": "按报的原因走：点一键重连、重开向导、看日志，三选一。"},
    {"id": "done",
     "title": "完成",
     "what": "引导走完了，以后打开不再重复弹；想重看去设置页点“重新打开引导”。",
     "stuck": ""},
]
STEP_IDS = [s["id"] for s in STEP_DEFS]
_ACTIONABLE = ["tailscale", "install", "roots", "first-task", "recovery"]

# ---------------------------------------------------------------------------
# 断线/异常引导表（方案 §⑤之二第 6 步 + §⑮ 连不上原因表）
# actions 只取三样：一键重连 / 重开向导 / 看日志（B1-14 渲染成按钮）。
# ---------------------------------------------------------------------------
RECOVERY = {
    "ok": {
        "reason": "现在一切正常，文件线和桌面线都通。",
        "next": "不用做什么；以后断了，按报的原因走下一步。",
        "actions": ["看日志"]},
    "tailscale_down": {
        "reason": "Tailscale 断了：电脑和笔记本不在同一个内网里，Muse 连不上这台电脑。",
        "next": "打开 Tailscale，确认已登录、状态是已连接，再点一键重连。",
        "actions": ["一键重连", "看日志"]},
    "service_down": {
        "reason": "服务没起来：入口 /api/health 不通，文件线和桌面线都断了。",
        "next": "把程序退出再打开（托盘 → 退出，再双击打开）；还不通就看日志。",
        "actions": ["一键重连", "看日志", "重开向导"]},
    "child_down": {
        "reason": "桌面子进程挂了：文件线还通，桌面操作做不了。",
        "next": "监管器会自动重启子进程，等 10 秒点一键重连；还不通就看日志或重开向导。",
        "actions": ["一键重连", "看日志", "重开向导"]},
    "token_rotated": {
        "reason": "令牌换过了：你手里是旧令牌，轮换后旧令牌立即失效。",
        "next": "去设置页看令牌状态，用新令牌重新贴给 Muse。",
        "actions": ["一键重连", "重开向导"]},
    "token_revoked": {
        "reason": "令牌已吊销：设置页点过吊销，旧令牌作废了。",
        "next": "去设置页重新生成一个令牌，再贴给 Muse。",
        "actions": ["一键重连", "重开向导"]},
    "token_401": {
        "reason": "令牌不对：贴错了，或者格式不对，入口认不出来。",
        "next": "核对令牌是不是完整复制的（43 个字符），错了重贴；"
                "还不行就去设置页重新生成。",
        "actions": ["一键重连", "重开向导"]},
}
_RECOVERY_ACTIONS = {"一键重连", "重开向导", "看日志"}


def recovery_guidance(kind: str) -> dict:
    """断线/异常引导：原因一句话 + 下一步一句话 + 动作（三选一子集）。

    kind 不在表里即抛错，不编一个通用的顶上去——引导表缺项是
    本单的 bug，要在 B1 暴露，不在 B2 真机上才发现。
    """
    if kind not in RECOVERY:
        raise GuideError(f"没有这种断线原因：{kind!r}（引导表须补一项）")
    row = RECOVERY[kind]
    return {"kind": kind, "reason": row["reason"], "next": row["next"],
            "actions": list(row["actions"])}


def tailscale_outcome(status: dict) -> tuple[str, str]:
    """第 1 步判读（纯函数）：(outcome, 大白话引导)。

    outcome：ok / not-installed / not-logged-in / not-checked。
    not-checked（非 Windows 没探过）不算过——不静默跳过，须在真机复核。
    """
    if not (status or {}).get("checked"):
        return ("not-checked",
                "Tailscale 状态没探到（非 Windows）：须在真机上复核，"
                "确认已装已登录再继续。")
    if not status.get("installed"):
        return ("not-installed",
                f"没装 Tailscale：先去 {TAILSCALE_DOWNLOAD_URL} 下载安装并登录，"
                "装完点“我已装好”回来复核。")
    if not status.get("logged_in"):
        return ("not-logged-in",
                "Tailscale 已装、未登录：打开 Tailscale 登账号，"
                "登上点“我已登录”回来复核。")
    return ("ok", "已装已登录")


# ---------------------------------------------------------------------------
# 状态落盘：installed.json 里 "guide" 一节（brief 定死的位置）
# ---------------------------------------------------------------------------
def fresh_guide_state() -> dict:
    return {"completed": False, "completed_at": None,
            "current_step": "tailscale", "reopen_count": 0,
            "steps": {s["id"]: {"status": "pending", "detail": ""}
                      for s in STEP_DEFS}}


def load_guide_state(marker_path: str) -> dict:
    """读 installed.json 里的 guide 一节；没有/坏了就给全新状态。"""
    state = fresh_guide_state()
    try:
        with open(marker_path, "r", encoding="utf-8") as f:
            marker = json.load(f)
    except (OSError, ValueError):
        return state
    stored = (marker or {}).get("guide")
    if not isinstance(stored, dict):
        return state
    state["completed"] = bool(stored.get("completed", False))
    state["completed_at"] = stored.get("completed_at")
    if stored.get("current_step") in STEP_IDS:
        state["current_step"] = stored["current_step"]
    if isinstance(stored.get("reopen_count"), int):
        state["reopen_count"] = stored["reopen_count"]
    steps = stored.get("steps")
    if isinstance(steps, dict):
        for step_id, row in steps.items():
            if step_id in state["steps"] and isinstance(row, dict):
                if row.get("status") in ("pending", "done", "blocked"):
                    state["steps"][step_id]["status"] = row["status"]
                if isinstance(row.get("detail"), str):
                    state["steps"][step_id]["detail"] = row["detail"]
                if step_id == "tailscale" and isinstance(row.get("probe"), dict):
                    state["steps"][step_id]["probe"] = row["probe"]
    if isinstance(stored.get("roots"), dict):
        state["roots"] = stored["roots"]
    return state


def save_guide_state(marker_path: str, state: dict) -> None:
    """把 guide 一节写回 installed.json（原子写；marker 其他键不动）。"""
    try:
        with open(marker_path, "r", encoding="utf-8") as f:
            marker = json.load(f)
        if not isinstance(marker, dict):
            marker = {}
    except (OSError, ValueError):
        marker = {}
    marker["guide"] = state
    parent = os.path.dirname(marker_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = marker_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(marker, f, ensure_ascii=False, indent=2)
    os.replace(tmp, marker_path)


def should_show_guide(marker_path: str) -> bool:
    """引导该不该弹：没完成过就弹，完成过就不弹（设置页可重开）。"""
    return not load_guide_state(marker_path)["completed"]


# ---------------------------------------------------------------------------
# HTTP 请求（可注入；默认 urllib，与 tests 的 _req 同款）
# ---------------------------------------------------------------------------
def _http_request(method: str, url: str, token: str | None,
                  body: dict | None = None) -> tuple[int, bytes]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except OSError as exc:
        return 0, str(exc).encode("utf-8")


def _parse_json(raw: bytes) -> dict | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def diagnose(base_url: str, token: str | None, *, handle=None,
             tailscale_probe=None, request=None) -> dict:
    """断线诊断（按根因顺序查，第一个命中的就是原因，不往下猜）。

    顺序：Tailscale（给了 probe 才查）→ 服务 /api/health →
    令牌（/agent/v1/roots 401：有 handle 时再分轮换/吊销/贴错）→
    桌面子进程（有 handle 看监管器，没 handle 调 tools/list）。
    返回 recovery_guidance(kind) + detail（原始证据，如 HTTP 码）。
    """
    req = request or _http_request
    if tailscale_probe is not None:
        status = tailscale_probe()
        outcome, guidance = tailscale_outcome(status)
        if status.get("checked") and outcome != "ok":
            row = recovery_guidance("tailscale_down")
            row["detail"] = guidance
            return row
    code, _ = req("GET", base_url + "/api/health", None)
    if code != 200:
        row = recovery_guidance("service_down")
        row["detail"] = f"/api/health 返回 {code}（0 = 连不上）"
        return row
    code, _ = req("GET", base_url + "/agent/v1/roots", token)
    if code == 401:
        if handle is not None:
            current = handle.store.current()
            if current is None:
                kind = "token_revoked"
            elif token != current:
                kind = "token_rotated"
            else:
                kind = "token_401"
        else:
            kind = "token_401"
        row = recovery_guidance(kind)
        row["detail"] = "/agent/v1/roots 返回 401"
        return row
    if code != 200:
        row = recovery_guidance("service_down")
        row["detail"] = f"/agent/v1/roots 返回 {code}"
        return row
    if handle is not None:
        alive = handle.supervisor.is_alive()
    else:
        code, raw = req("POST", base_url + "/desktop/mcp", token,
                        body={"jsonrpc": "2.0", "id": 1,
                              "method": "tools/list", "params": {}})
        parsed = _parse_json(raw)
        alive = code == 200 and parsed is not None and "result" in parsed
    if not alive:
        row = recovery_guidance("child_down")
        row["detail"] = "桌面子进程没活着（监管器状态）" if handle is not None \
            else "tools/list 没返回结果"
        return row
    row = recovery_guidance("ok")
    row["detail"] = "文件线 + 桌面线都通"
    return row


# ---------------------------------------------------------------------------
# 引导状态机
# ---------------------------------------------------------------------------
class Guide:
    """引导流程 6 步：按顺序跑，每步落盘；B1-14 只调这里的接口渲染。"""

    def __init__(self, *, install_dir: str, base_dir: str | None = None,
                 config_path: str | None = None, tailscale_probe=None):
        self.install_dir = install_dir
        self.marker_path = os.path.join(install_dir, "installed.json")
        self.base_dir = base_dir or os.path.join(install_dir, "run")
        self.config_path = config_path or os.path.join(self.base_dir,
                                                       "config.json")
        self._probe = tailscale_probe or default_tailscale_probe
        self.state = load_guide_state(self.marker_path)

    # -- 状态 ------------------------------------------------------------
    def _set_step(self, step_id: str, status: str, detail: str = "") -> None:
        self.state["steps"][step_id]["status"] = status
        self.state["steps"][step_id]["detail"] = detail
        if status == "done":
            self.state["current_step"] = _next_step(step_id)

    def _save(self) -> None:
        save_guide_state(self.marker_path, self.state)

    def status_summary(self) -> dict:
        """B1-14 用：当前步 + 每步状态 + 完成与否（渲染用，不含令牌）。"""
        return {"completed": self.state["completed"],
                "current_step": self.state["current_step"],
                "reopen_count": self.state["reopen_count"],
                "steps": {s["id"]: {
                    "status": self.state["steps"][s["id"]]["status"],
                    "title": s["title"]}
                    for s in STEP_DEFS}}

    def default_roots(self) -> dict:
        """默认授权目录：base_dir 内的 demo 根（只含演示文件，不是用户文件）。"""
        return {"demo": {"path": os.path.join(self.base_dir, "roots", "demo"),
                         "read": True, "write": True}}

    # -- 第 1 步 --------------------------------------------------------
    def run_step1(self) -> dict:
        """先问有没有 Tailscale：复用 Installer.preflight，不另起自检。"""
        status = self._probe()
        outcome, guidance = tailscale_outcome(status)
        row = self.state["steps"]["tailscale"]
        row["probe"] = {"installed": status.get("installed"),
                        "logged_in": status.get("logged_in"),
                        "checked": status.get("checked")}
        if outcome == "ok":
            self._set_step("tailscale", "done", "已装已登录")
            self._save()
            return {"ok": True, "outcome": outcome, "guidance": guidance}
        self._set_step("tailscale", "blocked", guidance)
        self._save()
        return {"ok": False, "outcome": outcome, "guidance": guidance}

    # -- 第 2 步 --------------------------------------------------------
    def run_step2(self, *, payload_path: str | None = None,
                  dry_run: bool = False,
                  skip_tailscale_check: bool = False) -> dict:
        """下载 → 双击 → 贴令牌：复用 Installer.install 7 步。

        第 1 步的结论带过来，不重复问：第 1 步已过且探过 ok 时，
        安装器的前置自检直接用缓存的结论；否则走 fresh probe。
        """
        cached = self.state["steps"]["tailscale"].get("probe") or {}
        if (self.state["steps"]["tailscale"]["status"] == "done"
                and cached.get("checked") and cached.get("installed")
                and cached.get("logged_in")):
            probe = lambda: {"installed": True, "logged_in": True,
                             "checked": True, "guidance": ""}
        else:
            probe = self._probe
        installer = Installer(install_dir=self.install_dir,
                              payload_path=payload_path, dry_run=dry_run,
                              tailscale_probe=probe,
                              skip_tailscale_check=skip_tailscale_check)
        try:
            steps = installer.install()
        except Exception as exc:
            from .installer import InstallError
            done_steps = exc.steps if isinstance(exc, InstallError) else []
            self._set_step("install", "blocked", str(exc))
            self._save()
            return {"ok": False, "error": str(exc), "steps": done_steps}
        self._set_step("install", "done", "7 步全过")
        self._save()
        return {"ok": True, "steps": steps}

    # -- 第 3 步 --------------------------------------------------------
    def run_step3(self, roots: dict | None = None) -> dict:
        """授权文件夹：默认 demo 根已备好；用户可加/改。

        口径（brief + B1-12 的默认 demo 根；与方案“默认不授权全部”
        的合流见交回 §一）：默认不授权用户全部目录，demo 根是安装
        目录内的演示文件夹，只含演示文件；至少要有一个已授权的根
        才能进第 4 步——用户一个都不选（空 dict）就停在这步。
        目录不存在 → validate_roots 拒收，停步给重选引导；
        base_dir 外的根不自动建，缺了同样拒收。
        选好的根写进 config.json（服务下次启动按这份授权起；
        运行中的服务由 B1-14 设置页重起生效）。
        """
        if roots is None:
            roots = self.default_roots()
        if not roots:
            reason = ("至少授权一个目录才能继续：默认 demo 目录已备好，"
                      "点一下就用；不想用它就选一个自己的目录。")
            self._set_step("roots", "blocked", reason)
            self._save()
            return {"ok": False, "error": reason}
        ensure_roots(roots, self.base_dir)
        try:
            validate_roots(roots)
        except Exception as exc:
            reason = f"{exc}。重新选一个存在的目录。"
            self._set_step("roots", "blocked", reason)
            self._save()
            return {"ok": False, "error": str(exc)}
        self._save_roots_to_config(roots)
        self.state["roots"] = roots
        self._set_step("roots", "done",
                       "已授权：" + "、".join(sorted(roots)))
        self._save()
        return {"ok": True, "roots": roots}

    def _save_roots_to_config(self, roots: dict) -> None:
        if os.path.exists(self.config_path):
            cfg = load_config(self.config_path, self.base_dir)
        else:
            cfg = default_config(self.base_dir)
        cfg["roots"] = roots
        parent = os.path.dirname(self.config_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.config_path)

    # -- 第 4 步 --------------------------------------------------------
    def run_step4(self, base_url: str, token: str | None, *,
                  request=None,
                  demo_filename: str = DEMO_FILENAME) -> dict:
        """第一次真实任务：读 demo 文件 + 截一张图（tier1 只读）。

        走不通停在这步报原因，不假装完成。沙箱 stub 的 Screenshot
        只返回 stub 标记、不执行真实桌面动作——真截图只在 B2 真机上验，
        这里只证明桌面线通（JSON-RPC 有 result、无 error）。
        """
        req = request or _http_request
        demo_dir = self.default_roots()["demo"]["path"]
        os.makedirs(demo_dir, exist_ok=True)
        seed_path = os.path.join(demo_dir, demo_filename)
        if not os.path.exists(seed_path):
            # 二进制写：文本模式在 Windows 上会把 \n 写成 \r\n，
            # 入口读文件是二进制原样返回，内容就对不上 DEMO_FILE_CONTENT，
            # 第 4 步在 Windows 上必 blocked（CI 运行 #1 的失败 3、4）。
            with open(seed_path, "wb") as f:
                f.write(DEMO_FILE_CONTENT.encode("utf-8"))
        url = (f"{base_url}/agent/v1/read?root=demo&path="
               f"{urllib.parse.quote(demo_filename, safe='')}")
        code, raw = req("GET", url, token)
        if code != 200:
            reason = f"文件线读不到 demo 文件：HTTP {code}，先确认服务在跑、令牌没错。"
            self._set_step("first-task", "blocked", reason)
            self._save()
            return {"ok": False, "error": reason}
        parsed = _parse_json(raw)
        if parsed is None or parsed.get("content") != DEMO_FILE_CONTENT:
            reason = "文件线读回来的内容不对：demo 文件可能被改过，删掉它让引导重建一个。"
            self._set_step("first-task", "blocked", reason)
            self._save()
            return {"ok": False, "error": reason}
        code, raw = req("POST", base_url + "/desktop/mcp", token,
                        body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "Screenshot", "arguments": {}}})
        parsed = _parse_json(raw)
        if code != 200 or parsed is None or "result" not in parsed:
            detail = ""
            if parsed is not None and isinstance(parsed.get("error"), dict):
                detail = f"：{parsed['error'].get('message', '')}"
            reason = (f"桌面线截屏失败：HTTP {code}{detail}，"
                      "先确认桌面子进程在跑，再点“再试一次”。")
            self._set_step("first-task", "blocked", reason)
            self._save()
            return {"ok": False, "error": reason}
        self._set_step("first-task", "done",
                       f"读了 {demo_filename}，截了一张图（tier1 只读）")
        self._save()
        return {"ok": True,
                "file": {"root": "demo", "path": demo_filename},
                "screenshot": {"tool": "Screenshot", "tier": 1}}

    # -- 第 5 步 --------------------------------------------------------
    def run_step5(self, base_url: str, token: str | None, *,
                  handle=None, request=None) -> dict:
        """断线/异常引导：跑一次自检，确认断了能报出原因。

        一切正常 → done（异常引导已就绪）；查出问题 → blocked，
        原因 + 下一步写进状态，修好点 reconnect()（一键重连）再跑一次。
        """
        diag = diagnose(base_url, token, handle=handle,
                        tailscale_probe=self._probe, request=request)
        if diag["kind"] == "ok":
            self._set_step("recovery", "done", "自检通过：断了能报出原因")
            self._save()
            return {"ok": True, "diagnosis": diag}
        reason = f"{diag['reason']}下一步：{diag['next']}"
        self._set_step("recovery", "blocked", reason)
        self._save()
        return {"ok": False, "diagnosis": diag}

    def reconnect(self, base_url: str, token: str | None, *,
                  handle=None, request=None) -> dict:
        """一键重连：把第 5 步的自检再跑一次（修好后点它）。"""
        return self.run_step5(base_url, token, handle=handle, request=request)

    # -- 第 6 步 --------------------------------------------------------
    def complete(self) -> dict:
        """引导完成：第 1–5 步须全 done，否则拒绝，不假装完成。"""
        missing = [s for s in _ACTIONABLE
                   if self.state["steps"][s]["status"] != "done"]
        if missing:
            raise GuideError(
                "引导没走完，不能算完成：" + "、".join(missing) + " 还没走通")
        self.state["completed"] = True
        self.state["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                   time.gmtime())
        self._set_step("done", "done", "引导走完了")
        self.state["current_step"] = "done"
        self._save()
        return self.state

    def reopen(self) -> dict:
        """设置页“重新打开引导”：完成态清掉，从第一个没走完的步重走；
        全走完过就从第 1 步重走一遍。"""
        self.state["completed"] = False
        self.state["completed_at"] = None
        self.state["reopen_count"] = self.state.get("reopen_count", 0) + 1
        current = "tailscale"
        for step_id in _ACTIONABLE:
            if self.state["steps"][step_id]["status"] != "done":
                current = step_id
                break
        else:
            current = "tailscale"
        self.state["current_step"] = current
        self._save()
        return self.state


def _next_step(step_id: str) -> str:
    order = ["tailscale", "install", "roots", "first-task", "recovery", "done"]
    try:
        return order[order.index(step_id) + 1]
    except (ValueError, IndexError):
        return "done"
