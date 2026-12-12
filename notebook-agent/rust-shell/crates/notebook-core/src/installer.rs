//! 安装一行（方案 §⑤）—— 下载 → 双击 → 打开即用，三步装上（installer.py 的 Rust 移植）。
//!
//! 安装包形态定稿（B1-12）：单个 .exe 自安装（self-installing single exe），不选便携版。
//! 安装流程（7 步，每步计时；装不上就砍步骤、不加文档）：
//! 1. tailscale   前置自检（只探不装：第 1 步的安装+登录由引导第 1 步在安装前做完，
//!                这里只复核状态；没就绪记 warn 不阻塞安装，引导里会再报原因）
//! 2. copy        自复制到安装目录（%LOCALAPPDATA%\muse-win）
//! 3. sidecar     拷桌面子进程 windows-mcp.exe 到安装目录（捆进来的才拷；
//!                没捆不算安装失败，文件线照常用，桌面线报“未装 sidecar”）
//! 4. marker      写 installed.json（版本、安装时间、exe 路径）
//! 5. autostart   注册登录自启：计划任务（schtasks /create /sc onlogon），非 Windows 服务；
//!                自启托盘（--tray 旗标，托盘小窗本身由 B1-14 实现）
//! 6. token       生成令牌（TokenStore.ensure，0600，只存本机）；安装时不显示：
//!                完整显示一次留给用户第一次点「复制连接码」/「扫码」（.token-shown
//!                旗标文件；之后只显前 4 位）。令牌文件与服务共用同一份
//!                （install_dir/run/token，P1）；设置页显式点“重新生成”时再完整显示一次
//!                （P1：轮换 ≠ 重新生成；自动轮换仍不重复显示）。
//! 7. start-service 起服务（已装的 exe --tray --show-workbench），等 /api/health 通；
//!                工作台由这一次拉起直接打开，不另开浏览器（旧第 7 步 open_url 已删，
//!                它是 14:23 unauthorized 的成因：入口没有 `/` 路由、无登录页）。
//!
//! dry_run（Linux 沙箱 / 测试用）：只做文件动作（复制、写 marker、令牌生成），不做系统动作
//! （不注册计划任务、不起服务、不开浏览器），每步照常计时，记“simulated”。
//! Windows 打包与安装实测须在 Windows runner 上跑通，否则交回里写明“未在 Windows 上验证”，不许编结论。
//!
//! 卸载（§⑦④：卸载保留用户数据）：删计划任务 + 删 exe/marker/.token-shown；
//! roots/、audit.log、token 留下，并报路径。

use std::path::{Path, PathBuf};
use std::time::Instant;

use crate::qr;
use crate::token::TokenStore;

pub const INSTALLER_VERSION: &str = "0.1.0";
pub const APP_NAME: &str = "muse-win";
pub const TASK_NAME: &str = "muse-win";
pub const EXE_NAME: &str = "muse-win.exe";
/// 桌面子进程 sidecar 的出货名（Tauri externalBin 打包后与主 exe 同目录）。
pub const SIDECAR_EXE_NAME: &str = "windows-mcp.exe";
/// 开发期 binaries/ 下的原始名（带 target triple；build.rs 拷到 target 目录时去掉后缀）。
pub const SIDECAR_TRIPLE_NAME: &str = "windows-mcp-x86_64-pc-windows-msvc.exe";

#[derive(Debug)]
pub struct InstallError {
    pub message: String,
    pub steps: Vec<InstallStep>,
}

impl std::fmt::Display for InstallError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for InstallError {}

#[derive(Debug, Clone)]
pub struct InstallStep {
    pub name: String,
    pub ms: f64,
    pub ok: bool,
    pub detail: String,
}

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct TailscaleStatus {
    pub installed: Option<bool>,
    pub logged_in: Option<bool>,
    pub checked: bool,
    pub guidance: String,
}

/// Tailscale 状态自检（§⑤之二第 1 步）。
/// 非 Windows 上不探（checked=false，须在真机上复核，B2）；Windows 上 tailscale 命令不存在即没装，
/// `tailscale status --json` 的 BackendState == "Running" 即已登录。
pub fn default_tailscale_probe() -> TailscaleStatus {
    if !cfg!(windows) {
        return TailscaleStatus {
            installed: None,
            logged_in: None,
            checked: false,
            guidance: "这台电脑不是 Windows：连接状态要在 Windows 电脑上复核。".to_string(),
        };
    }
    let exe = match which_tailscale() {
        Some(e) => e,
        None => {
            return TailscaleStatus {
                installed: Some(false),
                logged_in: Some(false),
                checked: true,
                guidance: "还没装连接：点引导第 1 步装好、登上。".to_string(),
            }
        }
    };
    let out = std::process::Command::new(exe)
        .args(["status", "--json"])
        .output();
    match out {
        Ok(o) => {
            let text = String::from_utf8_lossy(&o.stdout);
            let state = serde_json::from_str::<serde_json::Value>(&text)
                .ok()
                .and_then(|v| v.get("BackendState").and_then(|s| s.as_str()).map(str::to_string))
                .unwrap_or_default();
            if state == "Running" {
                TailscaleStatus {
                    installed: Some(true),
                    logged_in: Some(true),
                    checked: true,
                    guidance: String::new(),
                }
            } else {
                TailscaleStatus {
                    installed: Some(true),
                    logged_in: Some(false),
                    checked: true,
                    guidance: "还没登上：点引导第 1 步打开登录页，用你的账号登一下。"
                        .to_string(),
                }
            }
        }
        Err(_) => TailscaleStatus {
            installed: Some(true),
            logged_in: Some(false),
            checked: true,
            guidance: "连接状态探不到：确认已登上，再点一次。".to_string(),
        },
    }
}

fn which_tailscale() -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path) {
            let cand = dir.join("tailscale.exe");
            if cand.is_file() {
                return Some(cand);
            }
            let cand = dir.join("tailscale");
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    // 刚装完时当前进程的 PATH 还是旧的：再直查默认安装目录。
    if let Some(pf) = std::env::var_os("ProgramFiles") {
        let cand = PathBuf::from(pf).join("Tailscale").join("tailscale.exe");
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

// ---------------------------------------------------------------------------
// 引导第 1 步：应用里直接帮用户装好连接、登上账号、开一直在线。
//
// 真实机制（2026-12-07 查实，见实现交回第二轮 §四；每条断言都有来源，
// 未在真机上实测的在交回里逐条标“未实测”）：
// 1. 下载：官方安装包直链 https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe，
//    Windows 自带 curl.exe 下到 %TEMP%（--max-time 300 防挂死）。
// 2. 安装：WiX Burn 安装包静默装：<安装包> /quiet /norestart（不交互、不重启）。
//    安装要管理员权限——安装包自己会弹确认框，用户点“是”即可。
// 3. 登录：tailscale.exe login，打开浏览器登录页；用户用自己的账号登
//    （Google/Microsoft 之类）。应用不能替用户登，也编不出“不用账号自动登上”
//    的流程——没账号先注册，有账号直接登。login 不等跑完：它在浏览器里等用户输账号，
//    短则几十秒，长则几分钟；拉起后即回，登完点“再试一次”复核。
// 4. 一直在线：tailscale.exe up --unattended=true（只在 Windows 上有；
//    默认只在当前登录的会话里连，登出/重启后就断，开了它才一直在线）。
//    要管理员权限，用 PowerShell Start-Process -Verb RunAs 弹一次确认框让用户点“是”
//    （-PassThru + exit $p.ExitCode 把子进程退出码带回来，失败才判得出来）。
// 哪一步失败都只回一句话原因 + 同一个按钮“再试一次”重试，不加第二个按钮，不卡死。
// ---------------------------------------------------------------------------

/// 官方安装包直链（pkgs.tailscale.com，发布方自己的域名）。
pub const TAILSCALE_SETUP_URL: &str =
    "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe";
pub const TAILSCALE_SETUP_FILENAME: &str = "tailscale-setup-latest.exe";

/// 下载命令（Windows 自带 curl.exe；--max-time 300 秒防挂死）。
pub fn build_tailscale_download_command(url: &str, dest: &Path) -> Vec<String> {
    vec![
        "curl.exe".to_string(),
        "-L".to_string(),
        "--fail".to_string(),
        "--max-time".to_string(),
        "300".to_string(),
        "-o".to_string(),
        dest.to_string_lossy().to_string(),
        url.to_string(),
    ]
}

/// 静默安装命令（WiX Burn 安装包：/quiet 不交互，/norestart 装完不重启）。
pub fn build_tailscale_install_command(installer: &Path) -> Vec<String> {
    vec![
        installer.to_string_lossy().to_string(),
        "/quiet".to_string(),
        "/norestart".to_string(),
    ]
}

/// 拉起登录：打开浏览器登录页（用户用自己的账号登）。
/// 调用方 spawn 后不等它跑完——它在浏览器里等用户输账号密码。
pub fn build_tailscale_login_command(exe: &Path) -> Vec<String> {
    vec![exe.to_string_lossy().to_string(), "login".to_string()]
}

/// 开一直在线：tailscale up --unattended=true（只在 Windows 上有）。
/// 要管理员权限：PowerShell Start-Process -Verb RunAs 弹一次确认框；
/// -PassThru + exit $p.ExitCode 把子进程退出码带回来。
pub fn build_tailscale_unattended_command(exe: &Path) -> Vec<String> {
    vec![
        "powershell.exe".to_string(),
        "-NoProfile".to_string(),
        "-Command".to_string(),
        format!(
            "$p = Start-Process -FilePath '{}' -ArgumentList 'up','--unattended=true' -Verb RunAs -Wait -PassThru; exit $p.ExitCode",
            exe.to_string_lossy()
        ),
    ]
}

#[derive(Debug)]
pub enum TailscaleSetupOutcome {
    /// 装好、登上、一直在线全通。
    Ready,
    /// 登录页已打开，等用户在浏览器里登完再点“再试一次”。
    LoginOpened,
}

#[derive(Debug)]
pub struct TailscaleSetupError {
    pub phase: &'static str,
    /// 给用户看的一句话（大白话，无禁词）。
    pub reason: String,
    /// 技术细节（进日志/错误字段，不直接当文案）。
    pub detail: String,
}

fn setup_err(phase: &'static str, reason: &str, detail: String) -> TailscaleSetupError {
    TailscaleSetupError {
        phase,
        reason: reason.to_string(),
        detail,
    }
}

fn run_cmd(cmd: &[String]) -> Result<std::process::Output, String> {
    if cmd.is_empty() {
        return Err("空命令".to_string());
    }
    std::process::Command::new(&cmd[0])
        .args(&cmd[1..])
        .output()
        .map_err(|e| e.to_string())
}

/// 引导第 1 步的真实动作：没装就下载+静默装，没登录就打开登录页，
/// 登上了就开一直在线。任何一步失败回一句话原因（reason），调用方
/// 用同一个按钮“再试一次”重跑本函数——不加第二个按钮。
pub fn setup_tailscale() -> Result<TailscaleSetupOutcome, TailscaleSetupError> {
    if !cfg!(windows) {
        return Err(setup_err(
            "not-windows",
            "这一步要在 Windows 电脑上跑，换台 Windows 电脑，点“再试一次”重来。",
            "setup_tailscale is Windows-only".to_string(),
        ));
    }
    let mut status = default_tailscale_probe();
    if status.installed != Some(true) {
        let dest = std::env::temp_dir().join(TAILSCALE_SETUP_FILENAME);
        let dl = build_tailscale_download_command(TAILSCALE_SETUP_URL, &dest);
        match run_cmd(&dl) {
            Ok(o) if o.status.success() => {}
            Ok(o) => {
                return Err(setup_err(
                    "download",
                    "没下载下来：检查网络，点“再试一次”重来。",
                    format!("curl exit={}", o.status),
                ));
            }
            Err(e) => {
                return Err(setup_err(
                    "download",
                    "没下载下来：检查网络，点“再试一次”重来。",
                    format!("curl spawn failed: {e}"),
                ));
            }
        }
        let inst = build_tailscale_install_command(&dest);
        match run_cmd(&inst) {
            Ok(o) if o.status.success() => {}
            Ok(o) => {
                return Err(setup_err(
                    "install",
                    "没装上：安装程序报错了，点“再试一次”重来。",
                    format!("installer exit={}", o.status),
                ));
            }
            Err(e) => {
                return Err(setup_err(
                    "install",
                    "没装上：安装程序报错了，点“再试一次”重来。",
                    format!("installer spawn failed: {e}"),
                ));
            }
        }
        status = default_tailscale_probe();
        if status.installed != Some(true) {
            return Err(setup_err(
                "install",
                "装完还是找不到，点“再试一次”重来。",
                "probe still not installed after silent install".to_string(),
            ));
        }
    }
    if status.logged_in != Some(true) {
        let Some(exe) = which_tailscale() else {
            return Err(setup_err(
                "login",
                "装好了但找不到程序，点“再试一次”重来。",
                "tailscale.exe not found after install".to_string(),
            ));
        };
        let login = build_tailscale_login_command(&exe);
        match std::process::Command::new(&login[0])
            .args(&login[1..])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
        {
            Ok(_) => return Ok(TailscaleSetupOutcome::LoginOpened),
            Err(e) => {
                return Err(setup_err(
                    "login",
                    "登录页没打开：点“再试一次”重来。",
                    format!("tailscale login spawn failed: {e}"),
                ));
            }
        }
    }
    let Some(exe) = which_tailscale() else {
        return Err(setup_err(
            "unattended",
            "登上了，但找不到程序开一直在线，点“再试一次”重来。",
            "tailscale.exe not found before unattended".to_string(),
        ));
    };
    let unatt = build_tailscale_unattended_command(&exe);
    match run_cmd(&unatt) {
        Ok(o) if o.status.success() => {}
        Ok(o) => {
            return Err(setup_err(
                "unattended",
                "登上了，但没开成一直在线：可能需要管理员权限，点“再试一次”，在弹出的窗口里点“是”。",
                format!("unattended exit={}", o.status),
            ));
        }
        Err(e) => {
            return Err(setup_err(
                "unattended",
                "登上了，但没开成一直在线：点“再试一次”重来。",
                format!("unattended spawn failed: {e}"),
            ));
        }
    }
    status = default_tailscale_probe();
    if status.installed == Some(true) && status.logged_in == Some(true) {
        Ok(TailscaleSetupOutcome::Ready)
    } else {
        Err(setup_err(
            "login",
            "登上了，但状态还没通，点“再试一次”。",
            "probe not ok after unattended".to_string(),
        ))
    }
}

/// 登录自启的计划任务命令（schtasks；/rl limited，不用管理员）。
pub fn build_autostart_command(exe_path: &Path) -> Vec<String> {
    vec![
        "schtasks".to_string(),
        "/create".to_string(),
        "/tn".to_string(),
        TASK_NAME.to_string(),
        "/tr".to_string(),
        format!("\"{}\" --tray", exe_path.display()),
        "/sc".to_string(),
        "onlogon".to_string(),
        "/rl".to_string(),
        "limited".to_string(),
        "/f".to_string(),
    ]
}

pub fn build_remove_task_command() -> Vec<String> {
    vec![
        "schtasks".to_string(),
        "/delete".to_string(),
        "/tn".to_string(),
        TASK_NAME.to_string(),
        "/f".to_string(),
    ]
}

pub struct Installer {
    pub install_dir: PathBuf,
    pub payload_path: Option<PathBuf>,
    pub port: u16,
    pub dry_run: bool,
    pub skip_tailscale_check: bool,
    pub exe_path: PathBuf,
    pub marker_path: PathBuf,
    pub token_path: PathBuf,
    shown_flag: PathBuf,
    shown_qr_svg: Option<String>,
    tailscale_status: Option<TailscaleStatus>,
    probe: Box<dyn Fn() -> TailscaleStatus + Send + Sync>,
}

impl Installer {
    pub fn new(
        install_dir: impl Into<PathBuf>,
        payload_path: Option<PathBuf>,
        port: u16,
        dry_run: bool,
        skip_tailscale_check: bool,
    ) -> Self {
        Self::with_probe(
            install_dir,
            payload_path,
            port,
            dry_run,
            skip_tailscale_check,
            Box::new(default_tailscale_probe),
        )
    }

    pub fn with_probe(
        install_dir: impl Into<PathBuf>,
        payload_path: Option<PathBuf>,
        port: u16,
        dry_run: bool,
        skip_tailscale_check: bool,
        probe: Box<dyn Fn() -> TailscaleStatus + Send + Sync>,
    ) -> Self {
        let install_dir = install_dir.into();
        let exe_path = install_dir.join(EXE_NAME);
        let marker_path = install_dir.join("installed.json");
        // P1：令牌文件与服务共用同一份（install_dir/run/token，即 AgentConfig
        // default_for_base(base_dir=install_dir/run) 的 token_file）。以前这里是
        // install_dir/token，与服务读的文件不是同一份：设置页 show_token_once
        // 显示的码不是入口正在用的码，复制了也连不上（401），重新生成也一样。
        let token_path = install_dir.join("run").join("token");
        let shown_flag = install_dir.join(".token-shown");
        Self {
            install_dir,
            payload_path,
            port,
            dry_run,
            skip_tailscale_check,
            exe_path,
            marker_path,
            token_path,
            shown_flag,
            shown_qr_svg: None,
            tailscale_status: None,
            probe,
        }
    }

    /// 第 1 步：Tailscale 前置自检（§⑤之二第 1 步的结论带过来）。
    pub fn preflight(&self) -> TailscaleStatus {
        (self.probe)()
    }

    /// 完整显示事件（明文 + 二维码，二者是同一事件）。
    /// 第一次调用返回 (令牌原文, 二维码 SVG 字符串) 并立 .token-shown 旗标；之后调用返回 (None, None)。
    /// 二维码 SVG 只进内存，绝不进步骤 detail / installed.json / 日志。
    fn show_once_pair(&mut self) -> Result<(Option<String>, Option<String>), std::io::Error> {
        let store = TokenStore::new(&self.token_path)?;
        let value = store
            .current()
            .unwrap_or_else(|| store.ensure().unwrap_or_default());
        if value.is_empty() {
            return Err(std::io::Error::other("令牌生成失败"));
        }
        self.show_given_token_once(&value)
    }

    /// 显式重新生成时清掉 .token-shown 旗标（P1）：用户在设置页点“重新生成”是显式动作，
    /// 新码要完整显示一次。自动轮换 / 吊销不调它（原口径不动：轮换后不重复显示、不清旗标）。
    pub fn clear_token_shown_flag(&self) -> std::io::Result<()> {
        if self.shown_flag.exists() {
            std::fs::remove_file(&self.shown_flag)?;
        }
        Ok(())
    }

    /// 给定令牌原文的完整显示事件（明文 + 二维码同一事件、同一旗标）：
    /// 旗标不在时返回 (Some, Some) 并立旗标，旗标在时返回 (None, None)。
    /// 重新生成命令用它显示服务正在用的 live 码（轮换刚返回的值 / store.current()），
    /// 不经过安装器自己的令牌文件——config.json 改过 token_file 时也显示对的码。
    pub fn show_given_token_once(
        &mut self,
        token: &str,
    ) -> Result<(Option<String>, Option<String>), std::io::Error> {
        if self.shown_flag.exists() {
            return Ok((None, None));
        }
        if token.is_empty() {
            return Err(std::io::Error::other("令牌为空"));
        }
        let svg = qr::token_qr_svg(token).map_err(std::io::Error::other)?;
        std::fs::write(&self.shown_flag, "shown once\n")?;
        self.shown_qr_svg = Some(svg.clone());
        Ok((Some(token.to_string()), Some(svg)))
    }

    /// 完整显示事件（明文 + 二维码一对）：第一次调用返回 (Some, Some)，之后 (None, None)。
    /// show_token_once / show_token_qr_once 分开调会丢二维码（第二次调时旗标已立），
    /// 须走这一对一次取走。
    pub fn show_token_pair_once(
        &mut self,
    ) -> Result<(Option<String>, Option<String>), std::io::Error> {
        self.show_once_pair()
    }

    /// 令牌完整显示一次，仅此次（第一次点「复制连接码」/「扫码」时消费）。
    pub fn show_token_once(&mut self) -> Result<Option<String>, std::io::Error> {
        Ok(self.show_once_pair()?.0)
    }

    /// 令牌的二维码完整显示一次，仅此次（与 show_token_once 同一事件、同一旗标）。
    pub fn show_token_qr_once(&mut self) -> Result<Option<String>, std::io::Error> {
        Ok(self.show_once_pair()?.1)
    }

    /// 完整显示事件里生成的二维码 SVG（内存里）；没发生过完整显示事件时是 None。
    pub fn shown_qr_svg(&self) -> Option<&str> {
        self.shown_qr_svg.as_deref()
    }

    /// 跑完 7 步；某步失败抛 InstallError（带已跑完的步骤）。
    pub fn install(&mut self) -> Result<Vec<InstallStep>, InstallError> {
        let mut steps: Vec<InstallStep> = Vec::new();
        macro_rules! run {
            ($name:expr, $body:expr) => {{
                let t0 = Instant::now();
                match $body {
                    Ok(detail) => {
                        steps.push(InstallStep {
                            name: $name.to_string(),
                            ms: (t0.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0,
                            ok: true,
                            detail,
                        });
                    }
                    Err(e) => {
                        let msg: String = e;
                        steps.push(InstallStep {
                            name: $name.to_string(),
                            ms: (t0.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0,
                            ok: false,
                            detail: "failed".to_string(),
                        });
                        return Err(InstallError {
                            message: format!("安装第 {} 步失败：{msg}", $name),
                            steps,
                        });
                    }
                }
            }};
        }
        run!("tailscale", self.step_tailscale());
        run!("copy", self.step_copy());
        run!("sidecar", self.step_sidecar());
        run!("marker", self.step_marker());
        run!("autostart", self.step_autostart());
        run!("token", self.step_token());
        run!("start-service", self.step_start_service());
        Ok(steps)
    }

    fn step_tailscale(&mut self) -> Result<String, String> {
        let status = self.preflight();
        self.tailscale_status = Some(status.clone());
        if self.skip_tailscale_check {
            return Ok("skipped by --skip-tailscale-check (CI only)".to_string());
        }
        if !status.checked {
            return Ok("未探（非 Windows，真机复核）".to_string());
        }
        if status.installed != Some(true) || status.logged_in != Some(true) {
            // 非阻塞：引导第 1 步已在安装前做完装+登，这里只复核状态；
            // 没就绪也不停住安装，记 warn，引导里会再报原因。
            // detail 里带 warn 标记，marker 的 tailscale_check 据此记 "warn"。
            return Ok(format!(
                "warn: 连接未就绪，安装继续：{}",
                status.guidance
            ));
        }
        Ok("installed + logged in".to_string())
    }

    fn step_copy(&mut self) -> Result<String, String> {
        let Some(payload) = &self.payload_path else {
            return Err("没有安装包 payload（--payload 未给）".to_string());
        };
        std::fs::create_dir_all(&self.install_dir).map_err(|e| e.to_string())?;
        std::fs::copy(payload, &self.exe_path).map_err(|e| e.to_string())?;
        Ok(format!("{} -> {}", payload.display(), self.exe_path.display()))
    }

    /// 第 3 步：拷桌面子进程 sidecar（windows-mcp.exe）到安装目录。
    /// 来源按顺序找：payload 旁边 → 当前 exe 旁边（NSIS 布局），两个名都试
    ///（出货名 windows-mcp.exe 与开发期带 triple 的原始名）。
    /// 找不到不算安装失败：文件线照常用，桌面线报“未装 sidecar”。
    fn step_sidecar(&mut self) -> Result<String, String> {
        let dest = self.install_dir.join(SIDECAR_EXE_NAME);
        if dest.is_file() {
            return Ok(format!("already in place: {}", dest.display()));
        }
        let mut sources: Vec<PathBuf> = Vec::new();
        if let Some(payload) = &self.payload_path {
            if let Some(dir) = payload.parent() {
                sources.push(dir.join(SIDECAR_EXE_NAME));
                sources.push(dir.join(SIDECAR_TRIPLE_NAME));
            }
        }
        if let Ok(current) = std::env::current_exe() {
            if let Some(dir) = current.parent() {
                sources.push(dir.join(SIDECAR_EXE_NAME));
                sources.push(dir.join(SIDECAR_TRIPLE_NAME));
            }
        }
        let mut last_copy_error: Option<String> = None;
        for src in &sources {
            if !src.is_file() {
                continue;
            }
            if src == &dest {
                return Ok(format!("already in place: {}", dest.display()));
            }
            // 复制是文件动作，dry_run 也真拷（dry_run 只跳系统动作：计划任务、起服务）。
            std::fs::create_dir_all(&self.install_dir).map_err(|e| e.to_string())?;
            // 拷失败（源损坏/被占用/被杀毒软件拦）不算安装失败：试下一个来源，
            // 全失败按“没捆”降级，文件线照常用（与找不到同一口径）。
            match std::fs::copy(src, &dest) {
                Ok(_) => return Ok(format!("{} -> {}", src.display(), dest.display())),
                Err(e) => {
                    last_copy_error = Some(format!("copy {} failed: {e}", src.display()));
                    continue;
                }
            }
        }
        Ok(match last_copy_error {
            Some(e) => format!(
                "sidecar not bundled (desktop unavailable, file line still works; {e})"
            ),
            None => {
                "sidecar not bundled (desktop unavailable, file line still works)".to_string()
            }
        })
    }

    fn step_marker(&mut self) -> Result<String, String> {
        let ts_check = if self.skip_tailscale_check {
            "skipped-by-flag"
        } else if !(self.tailscale_status.as_ref().map(|s| s.checked).unwrap_or(false)) {
            "not-checked-non-windows"
        } else if self
            .tailscale_status
            .as_ref()
            .map(|s| s.installed == Some(true) && s.logged_in == Some(true))
            .unwrap_or(false)
        {
            "ok"
        } else {
            // 连接未就绪但安装继续：记 warn，不记 ok、不记失败。
            "warn"
        };
        let mut record = serde_json::json!({
            "app": APP_NAME,
            "version": INSTALLER_VERSION,
            "installed_at": chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string(),
            "exe": self.exe_path.to_string_lossy(),
            "install_dir": self.install_dir.to_string_lossy(),
            "tailscale_check": ts_check,
            "port": self.port,
        });
        // B1-13：引导第 1 步的状态已先落进 installed.json，写 marker 时保留 "guide" 一节，
        // 不 whole-file 覆盖掉（否则引导状态丢了）。
        if let Ok(text) = std::fs::read_to_string(&self.marker_path) {
            if let Ok(existing) = serde_json::from_str::<serde_json::Value>(&text) {
                if let Some(guide) = existing.get("guide") {
                    record["guide"] = guide.clone();
                }
            }
        }
        let text = serde_json::to_string_pretty(&record).map_err(|e| e.to_string())?;
        std::fs::write(&self.marker_path, text).map_err(|e| e.to_string())?;
        Ok(self.marker_path.to_string_lossy().to_string())
    }

    fn step_autostart(&mut self) -> Result<String, String> {
        let cmd = build_autostart_command(&self.exe_path);
        if self.dry_run || !cfg!(windows) {
            return Ok(format!("simulated: {}", cmd.join(" ")));
        }
        let status = std::process::Command::new(&cmd[0])
            .args(&cmd[1..])
            .output()
            .map_err(|e| e.to_string())?;
        if !status.status.success() {
            return Err(format!("schtasks 注册失败：{}", status.status));
        }
        Ok(cmd.join(" "))
    }

    /// 补单：安装只生成 + 存码，不调 show_once_pair、不立 .token-shown 旗标。
    /// 完整显示一次的旗标只在代码真正把码显示给用户时消费（第 2 步首次点
    /// 「复制连接码」/「扫码」调 show_token_once，设置页显式重新生成调
    /// show_given_token_once）；安装时消费掉它，首次复制就得多走一步重新生成。
    fn step_token(&mut self) -> Result<String, String> {
        let store = TokenStore::new(&self.token_path).map_err(|e| e.to_string())?;
        store.ensure().map_err(|e| e.to_string())?;
        Ok("token generated".to_string())
    }

    fn step_start_service(&mut self) -> Result<String, String> {
        if self.dry_run || !cfg!(windows) {
            return Ok(format!(
                "simulated: start {} --tray --show-workbench, wait /api/health",
                self.exe_path.display()
            ));
        }
        // 只拉一次：已装的 exe 自己起服务并打开工作台；lib.rs 不再另拉一次。
        std::process::Command::new(&self.exe_path)
            .args(["--tray", "--show-workbench"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        crate::ensure_tls_provider();
        let client = reqwest::blocking::Client::new();
        let deadline = Instant::now() + std::time::Duration::from_secs(10);
        while Instant::now() < deadline {
            if let Ok(resp) = client
                .get(format!("http://127.0.0.1:{}/api/health", self.port))
                .timeout(std::time::Duration::from_secs(2))
                .send()
            {
                if resp.status() == reqwest::StatusCode::OK {
                    return Ok(format!("service up on 127.0.0.1:{}", self.port));
                }
            }
            std::thread::sleep(std::time::Duration::from_millis(500));
        }
        Err("服务起不来：/api/health 10 秒未通".to_string())
    }

    /// 卸载：删计划任务 + 删 exe/marker/.token-shown；用户数据保留。
    pub fn uninstall(&mut self) -> Vec<InstallStep> {
        let mut steps: Vec<InstallStep> = Vec::new();
        macro_rules! run {
            ($name:expr, $body:expr) => {{
                let t0 = Instant::now();
                match $body {
                    Ok(detail) => steps.push(InstallStep {
                        name: $name.to_string(),
                        ms: (t0.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0,
                        ok: true,
                        detail,
                    }),
                    Err(e) => {
                        let msg: String = e;
                        steps.push(InstallStep {
                            name: $name.to_string(),
                            ms: (t0.elapsed().as_secs_f64() * 1000.0 * 10.0).round() / 10.0,
                            ok: false,
                            detail: msg,
                        });
                    }
                }
            }};
        }
        run!("remove-task", self.uninstall_remove_task());
        run!("remove-files", self.uninstall_remove_files());
        run!("keep-data", self.uninstall_keep_data());
        steps
    }

    fn uninstall_remove_task(&mut self) -> Result<String, String> {
        let cmd = build_remove_task_command();
        if self.dry_run || !cfg!(windows) {
            return Ok(format!("simulated: {}", cmd.join(" ")));
        }
        let status = std::process::Command::new(&cmd[0])
            .args(&cmd[1..])
            .output()
            .map_err(|e| e.to_string())?;
        if !status.status.success() {
            return Err(format!("schtasks 删除失败：{}", status.status));
        }
        Ok(cmd.join(" "))
    }

    fn uninstall_remove_files(&mut self) -> Result<String, String> {
        let names = [EXE_NAME, "installed.json", ".token-shown"];
        if self.dry_run {
            return Ok(format!("simulated: remove {}", names.join(", ")));
        }
        let mut removed: Vec<&str> = Vec::new();
        for (path, name) in [
            (&self.exe_path, EXE_NAME),
            (&self.marker_path, "installed.json"),
            (&self.shown_flag, ".token-shown"),
        ] {
            if std::fs::remove_file(path).is_ok() {
                removed.push(name);
            }
        }
        Ok(format!(
            "removed: {}",
            if removed.is_empty() {
                "nothing".to_string()
            } else {
                removed.join(", ")
            }
        ))
    }

    fn uninstall_keep_data(&mut self) -> Result<String, String> {
        let kept: Vec<String> = [
            self.install_dir.join("roots"),
            self.install_dir.join("audit.log"),
            self.token_path.clone(),
        ]
        .iter()
        .filter(|p| p.exists())
        .map(|p| p.to_string_lossy().to_string())
        .collect();
        Ok(format!(
            "kept user data: {}",
            if kept.is_empty() {
                "none".to_string()
            } else {
                kept.join(", ")
            }
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok_probe() -> TailscaleStatus {
        TailscaleStatus {
            installed: Some(true),
            logged_in: Some(true),
            checked: true,
            guidance: String::new(),
        }
    }

    #[test]
    fn install_dry_run_seven_steps_and_token_shown_once() {
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 1024]).unwrap();
        let install_dir = dir.join("app");
        let mut inst = Installer::with_probe(
            &install_dir,
            Some(payload),
            18795,
            true,
            false,
            Box::new(ok_probe),
        );
        let steps = inst.install().unwrap();
        assert_eq!(steps.len(), 7);
        assert!(steps.iter().all(|s| s.ok));
        assert_eq!(
            steps.iter().map(|s| s.name.as_str()).collect::<Vec<_>>(),
            vec!["tailscale", "copy", "sidecar", "marker", "autostart", "token", "start-service"]
        );
        // 补单：安装只生成 + 存码，不消费“完整显示一次”：安装后第一次拿得到
        // （第 2 步首次点“复制连接码”直接成功），第二次拿不到；二维码 SVG 只在
        // 第一次显示时才进内存，安装后还是 None。
        assert_eq!(steps[5].name, "token");
        assert_eq!(steps[5].detail, "token generated");
        assert!(inst.shown_qr_svg().is_none());
        let first = inst.show_token_once().unwrap();
        assert!(first.is_some());
        let live = TokenStore::new(&inst.token_path)
            .unwrap()
            .current()
            .unwrap();
        assert_eq!(first.as_deref(), Some(live.as_str()));
        assert!(inst.shown_qr_svg().is_some());
        assert!(inst.show_token_once().unwrap().is_none());
        // 卸载 dry-run：只记 simulated，不动系统。
        let un = inst.uninstall();
        assert_eq!(un.len(), 3);
        assert!(un.iter().all(|s| s.ok));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn install_then_first_copy_succeeds_then_no_second_show() {
        // 补单接受路径：安装 → 第 2 步首次点“复制连接码”直接成功（明文 + 二维码
        // 同一事件，一次调用一对取走，与 commands::show_token_once 同款）→ 再调不显示；
        // 显示的码就是服务正在用的码（同一份 run/token 文件）。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 64]).unwrap();
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload),
            18795,
            true,
            false,
            Box::new(ok_probe),
        );
        inst.install().unwrap();
        let (shown, qr) = inst.show_token_pair_once().unwrap();
        assert!(shown.is_some());
        assert!(qr.is_some());
        let live = TokenStore::new(&inst.token_path)
            .unwrap()
            .current()
            .unwrap();
        assert_eq!(shown.as_deref(), Some(live.as_str()));
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        assert!(inst.show_token_pair_once().unwrap().1.is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn installer_token_file_is_the_service_token_file() {
        // P1 回归：安装器写令牌的文件必须就是服务启动时读的那份（base_dir/run/token），
        // 否则设置页 show_token_once 拿到的不是入口正在用的码，复制了也连不上（401）。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        let inst = Installer::new(dir.join("app"), None, 18795, true, false);
        let cfg = crate::config::AgentConfig::default_for_base(&dir.join("app").join("run"));
        assert_eq!(inst.token_path, cfg.token_file);
        std::fs::remove_dir_all(dir).unwrap_or(());
    }

    #[test]
    fn tailscale_missing_does_not_block_install() {
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 64]).unwrap();
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload),
            18795,
            true,
            false,
            Box::new(|| TailscaleStatus {
                installed: Some(false),
                logged_in: Some(false),
                checked: true,
                guidance: "还没装连接".to_string(),
            }),
        );
        // 连接未就绪不再阻塞安装：7 步全过，第 1 步记 warn。
        let steps = inst.install().unwrap();
        assert_eq!(steps.len(), 7);
        assert!(steps.iter().all(|s| s.ok));
        assert_eq!(steps[0].name, "tailscale");
        assert!(steps[0].detail.starts_with("warn:"));
        let marker: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(dir.join("app").join("installed.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(marker["tailscale_check"], "warn");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn sidecar_step_copies_bundled_exe_and_missing_is_not_fatal() {
        // 捆进来的 sidecar（放 payload 旁边）被拷到安装目录。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        // 带 MZ 头：纯零/纯文本的假 .exe 在 Windows runner 上会被 Defender 隔离，
        // 文件写完就消失，sidecar 步只能落到别的来源上拷、报损坏。
        let mut fake_exe = b"MZ".to_vec();
        fake_exe.resize(64, 0);
        std::fs::write(&payload, &fake_exe).unwrap();
        let mut fake_sidecar = b"MZfake-sidecar".to_vec();
        fake_sidecar.resize(64, 0);
        std::fs::write(dir.join("windows-mcp.exe"), &fake_sidecar).unwrap();
        // dry_run=true：文件动作真做（拷 sidecar），系统动作跳过——
        // 否则 Windows 上 start-service 会真拉起假 payload exe，报 os error 216。
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload.clone()),
            18795,
            true,
            true,
            Box::new(ok_probe),
        );
        let steps = inst.install().unwrap();
        assert_eq!(steps[2].name, "sidecar");
        assert!(steps[2].ok);
        assert_eq!(
            std::fs::read(dir.join("app").join("windows-mcp.exe")).unwrap(),
            fake_sidecar
        );
        // 没捆 sidecar 也不算安装失败（步骤 ok，detail 写明原因）。
        let dir2 = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir2).unwrap();
        let payload2 = dir2.join("payload.exe");
        std::fs::write(&payload2, &fake_exe).unwrap();
        let mut inst2 = Installer::with_probe(
            dir2.join("app"),
            Some(payload2),
            18795,
            true,
            true,
            Box::new(ok_probe),
        );
        let steps2 = inst2.install().unwrap();
        assert!(steps2.iter().all(|s| s.ok));
        assert!(steps2[2].detail.contains("not bundled"));
        std::fs::remove_dir_all(dir).unwrap();
        std::fs::remove_dir_all(dir2).unwrap();
    }

    #[test]
    fn autostart_command_shape() {
        let cmd = build_autostart_command(Path::new("C:\\Users\\x\\AppData\\Local\\muse-win\\muse-win.exe"));
        assert_eq!(cmd[0], "schtasks");
        assert!(cmd.contains(&"/sc".to_string()));
        assert!(cmd.contains(&"onlogon".to_string()));
        assert!(cmd.contains(&"/rl".to_string()));
        assert!(cmd.contains(&"limited".to_string()));
        assert!(cmd.iter().any(|a| a.contains("--tray")));
    }

    #[test]
    fn regenerate_clears_flag_and_shows_new_token_once() {
        // P1 接受路径：安装（旗标未立，补单）→ 第 2 步首次复制成功、消费掉唯一一次
        // 显示 → 丢码 → 显式重新生成（轮换 + 清旗标）→ 新码完整显示一次
        // （明文 + 二维码同一事件）→ 再调不显示；
        // 自动轮换不清旗标 → 仍不显示（回归不断）。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 64]).unwrap();
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload),
            18795,
            true,
            false,
            Box::new(ok_probe),
        );
        inst.install().unwrap();
        // 安装后旗标未立：第 2 步首次复制成功，第二次显示不到。
        assert!(inst.show_token_pair_once().unwrap().0.is_some());
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        // 自动轮换（只换文件，不清旗标）：仍显示不到。
        let store = TokenStore::new(&inst.token_path).unwrap();
        let rotated = store.rotate().unwrap();
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        // 显式重新生成：清旗标 → 新码完整显示一次，明文 + 二维码同一事件。
        inst.clear_token_shown_flag().unwrap();
        let (shown, qr) = inst.show_token_pair_once().unwrap();
        assert_eq!(shown.as_deref(), Some(rotated.as_str()));
        assert!(qr.is_some());
        // 只一次：再调不显示。
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        // 显示的确实是服务正在用的码：服务侧现读同一文件，值一致。
        let live = TokenStore::new(&inst.token_path)
            .unwrap()
            .current()
            .unwrap();
        assert_eq!(shown.as_deref(), Some(live.as_str()));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn regenerate_after_revoke_shows_new_token_once() {
        // P1：吊销后（文件删了）再点重新生成：rotate 在空 store 上生成新码
        // → 清旗标 → 新码完整显示一次；吊销本身不清旗标（原口径）。
        // 补单：安装不再立旗标，先由第 2 步首次复制消费掉唯一一次显示，再测吊销。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 64]).unwrap();
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload),
            18795,
            true,
            false,
            Box::new(ok_probe),
        );
        inst.install().unwrap();
        assert!(inst.show_token_pair_once().unwrap().0.is_some());
        let store = TokenStore::new(&inst.token_path).unwrap();
        store.revoke();
        assert!(store.current().is_none());
        // 吊销不清旗标：显示不到。
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        // 显式重新生成：新码 → 清旗标 → 完整显示一次。
        let new_token = store.rotate().unwrap();
        inst.clear_token_shown_flag().unwrap();
        let (shown, qr) = inst.show_token_pair_once().unwrap();
        assert_eq!(shown.as_deref(), Some(new_token.as_str()));
        assert!(qr.is_some());
        assert!(inst.show_token_pair_once().unwrap().0.is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn show_given_token_once_is_flag_gated() {
        // 给定 live 码显示一次：旗标立着时不显示，清掉后显示给定值（与文件内容无关），只一次。
        let dir = std::env::temp_dir()
            .join(format!("muse-install-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let payload = dir.join("payload.exe");
        std::fs::write(&payload, vec![0u8; 64]).unwrap();
        let mut inst = Installer::with_probe(
            dir.join("app"),
            Some(payload),
            18795,
            true,
            false,
            Box::new(ok_probe),
        );
        inst.install().unwrap();
        // 补单：安装不再立旗标，先由第 2 步首次复制消费掉唯一一次显示，再测给定码。
        assert!(inst.show_token_pair_once().unwrap().0.is_some());
        let live = crate::token::generate();
        assert!(inst.show_given_token_once(&live).unwrap().0.is_none());
        inst.clear_token_shown_flag().unwrap();
        let (shown, qr) = inst.show_given_token_once(&live).unwrap();
        assert_eq!(shown.as_deref(), Some(live.as_str()));
        assert!(qr.is_some());
        assert!(inst.show_given_token_once(&live).unwrap().0.is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn tailscale_setup_commands_shape() {
        let dest =
            Path::new("C:\\Users\\x\\AppData\\Local\\Temp\\tailscale-setup-latest.exe");
        let dl = build_tailscale_download_command(TAILSCALE_SETUP_URL, dest);
        assert_eq!(dl[0], "curl.exe");
        assert!(dl.contains(&"--fail".to_string()));
        assert!(dl.contains(&"--max-time".to_string()));
        assert!(
            dl.last()
                .unwrap()
                .starts_with("https://pkgs.tailscale.com/")
        );
        let inst = build_tailscale_install_command(dest);
        assert_eq!(inst[1], "/quiet");
        assert_eq!(inst[2], "/norestart");
        let exe = Path::new("C:\\Program Files\\Tailscale\\tailscale.exe");
        let login = build_tailscale_login_command(exe);
        assert_eq!(
            login,
            vec![exe.to_string_lossy().to_string(), "login".to_string()]
        );
        let unatt = build_tailscale_unattended_command(exe);
        assert_eq!(unatt[0], "powershell.exe");
        assert!(unatt[3].contains("--unattended=true"));
        assert!(unatt[3].contains("-Verb RunAs"));
        assert!(unatt[3].contains("exit $p.ExitCode"));
    }

    #[test]
    fn tailscale_setup_not_windows_in_sandbox() {
        if cfg!(windows) {
            return;
        }
        let e = setup_tailscale().unwrap_err();
        assert_eq!(e.phase, "not-windows");
        assert!(!e.reason.contains("Tailscale"));
        assert!(e.reason.contains("Windows"));
    }
}
