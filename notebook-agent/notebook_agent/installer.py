"""安装一行（方案 §⑤）—— 下载 → 双击 → 贴令牌，三步装上。

安装包形态定稿（B1-12，本单定）：
  单个 .exe 自安装（self-installing single exe），不选便携版。
  理由：便携版要用户自己选文件夹、自己建登录自启（多两步，
  违背“下载后不用解压、不用另装东西”）；自安装版下载后双击即装：
  自复制到安装目录 → 注册登录自启 → 起托盘 → 打开工作台，
  不用解压、不用另装 Python、不用敲命令、不用改环境变量。
  安装包内嵌 Python 3.14 runtime（PyInstaller onefile +
  --collect-all，B1-0 结论唯一通路；打包见 packaging/，
  Windows runner 上验）。

安装流程（7 步，每步计时；装不上就砍步骤、不加文档）：
  1. tailscale   前置自检（§⑤之二第 1 步的结论带过来，不重复问）：
     已装已登录 → 直接进第 2 步；已装未登录 → 给登录引导，登上
     再进；没装 → 给官方下载链接 + 安装引导，装完回本步复核。
     安装器本身不配 Tailscale（§⑤“不用手动配 Tailscale”）。
     没装/未登录时安装停住并报引导，不静默跳过。--skip-tailscale-check
     只供 CI（Windows runner 上没有 Tailscale）验证安装 mechanics，
     真实用户安装不许用，跳过时记进 installed.json。
  2. copy        自复制到安装目录（%LOCALAPPDATA%\\NotebookAgent）。
  3. marker      写 installed.json（版本、安装时间、exe 路径）。
  4. autostart   注册登录自启：计划任务（schtasks /create /sc onlogon），
     非 Windows 服务；自启托盘（--tray 旗标，托盘小窗本身由 B1-14 实现）。
  5. token       生成令牌（TokenStore.ensure，0600，只存本机）；
     安装时自动生成的令牌在设置页完整显示一次，仅此次
     （.token-shown 旗标文件；之后只显前 4 位）。
  6. start-service 起服务（已装的 exe --tray），等 /api/health 通。
  7. workbench   自动打开工作台（http://127.0.0.1:<port>/）。

dry_run（Linux 沙箱 / 测试用）：只做文件动作（复制、写 marker、
令牌生成），不做系统动作（不注册计划任务、不起服务、不开浏览器），
每步照常计时，记“simulated”。Windows 打包与安装实测须在
Windows runner 上跑通（见 packaging/），否则交回里写明
“未在 Windows 上验证”，不许编结论。

卸载（§⑦④：卸载保留用户数据）：删计划任务 + 删 exe/marker/
.token-shown；roots/、audit.log、token 留下，并报路径。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field

from . import qr_token
from . import token as token_mod
from .entry import DEV_PORT

INSTALLER_VERSION = "0.1.0"
APP_NAME = "NotebookAgent"
TASK_NAME = "NotebookAgent"
EXE_NAME = "notebook-agent.exe"
TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download"


class InstallError(Exception):
    """安装失败：带已跑完的步骤（exc.steps），供交回/托盘报原因。"""

    def __init__(self, message: str, steps: list | None = None):
        super().__init__(message)
        self.steps = steps or []


@dataclass
class InstallStep:
    """一步的计时与结果（交回里的“各步耗时”即此表）。"""

    name: str
    ms: float
    ok: bool
    detail: str = ""


def default_tailscale_probe() -> dict:
    """Tailscale 状态自检（§⑤之二第 1 步）。

    返回 {"installed": bool|None, "logged_in": bool|None,
    "guidance": str, "checked": bool}。非 Windows 上不探（checked=False，
    须在真机上复核，B2）；Windows 上 tailscale 命令不存在即没装，
    `tailscale status --json` 的 BackendState == "Running" 即已登录。
    """
    if sys.platform != "win32":
        return {"installed": None, "logged_in": None, "checked": False,
                "guidance": "非 Windows：Tailscale 状态须在真机上复核（B2）"}
    exe = shutil.which("tailscale")
    if exe is None:
        return {"installed": False, "logged_in": False, "checked": True,
                "guidance": f"没装 Tailscale：先去 {TAILSCALE_DOWNLOAD_URL} "
                            "下载安装并登录，再双击安装包"}
    try:
        out = subprocess.run([exe, "status", "--json"],
                             capture_output=True, text=True, timeout=5)
        state = json.loads(out.stdout or "{}").get("BackendState", "")
        if state == "Running":
            return {"installed": True, "logged_in": True, "checked": True,
                    "guidance": ""}
        return {"installed": True, "logged_in": False, "checked": True,
                "guidance": "Tailscale 已装、未登录：打开 Tailscale 登账号，"
                            "登上再双击安装包"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"installed": True, "logged_in": False, "checked": True,
                "guidance": "Tailscale 状态探不到：打开 Tailscale 确认已登录，"
                            "再双击安装包"}


def build_autostart_command(exe_path: str) -> list[str]:
    """登录自启的计划任务命令（schtasks；/rl limited，不用管理员）。"""
    return ["schtasks", "/create", "/tn", TASK_NAME,
            "/tr", f'"{exe_path}" --tray',
            "/sc", "onlogon", "/rl", "limited", "/f"]


def build_remove_task_command() -> list[str]:
    return ["schtasks", "/delete", "/tn", TASK_NAME, "/f"]


class Installer:
    """安装一行：7 步，每步计时；dry_run 只做文件动作。"""

    def __init__(self, *, install_dir: str, payload_path: str | None = None,
                 port: int = DEV_PORT, dry_run: bool = False,
                 tailscale_probe=None, skip_tailscale_check: bool = False):
        self.install_dir = install_dir
        self.payload_path = payload_path
        self.port = port
        self.dry_run = dry_run
        self._probe = tailscale_probe or default_tailscale_probe
        self.skip_tailscale_check = skip_tailscale_check
        self.exe_path = os.path.join(install_dir, EXE_NAME)
        self.marker_path = os.path.join(install_dir, "installed.json")
        self.token_path = os.path.join(install_dir, "token")
        self._shown_flag = os.path.join(install_dir, ".token-shown")
        self._shown_qr_svg: str | None = None  # 安装事件里生成的二维码
        # SVG（只在内存里，设置页读一次；轮换 / 吊销后由 TokenDisplay
        # 清掉，见 main.py；绝不写进 installed.json、日志、响应）。
        self._tailscale_status: dict | None = None  # install() 第 1 步填

    # -- 步骤 ------------------------------------------------------------
    def preflight(self) -> dict:
        """第 1 步：Tailscale 前置自检（§⑤之二第 1 步的结论带过来）。"""
        return self._probe()

    def _show_once_pair(self) -> tuple[str | None, str | None]:
        """完整显示事件（明文 + 二维码，二者是同一事件）。

        第一次调用返回 (令牌原文, 二维码 SVG 字符串) 并立
        .token-shown 旗标；之后调用返回 (None, None)。明文与二维
        码共用一个旗标，不另开后门：先调明文、后调二维码（或反过来）
        都只能拿到一半，另一半是 None——设置页在同一次事件里把
        两样一起取走，取不走的没有第二次机会。
        二维码 SVG 只进 self._shown_qr_svg（内存），不进日志、
        不进 installed.json、不进步骤 detail（detail 会落盘/打印，
        SVG 串绝不能进）。
        """
        if os.path.exists(self._shown_flag):
            return None, None
        store = token_mod.TokenStore(self.token_path)
        value = store.current() or store.ensure()
        svg = qr_token.token_qr_svg(value)
        with open(self._shown_flag, "w", encoding="utf-8") as f:
            f.write("shown once\n")
        self._shown_qr_svg = svg
        return value, svg

    def show_token_once(self) -> str | None:
        """安装时自动生成的令牌在设置页完整显示一次，仅此次。

        第一次调用返回令牌原文并立 .token-shown 旗标；之后调用返回
        None（调用方改显 display_token，只给前 4 位）。令牌原文只
        出现在设置页这一次，不进日志、不进 installed.json。
        （同一事件里二维码也一起生成，见 show_token_qr_once。）
        """
        return self._show_once_pair()[0]

    def show_token_qr_once(self) -> str | None:
        """安装时令牌的二维码在设置页完整显示一次，仅此次。

        与 show_token_once 同一事件、同一 .token-shown 旗标：第一
        次调用返回二维码 SVG 字符串（内存里，解码即令牌原文）；
        之后调用返回 None。设置页只在内存里留 SVG，不存文件、
        不进日志。轮换 / 吊销后旧二维码即失效（见 main.py
        TokenDisplay），新二维码只在与明文完整显示同一事件里出现，
        轮换后不单独开一次展示。
        """
        return self._show_once_pair()[1]

    @property
    def shown_qr_svg(self) -> str | None:
        """安装事件里生成的二维码 SVG（内存里）；没发生过完整显示
        事件时是 None。设置页在安装事件里读它，读完自己存在内存里；
        轮换 / 吊销时由 TokenDisplay 清掉已显的码。"""
        return self._shown_qr_svg

    def workbench_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def install(self) -> list[InstallStep]:
        """跑完 7 步；某步失败抛 InstallError（带已跑完的步骤）。"""
        steps: list[InstallStep] = []

        def run(name: str, fn):
            t0 = time.monotonic()
            try:
                detail = fn()
                steps.append(InstallStep(name, round((time.monotonic() - t0) * 1000, 1),
                                         True, detail or ""))
            except InstallError:
                steps.append(InstallStep(name, round((time.monotonic() - t0) * 1000, 1),
                                         False, "failed"))
                raise
            except Exception as exc:
                steps.append(InstallStep(name, round((time.monotonic() - t0) * 1000, 1),
                                         False, str(exc)))
                raise InstallError(f"安装第 {name} 步失败：{exc}", steps) from exc

        def _tailscale() -> str:
            status = self.preflight()
            self._tailscale_status = status
            if self.skip_tailscale_check:
                return "skipped by --skip-tailscale-check (CI only)"
            if not status.get("checked"):
                return "未探（非 Windows，真机复核）"
            if not status.get("installed") or not status.get("logged_in"):
                raise InstallError(
                    "Tailscale 前置未过，安装停住：" + status["guidance"], steps)
            return "installed + logged in"

        def _copy() -> str:
            if self.payload_path is None:
                raise InstallError("没有安装包 payload（--payload 未给）", steps)
            os.makedirs(self.install_dir, exist_ok=True)
            shutil.copy2(self.payload_path, self.exe_path)
            return f"{self.payload_path} -> {self.exe_path}"

        def _marker() -> str:
            # tailscale_check 如实记：ok 只在真探过且已装已登录时；
            # 非 Windows 没探过记 not-checked，CI 跳过记 skipped-by-flag。
            if self.skip_tailscale_check:
                ts_check = "skipped-by-flag"
            elif not (self._tailscale_status or {}).get("checked"):
                ts_check = "not-checked-non-windows"
            else:
                ts_check = "ok"
            record = {
                "app": APP_NAME, "version": INSTALLER_VERSION,
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "exe": self.exe_path, "install_dir": self.install_dir,
                "tailscale_check": ts_check,
                "port": self.port,
            }
            # B1-13：引导第 1 步的状态已先落进 installed.json，写 marker
            # 时保留 "guide" 一节，不 whole-file 覆盖掉（否则引导状态丢了）。
            try:
                with open(self.marker_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if isinstance(existing, dict) and "guide" in existing:
                    record["guide"] = existing["guide"]
            except (OSError, ValueError):
                pass
            with open(self.marker_path, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
            return self.marker_path

        def _autostart() -> str:
            cmd = build_autostart_command(self.exe_path)
            if self.dry_run or sys.platform != "win32":
                return "simulated: " + " ".join(cmd)
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            return " ".join(cmd)

        def _token() -> str:
            store = token_mod.TokenStore(self.token_path)
            store.ensure()
            shown, _svg = self._show_once_pair()
            # 二维码 SVG 与明文同一事件生成，只进 self._shown_qr_svg
            # （内存），绝不进步骤 detail（detail 会落盘/打印）。
            return ("token generated, shown once in setup page"
                    if shown is not None else "token already shown once")

        def _start_service() -> str:
            if self.dry_run or sys.platform != "win32":
                return f"simulated: start {self.exe_path} --tray, wait /api/health"
            subprocess.Popen([self.exe_path, "--tray"],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             creationflags=subprocess.DETACHED_PROCESS)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{self.port}/api/health",
                            timeout=2) as resp:
                        if resp.status == 200:
                            return f"service up on 127.0.0.1:{self.port}"
                except OSError:
                    pass
                time.sleep(0.5)
            raise InstallError("服务起不来：/api/health 10 秒未通", steps)

        def _workbench() -> str:
            url = self.workbench_url()
            if self.dry_run or sys.platform != "win32":
                return f"simulated: open {url}"
            import webbrowser
            webbrowser.open(url)
            return url

        run("tailscale", _tailscale)
        run("copy", _copy)
        run("marker", _marker)
        run("autostart", _autostart)
        run("token", _token)
        run("start-service", _start_service)
        run("workbench", _workbench)
        return steps

    def uninstall(self) -> list[InstallStep]:
        """卸载：删计划任务 + 删 exe/marker/.token-shown；用户数据保留。

        保留：roots/、audit.log、token（§⑦④卸载保留用户数据），
        并在步骤 detail 里报路径。dry_run / 非 Windows 上只记
        “simulated”，不动系统。
        """
        steps: list[InstallStep] = []

        def run(name: str, fn):
            t0 = time.monotonic()
            try:
                detail = fn()
                steps.append(InstallStep(name, round((time.monotonic() - t0) * 1000, 1),
                                         True, detail or ""))
            except Exception as exc:
                steps.append(InstallStep(name, round((time.monotonic() - t0) * 1000, 1),
                                         False, str(exc)))

        def _remove_task() -> str:
            cmd = build_remove_task_command()
            if self.dry_run or sys.platform != "win32":
                return "simulated: " + " ".join(cmd)
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return " ".join(cmd)
            output = (result.stdout or "") + (result.stderr or "")
            # 任务本来就不存在（例如 dry-run 安装没注册过、或用户已手动
            # 删掉）：卸载应幂等，不算失败。英文 runner 的报错是
            # "ERROR: The system cannot find the file specified."，
            # 按它识别；其他失败仍报错（CI 运行 #1 的失败 2 就是这一步）。
            if "cannot find the file specified" in output.lower():
                return "task not present (nothing to remove)"
            raise InstallError(
                f"schtasks /delete 失败（rc={result.returncode}）："
                f"{output.strip()}")

        def _remove_files() -> str:
            names = [os.path.basename(p) for p in
                     (self.exe_path, self.marker_path, self._shown_flag)]
            if self.dry_run:
                return "simulated: remove " + ", ".join(names)
            removed = []
            for path in (self.exe_path, self.marker_path, self._shown_flag):
                try:
                    os.unlink(path)
                    removed.append(os.path.basename(path))
                except FileNotFoundError:
                    pass
            return "removed: " + (", ".join(removed) if removed else "nothing")

        def _keep_data() -> str:
            kept = [p for p in (os.path.join(self.install_dir, "roots"),
                                os.path.join(self.install_dir, "audit.log"),
                                self.token_path)
                    if os.path.exists(p)]
            return ("kept user data: " + (", ".join(kept) if kept else "none"))

        run("remove-task", _remove_task)
        run("remove-files", _remove_files)
        run("keep-data", _keep_data)
        return steps


def run_install_timing(install_dir: str, payload_path: str,
                       *, skip_tailscale_check: bool = False) -> list[InstallStep]:
    """沙箱计时：dry_run 跑一遍安装，打印各步耗时（毫秒）。

    计的是安装逻辑（复制/marker/令牌），不认 5 分钟数字——真机
    总耗时以 B2 真人实测为准。返回步骤表（交回里贴这张表）。
    skip_tailscale_check 只供 CI：Windows runner 上没有 Tailscale，
    不跳过会在第 1 步就停住（CI 运行 #1 的失败 6）；真实用户安装
    不许跳过（默认值 False）。
    """
    installer = Installer(install_dir=install_dir, payload_path=payload_path,
                          dry_run=True, skip_tailscale_check=skip_tailscale_check)
    t0 = time.monotonic()
    steps = installer.install()
    total = round((time.monotonic() - t0) * 1000, 1)
    print(f"install timing (dry-run, sandbox Linux): total {total} ms")
    for step in steps:
        print(f"  {step.name:<14} {step.ms:>8.1f} ms  "
              f"{'ok' if step.ok else 'FAILED'}  {step.detail}")
    return steps


def _default_payload() -> str | None:
    """打包好的 exe（frozen 时）就是正在跑的 exe 本身；沙箱里没有，
    须 --payload 显式给。"""
    if getattr(sys, "frozen", False):
        return sys.executable
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="notebook-agent-installer")
    sub = ap.add_subparsers(dest="command", required=True)
    p_install = sub.add_parser("install", help="安装一行（7 步）")
    p_install.add_argument("--install-dir", required=True)
    p_install.add_argument("--payload", default=None)
    p_install.add_argument("--port", type=int, default=DEV_PORT)
    p_install.add_argument("--dry-run", action="store_true")
    p_install.add_argument("--skip-tailscale-check", action="store_true",
                           help="只供 CI：Windows runner 上没有 Tailscale；"
                                "真实用户安装不许用")
    p_uninstall = sub.add_parser("uninstall", help="卸载（保留用户数据）")
    p_uninstall.add_argument("--install-dir", required=True)
    p_uninstall.add_argument("--dry-run", action="store_true")
    sub.add_parser("preflight", help="只跑 Tailscale 前置自检")
    p_timing = sub.add_parser("timing", help="沙箱计时（dry-run 跑一遍安装）")
    p_timing.add_argument("--install-dir", required=True)
    p_timing.add_argument("--payload", required=True)
    p_timing.add_argument("--skip-tailscale-check", action="store_true",
                          help="只供 CI：Windows runner 上没有 Tailscale；"
                               "真实用户安装不许用")
    args = ap.parse_args(argv)

    if args.command == "preflight":
        print(json.dumps(default_tailscale_probe(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "timing":
        run_install_timing(args.install_dir, args.payload,
                           skip_tailscale_check=args.skip_tailscale_check)
        return 0
    if args.command == "uninstall":
        installer = Installer(install_dir=args.install_dir,
                              dry_run=args.dry_run)
        for step in installer.uninstall():
            print(f"  {step.name:<14} {step.ms:>8.1f} ms  "
                  f"{'ok' if step.ok else 'FAILED'}  {step.detail}")
        return 0
    # install
    payload = args.payload or _default_payload()
    installer = Installer(install_dir=args.install_dir, payload_path=payload,
                          port=args.port, dry_run=args.dry_run,
                          skip_tailscale_check=args.skip_tailscale_check)
    try:
        steps = installer.install()
    except InstallError as exc:
        for step in exc.steps:
            print(f"  {step.name:<14} {step.ms:>8.1f} ms  "
                  f"{'ok' if step.ok else 'FAILED'}  {step.detail}")
        print(f"install failed: {exc}", file=sys.stderr)
        return 1
    for step in steps:
        print(f"  {step.name:<14} {step.ms:>8.1f} ms  ok  {step.detail}")
    print(f"installed to {args.install_dir}; workbench: {installer.workbench_url()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
