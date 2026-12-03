"""主进程启动器 —— 令牌 → 子进程监管 → 统一入口。

启动顺序（与出货的 Tauri/Rust 壳一致）：
  1. 读配置（config.json；--config 指定；缺省用 run/config.json，
     不存在则用内置默认：开发 profile + run/roots/demo 一个根）。
  2. 令牌：TokenStore.ensure()（B1-12 接线①）——token_file 存在
     则读，不存在则生成并原子写（0600），只存本机文件（对应 pin
     token.rs save()；绝不通过响应返回）。EntryConfig 接 token_store，
     入口每次现取当前令牌（轮换/吊销立即生效）。
  3. 建默认授权目录（B1-12 接线③）：base_dir 下的根目录不存在
     就先建好，再起服务；base_dir 外的根不自动建，缺了就拒绝启动
     （validate_roots 报错，托盘小窗原样报原因）。
  4. 起桌面子进程（监管器接管；沙箱默认 stub，出货 --child-exe
     指打包好的 windows-mcp.exe）。
  5. 起统一入口（只绑 127.0.0.1）。
  6. 收到 SIGINT/SIGTERM：先停入口，再停子进程（JobObject 等价
     回收见 supervisor.py），最后退出。

启动校验报错（B1-12 接线④）：白名单格式非法、授权目录缺失、
令牌形状非法、子进程起不来，一律走 report_startup_error()——
只把原因原样送 stderr（托盘小窗的接线口，B1-14 呈现），不打
traceback，main() 返回 2。

端口取值：--port / NOTEBOOK_AGENT_PORT > config.port > profile 默认。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading

from . import child as child_mod
from . import token as token_mod
from .audit import UnifiedLog
from .entry import DEFAULT_PORT, DEV_PORT, EntryConfig, EntryServer, resolve_port
from .supervisor import Supervisor

DEFAULT_TOKEN_FILE = "run/token"
DEFAULT_LOG_FILE = "run/audit.log"
DEFAULT_CONFIG_FILE = "run/config.json"


def default_config(base_dir: str) -> dict:
    return {
        "profile": "development",
        "port": None,
        "child_port": child_mod.DEFAULT_CHILD_PORT,
        "token_file": os.path.join(base_dir, "token"),
        "log_file": os.path.join(base_dir, "audit.log"),
        "allowlist": ["127.0.0.1/32"],
        "roots": {
            "demo": {
                "path": os.path.join(base_dir, "roots", "demo"),
                "read": True,
                "write": True,
            }
        },
    }


def load_config(path: str, base_dir: str) -> dict:
    cfg = default_config(base_dir)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        cfg.update(user)
    return cfg


def report_startup_error(message: str) -> None:
    """启动校验报错：原因原样送 stderr，不打 traceback。

    托盘小窗的接线口（B1-14）：B1-14 的托盘进程调 start_service()
    时捕获同样的 ValueError / OSError，把 str(exc) 原样贴进小窗；
    沙箱里 main() 调本函数写 stderr，返回码 2。
    """
    print(f"startup error: {message}", file=sys.stderr, flush=True)


def ensure_roots(roots: dict, base_dir: str) -> list[str]:
    """启动前建好默认授权目录（B1-12 接线③）。

    只建 base_dir 内的根（默认 demo 根 run/roots/demo）；base_dir
    外的根不自动建——缺了就由 EntryConfig 的 validate_roots()
    拒绝启动并报原因（不替用户在任意路径上建目录）。
    返回本次新建的目录列表（供日志/测试核对）。
    """
    base = os.path.abspath(base_dir)
    created = []
    for alias, entry in (roots or {}).items():
        path = (entry or {}).get("path", "")
        if not path:
            continue
        if not os.path.abspath(path).startswith(base + os.sep):
            continue  # base_dir 外的根：不自动建，等 validate_roots 判
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            created.append(path)
    return created


def build_child_command(child_exe: str | None, *, child_port: int,
                        token: str, token_file: str) -> list[str]:
    """子进程启动命令：出货 --child-exe 指 windows-mcp.exe，否则沙箱 stub。

    轮换后重建命令也走这里（B1-12 接线②）：出货形态带新 --auth-key，
    stub 形态从 token_file 现读新令牌（stub 启动时 load 文件）。
    """
    if child_exe:
        return child_mod.build_real_command(child_exe, port=child_port,
                                           token=token)
    return child_mod.build_stub_command(port=child_port,
                                        token_file=token_file)


def approve_request(approvals, approval_id: str,
                    approver: str = "local-user") -> bool:
    """托盘弹窗“允许”的接线（B1-12 接线⑤）：同进程直接调
    ApprovalManager.approve。批准接口绝不暴露为 HTTP 端点
    （entry.py 里没有 /approve 路由；远端调用方永远不能自己批）。"""
    return approvals.approve(approval_id, approver=approver)


def deny_request(approvals, approval_id: str,
                 approver: str = "local-user") -> bool:
    """托盘弹窗“拒绝”的接线（同上，调 ApprovalManager.deny）。"""
    return approvals.deny(approval_id, approver=approver)


class TokenDisplay:
    """设置页“已显二维码”的内存态（只在内存里，不落盘、不进日志）。

    模型（对应真实产品里设置页组件的状态）：
      - 安装事件里设置页从 Installer.shown_qr_svg 取走 SVG 后调
        show_qr() 记下；二维码与明文是同一事件，只显示一次。
      - 轮换 / 吊销时 ServiceHandle 立即调 clear()：屏上已显的旧
        码当场消失，不留一个解码出旧令牌的码挂在屏上（旧令牌已
        401，码留着也是死的，还会被人误扫）。
      - 新令牌的二维码只在与明文完整显示同一事件里出现：轮换后
        没有完整显示事件（渲染稿定稿：完整显示只有安装那一次），
        所以 rotate_token() 只清不补；要不要给轮换后补一次显示，
        由组长定，不在本单自行加。
    """

    def __init__(self) -> None:
        self._qr_svg: str | None = None

    @property
    def qr_svg(self) -> str | None:
        """当前屏上显示的二维码 SVG；没显示或已被清掉时是 None。"""
        return self._qr_svg

    def show_qr(self, svg: str) -> None:
        """记下安装事件里显示的二维码 SVG（只在内存里）。"""
        self._qr_svg = svg

    def clear(self) -> None:
        """清掉已显二维码（轮换 / 吊销时调用，立即生效）。"""
        self._qr_svg = None


class ServiceHandle:
    """起好的服务：入口 + 子进程 + 令牌 + 日志（main() 与 B1-14 共用）。

    rotate_token() 是 B1-12 接线②的落点：设置页 / 托盘点“轮换令牌”
    时调它，不直接调 TokenStore.rotate()——只换文件里的令牌不重启
    子进程，桌面线会 401（子进程还拿旧 key）。
    """

    def __init__(self, *, server: EntryServer, supervisor: Supervisor,
                 store: token_mod.TokenStore, log: UnifiedLog,
                 entry_cfg: EntryConfig, child_exe: str | None,
                 child_port: int, base_dir: str):
        self.server = server
        self.supervisor = supervisor
        self.store = store
        self.log = log
        self.entry_cfg = entry_cfg
        self.child_exe = child_exe
        self.child_port = child_port
        self.base_dir = base_dir
        # 设置页“已显二维码”的内存态：安装事件里记下，轮换 / 吊销
        # 时清掉（见 TokenDisplay）。不落盘、不进日志。
        self.display = TokenDisplay()

    @property
    def port(self) -> int:
        return self.server.port

    @property
    def approvals(self):
        """托盘弹窗接线⑤的入口：approve_request(self.approvals, id)。"""
        return self.entry_cfg.approvals

    def rotate_token(self, *, ready_timeout: float = 30.0) -> str:
        """轮换令牌并重启子进程（B1-12 接线②；顺序写死）。

        全程持有 entry_cfg.rotation_lock（B2-7 风险 2 的轮换门）：
        轮换进行中，入口桌面线转发先等锁放开再发，不把新令牌发给
        还拿旧 key 的子进程——轮换窗口期桌面线不再 401；文件线
        不走这把锁，轮换中照常用。锁在 finally 里放开，超时抛错
        也不留死锁。
        1. TokenStore.rotate() 先换文件里的令牌（入口下一次校验即用
           新值，旧令牌立即失效）；旧令牌一死，屏上已显的旧二维码
           当场清掉（display.clear()，不留死码等人误扫）；2. 监管器
           重启子进程并带新 --auth-key（stub 形态从 token_file 现读）；
           3. 等子进程 /health 就绪才返回。返回新令牌。
        就绪超时抛 RuntimeError：旧令牌已失效、子进程未就绪——
        托盘小窗报这个错，不静默放行、不回滚旧令牌（回滚会把已
        失效的旧令牌复活，等于两个令牌同时有效）。
        新令牌的二维码不在这里补：轮换后没有完整显示事件（完整
        显示只有安装那一次），要不要补由组长定，不自行加。
        """
        with self.entry_cfg.rotation_lock:
            new_token = self.store.rotate()
            self.display.clear()  # 旧令牌已死，旧二维码当场清掉，不留死码
            command = build_child_command(
                self.child_exe, child_port=self.child_port, token=new_token,
                token_file=self.store.path)
            ready_url = f"http://127.0.0.1:{self.child_port}/health"
            ok = self.supervisor.restart_with_command(
                command, ready_url=ready_url, ready_timeout=ready_timeout)
            self.log.record_system(
                text=f"token rotated, child restarted ready={ok}")
            if not ok:
                raise RuntimeError(
                    "令牌已轮换，但桌面子进程重启后未就绪（/health 未通）")
            return new_token

    def revoke_token(self) -> None:
        """吊销令牌（托盘 / 设置页点“吊销”时调它，不直接调
        TokenStore.revoke()）。

        令牌文件删掉 + 内存清掉，之后 current() 是 None、入口一律
        401（与直接调 store.revoke() 同语义，见 test_b1_10
        test_revoke_blocks_everything）；屏上已显的旧二维码当场清
        掉（display.clear()）。不重启子进程、不回滚。
        """
        self.store.revoke()
        self.display.clear()  # 旧令牌已死，旧二维码当场清掉，不留死码
        self.log.record_system(text="token revoked")

    def stop(self) -> None:
        self.server.stop()
        self.supervisor.stop()
        self.log.record_system(text="entry stopped")


def start_service(*, base_dir: str, cfg: dict,
                  child_exe: str | None = None,
                  port_override: int | None = None) -> ServiceHandle:
    """按“令牌 → 子进程 → 入口”顺序起服务（B1-12 接线①③④）。

    校验失败（令牌形状非法、白名单格式非法、授权目录缺失、子进程
    起不来）抛 ValueError / OSError，消息即托盘小窗要报的原因；
    main() 捕获后走 report_startup_error()，B1-14 的托盘直接贴
    str(exc)。成功返回 ServiceHandle（调用方负责 stop()）。
    """
    os.makedirs(base_dir, exist_ok=True)

    port = resolve_port(config_port=cfg.get("port"),
                        port_override=port_override,
                        profile=cfg.get("profile", "development"))
    child_port = int(cfg.get("child_port", child_mod.DEFAULT_CHILD_PORT))

    # ① TokenStore 接入：启动时 ensure，无令牌则生成（0600，只存本机）。
    token_file = cfg.get("token_file", os.path.join(base_dir, "token"))
    store = token_mod.TokenStore(token_file)
    token = store.ensure()

    log = UnifiedLog(cfg.get("log_file", os.path.join(base_dir, "audit.log")))

    def on_child_event(kind: str, text: str) -> None:
        log.record_system(text=f"supervisor {kind}: {text}")
        print(f"[supervisor] {kind}: {text}", flush=True)

    # ③ 启动前建好 base_dir 内的默认根目录（validate_roots 之前）。
    created = ensure_roots(cfg.get("roots", {}), base_dir)
    for path in created:
        log.record_system(text=f"root created: {path}")

    supervisor = Supervisor(
        build_child_command(child_exe, child_port=child_port, token=token,
                            token_file=token_file),
        env=child_mod.child_env(), on_event=on_child_event)
    supervisor.start()
    log.record_system(
        text=f"desktop child started pid={supervisor.status()['pid']}")

    try:
        entry_cfg = EntryConfig(token=token, port=port, child_port=child_port,
                                roots=cfg.get("roots", {}),
                                allowlist=cfg.get("allowlist", ["127.0.0.1/32"]),
                                log=log, token_store=store,
                                desktop_dir=cfg.get("desktop_dir"))
        # desktop_dir 未配时默认取首根（见 EntryConfig）；出货时安装器
        # 须把真实桌面目录写进 config（B2-7 风险 1 的相对路径基准）。
        server = EntryServer(entry_cfg)
        server.start()
    except Exception:
        # 入口校验失败（白名单/授权目录/令牌）：子进程已起，须先停干净
        # 再把错抛给调用方，否则 stub 子进程泄漏、占住 child_port。
        supervisor.stop()
        raise
    return ServiceHandle(server=server, supervisor=supervisor, store=store,
                         log=log, entry_cfg=entry_cfg, child_exe=child_exe,
                         child_port=child_port, base_dir=base_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="notebook-agent")
    ap.add_argument("--config", default=None)
    ap.add_argument("--port", type=int, default=None,
                    help="端口覆盖（最高优先级；另可用环境变量 NOTEBOOK_AGENT_PORT）")
    ap.add_argument("--profile", choices=["production", "development"],
                    default=None)
    ap.add_argument("--child-exe", default=None,
                    help="出货形态：打包好的 windows-mcp.exe 路径；不给则用沙箱 stub")
    ap.add_argument("--base-dir", default="run")
    ap.add_argument("--tray", action="store_true",
                    help="托盘模式：登录自启时由计划任务带此旗标启动；"
                         "托盘小窗本身由 B1-14 实现，本单只接受旗标并"
                         "起服务（不另开窗口、不改行为）")
    args = ap.parse_args(argv)

    base_dir = args.base_dir
    cfg = load_config(args.config or os.path.join(base_dir, "config.json"),
                      base_dir)
    if args.profile:
        cfg["profile"] = args.profile
    port_override = args.port
    if port_override is None and os.environ.get("NOTEBOOK_AGENT_PORT"):
        try:
            port_override = int(os.environ["NOTEBOOK_AGENT_PORT"])
        except ValueError:
            pass

    try:
        handle = start_service(base_dir=base_dir, cfg=cfg,
                               child_exe=args.child_exe,
                               port_override=port_override)
    except (ValueError, OSError) as exc:
        # ④ 启动校验报错原样送 stderr（托盘小窗接线口），不打 traceback。
        report_startup_error(str(exc))
        return 2

    if args.tray:
        print("[tray] tray mode requested (tray window by B1-14)", flush=True)
    print(f"unified entry listening on 127.0.0.1:{handle.port} "
          f"(profile={cfg.get('profile')}, child_port={handle.child_port})",
          flush=True)

    stop = threading.Event()

    def _sig(*_):
        stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while not stop.wait(timeout=0.5):
            if (not handle.supervisor.is_alive()
                    and handle.supervisor.state == "crash-loop"):
                print("[supervisor] child in crash-loop, entry keeps running "
                      "(desktop line returns 502)", flush=True)
                stop.wait(timeout=5)
    finally:
        handle.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
