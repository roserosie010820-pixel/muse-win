//! 主进程启动器 —— 令牌 → 子进程监管 → 统一入口（main.py 的 Rust 移植）。
//!
//! 启动顺序（与出货的 Tauri/Rust 壳一致）：
//! 1. 读配置（config.json；缺省用 base_dir/config.json，不存在则用内置默认：开发 profile + run/roots/demo 一个根）。
//! 2. 令牌：TokenStore.ensure()——token_file 存在则读，不存在则生成并原子写（0600），只存本机文件
//!    （对应 pin token.rs save()；绝不通过响应返回）。EntryConfig 接 token_store，入口每次现取当前令牌
//!    （轮换/吊销立即生效）。
//! 3. 建默认授权目录：base_dir 下的根目录不存在就先建好，再起服务；base_dir 外的根不自动建，
//!    缺了就拒绝启动（validate_roots 报错，托盘小窗原样报原因）。
//! 4. 起桌面子进程（监管器接管；沙箱默认 stub，出货 --child-exe 指打包好的 windows-mcp.exe）。
//! 5. 起统一入口（只绑 127.0.0.1）。
//! 6. 收到 SIGINT/SIGTERM：先停入口，再停子进程（JobObject 等价回收见 supervisor.rs），最后退出。
//!
//! 启动校验报错：白名单格式非法、授权目录缺失、令牌形状非法、子进程起不来，一律走
//! report_startup_error()——只把原因原样送 stderr（托盘小窗的接线口，B1-14 呈现），不打
//! traceback，调用方返回码 2。
//!
//! 端口取值：--port / NOTEBOOK_AGENT_PORT > config.port > profile 默认。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::audit::Audit;
use crate::child;
use crate::config::{AgentConfig, RootEntry};
use crate::entry::{EntryServer, EntryState};
use crate::supervisor::{Supervisor, SupervisorEvent};
use crate::token::TokenStore;

pub const DEFAULT_TOKEN_FILE: &str = "run/token";
pub const DEFAULT_LOG_FILE: &str = "run/audit.log";
pub const DEFAULT_CONFIG_FILE: &str = "run/config.json";

/// 默认配置（base_dir 相关的路径落到 base_dir 内；与 main.py default_config 同款）。
pub fn default_config(base_dir: &Path) -> AgentConfig {
    AgentConfig::default_for_base(base_dir)
}

pub fn load_config(path: &Path, base_dir: &Path) -> Result<AgentConfig, String> {
    AgentConfig::load_from(path, base_dir).map_err(|e| e.to_string())
}

/// 启动校验报错：原因原样送 stderr，不打 traceback。
/// 托盘小窗的接线口（B1-14）：B1-14 的托盘进程调 start_service() 时捕获同样的错误，
/// 把消息原样贴进小窗；沙箱里 main() 调本函数写 stderr，返回码 2。
pub fn report_startup_error(message: &str) {
    eprintln!("startup error: {message}");
}

/// 启动前建好默认授权目录。
/// 只建 base_dir 内的根（默认 demo 根 run/roots/demo）；base_dir 外的根不自动建——缺了就由
/// EntryState 的 validate_roots() 拒绝启动并报原因（不替用户在任意路径上建目录）。
/// 返回本次新建的目录列表（供日志/测试核对）。
pub fn ensure_roots(
    roots: &std::collections::BTreeMap<String, RootEntry>,
    base_dir: &Path,
) -> Result<Vec<PathBuf>, std::io::Error> {
    let base = std::fs::canonicalize(base_dir).unwrap_or_else(|_| base_dir.to_path_buf());
    let mut created = Vec::new();
    for entry in roots.values() {
        let path = &entry.path;
        if path.as_os_str().is_empty() {
            continue;
        }
        let abs = if path.is_absolute() {
            path.clone()
        } else {
            base.join(path)
        };
        if !abs.starts_with(&base) {
            continue; // base_dir 外的根：不自动建，等 validate_roots 判
        }
        if !abs.is_dir() {
            std::fs::create_dir_all(&abs)?;
            created.push(abs);
        }
    }
    Ok(created)
}

/// 沙箱 stub 子进程只在开发/测试时放行（环境变量 NOTEBOOK_AGENT_ALLOW_STUB=1）。
/// 出货默认：有 sidecar 文件就用 sidecar，没有就不用 stub 顶——文件线照常起，
/// 桌面线报“未装 sidecar”，不拿一个假子进程充数。
pub fn stub_allowed() -> bool {
    std::env::var("NOTEBOOK_AGENT_ALLOW_STUB").map(|v| v == "1").unwrap_or(false)
}

/// 桌面子进程状态（三态区分，托盘与工作台共用同一口径）：
/// Running（在跑）/ Restarting（退避重启中）/ Missing（未装 sidecar）/
/// StartFailed（装了但起不来）/ CrashLoop（已崩溃，60 秒内意外退出超 10 次）/ Stopped（已停）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChildStatus {
    Running,
    Restarting,
    Missing,
    StartFailed,
    CrashLoop,
    Stopped,
}

impl ChildStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            ChildStatus::Running => "running",
            ChildStatus::Restarting => "restarting",
            ChildStatus::Missing => "missing",
            ChildStatus::StartFailed => "start-failed",
            ChildStatus::CrashLoop => "crash-loop",
            ChildStatus::Stopped => "stopped",
        }
    }

    /// 状态条/托盘上给用户看的一句话（说原因，不只说状态）。
    pub fn label_zh(&self) -> &'static str {
        match self {
            ChildStatus::Running => "已连接",
            ChildStatus::Restarting => "桌面子进程重启中",
            ChildStatus::Missing => "未装桌面子进程（文件读写正常，桌面操作暂不可用）",
            ChildStatus::StartFailed => "桌面子进程启动失败",
            ChildStatus::CrashLoop => "桌面子进程已崩溃（反复退出，已停住）",
            ChildStatus::Stopped => "桌面子进程已停",
        }
    }
}

/// 从监管器快照算桌面子进程状态。sidecar_installed=false（监管器 disabled）
/// 即 Missing——与“起了又挂”严格区分。
pub fn child_status_of(status: &crate::supervisor::SupervisorStatus) -> ChildStatus {
    if status.disabled {
        return ChildStatus::Missing;
    }
    if status.alive {
        return ChildStatus::Running;
    }
    match status.state {
        crate::supervisor::SupervisorState::CrashLoop => ChildStatus::CrashLoop,
        crate::supervisor::SupervisorState::Restarting => ChildStatus::Restarting,
        crate::supervisor::SupervisorState::Stopped => {
            if status.spawn_error.is_some() {
                ChildStatus::StartFailed
            } else {
                ChildStatus::Stopped
            }
        }
        _ => ChildStatus::Stopped,
    }
}

/// 本机设备名（状态条/托盘显示用，不写死）：Windows 读 COMPUTERNAME，
/// 其他系统读 HOSTNAME，都没有就报“本机”。
pub fn local_device_name() -> String {
    for var in ["COMPUTERNAME", "HOSTNAME"] {
        if let Ok(name) = std::env::var(var) {
            let name = name.trim().to_string();
            if !name.is_empty() {
                return name;
            }
        }
    }
    "本机".to_string()
}

/// 安装/启动失败时给用户看的原生弹窗（release 下没有控制台，eprintln 用户看不见）。
/// Windows 用 MessageBoxW；其他系统是空操作（沙箱/开发看 stderr 就够了）。
pub fn show_error_dialog(title: &str, message: &str) {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};
        let title_w: Vec<u16> = title.encode_utf16().chain(std::iter::once(0)).collect();
        let msg_w: Vec<u16> = message.encode_utf16().chain(std::iter::once(0)).collect();
        unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                msg_w.as_ptr(),
                title_w.as_ptr(),
                MB_OK | MB_ICONERROR,
            );
        }
    }
    #[cfg(not(windows))]
    {
        let _ = (title, message);
    }
}

/// sidecar 默认路径（按顺序找，第一个存在的算数；找不到返回 None，不编一个假路径）：
/// 1. 环境变量 NOTEBOOK_AGENT_CHILD_EXE（开发/测试覆盖）；
/// 2. 安装目录下的 windows-mcp.exe（NSIS 装完即在此；installer 的 sidecar 步也拷到这里）；
/// 3. 当前 exe 旁边的 windows-mcp.exe（Tauri externalBin 打包后与主 exe 同目录）；
/// 4. 当前 exe 旁边的 windows-mcp-<target-triple>.exe（开发期 binaries/ 下的原始名）。
/// 注意：Tauri build.rs 拷 sidecar 到 target 目录时会把 -<triple> 后缀去掉，
/// 所以出货形态走第 2/3 条，第 4 条只供开发期。
pub fn default_sidecar_exe(install_dir: &Path) -> Option<String> {
    if let Ok(exe) = std::env::var("NOTEBOOK_AGENT_CHILD_EXE") {
        let exe = exe.trim().to_string();
        if !exe.is_empty() {
            return Some(exe);
        }
    }
    let mut candidates: Vec<PathBuf> = vec![install_dir.join("windows-mcp.exe")];
    if let Ok(current) = std::env::current_exe() {
        if let Some(dir) = current.parent() {
            candidates.push(dir.join("windows-mcp.exe"));
            candidates.push(dir.join("windows-mcp-x86_64-pc-windows-msvc.exe"));
        }
    }
    candidates
        .into_iter()
        .find(|p| p.is_file())
        .map(|p| p.to_string_lossy().to_string())
}

/// 子进程启动命令：出货 --child-exe 指 windows-mcp.exe，否则沙箱 stub。
/// 轮换后重建命令也走这里：出货形态带新 --auth-key，stub 形态从 token_file 现读新令牌。
/// 没有 sidecar 且 stub 未放行时返回 None——调用方起 disabled 监管器（文件线照常），
/// 不拿 python3 stub 顶出货默认。
pub fn build_child_command(
    child_exe: Option<&str>,
    child_port: u16,
    token: &str,
    token_file: &Path,
    python_exe: &str,
    python_path: Option<&str>,
) -> Option<(Vec<String>, Vec<(String, String)>)> {
    match child_exe {
        Some(exe) => Some((
            child::build_real_command(exe, child_port, token),
            child::child_env(&[]),
        )),
        None => {
            if !stub_allowed() {
                return None;
            }
            let (cmd, extra) = child::build_stub_command(
                python_exe,
                child_port,
                &token_file.to_string_lossy(),
                python_path,
            );
            let mut env = child::child_env(&[]);
            env.extend(extra);
            Some((cmd, env))
        }
    }
}

/// 托盘弹窗“允许”的接线：同进程直接调 ApprovalManager.approve。
/// 批准接口绝不暴露为 HTTP 端点（entry.rs 里没有 /approve 路由；远端调用方永远不能自己批）。
pub fn approve_request(
    approvals: &crate::approvals::ApprovalManager,
    approval_id: &str,
    approver: &str,
) -> bool {
    approvals.approve(approval_id, approver)
}

/// 托盘弹窗“拒绝”的接线（同上，调 ApprovalManager.deny）。
pub fn deny_request(
    approvals: &crate::approvals::ApprovalManager,
    approval_id: &str,
    approver: &str,
) -> bool {
    approvals.deny(approval_id, approver)
}

/// 设置页“已显二维码”的内存态（只在内存里，不落盘、不进日志）。
/// - 完整显示事件里显示的二维码 SVG 由 show_token_pair_once 直接返回给调用方；
///   show_qr() 目前无调用方（死路径，留待将来接线），qr_svg() 在此之前恒为 None。
//    二维码与明文是同一事件，只显示一次。
/// - 轮换 / 吊销时 ServiceHandle 立即调 clear()：屏上已显的旧码当场消失，不留一个解码出旧令牌的码挂在屏上。
/// - 新令牌的二维码只在与明文完整显示同一事件里出现：rotate_token() 本身不产生显示事件，
///   只清不补；完整显示事件只有第 2 步首次复制/扫码与设置页显式重新生成（regenerate_token，P1）。
pub struct TokenDisplay {
    qr_svg: std::sync::Mutex<Option<String>>,
}

impl TokenDisplay {
    pub fn new() -> Self {
        Self {
            qr_svg: std::sync::Mutex::new(None),
        }
    }

    /// 当前屏上显示的二维码 SVG；没显示或已被清掉时是 None。
    pub fn qr_svg(&self) -> Option<String> {
        self.qr_svg.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    /// 记下完整显示事件里显示的二维码 SVG（只在内存里）。
    /// 注：目前无调用方（死路径，留待将来接线）；显示路径直接返回 qr_svg，见 installer.rs show_token_pair_once。
    pub fn show_qr(&self, svg: &str) {
        *self.qr_svg.lock().unwrap_or_else(|e| e.into_inner()) = Some(svg.to_string());
    }

    /// 清掉已显二维码（轮换 / 吊销时调用，立即生效）。
    pub fn clear(&self) {
        *self.qr_svg.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }
}

impl Default for TokenDisplay {
    fn default() -> Self {
        Self::new()
    }
}

/// 起好的服务：入口 + 子进程 + 令牌 + 日志（main() 与 B1-14 共用）。
pub struct ServiceHandle {
    pub server: EntryServer,
    pub supervisor: Arc<Supervisor>,
    pub store: Arc<TokenStore>,
    pub log: Arc<Audit>,
    pub entry_state: Arc<EntryState>,
    pub child_exe: Option<String>,
    pub child_port: u16,
    pub base_dir: PathBuf,
    /// 设置页“已显二维码”的内存态：完整显示事件里记下，轮换 / 吊销时清掉。不落盘、不进日志。
    /// 注：目前 show_qr() 无调用方，qr_svg() 恒为 None，除非将来接线。
    pub display: TokenDisplay,
}

impl ServiceHandle {
    pub fn port(&self) -> u16 {
        self.server.port()
    }

    /// 桌面子进程状态（托盘与工作台共用同一口径，见 ChildStatus）。
    pub fn child_status(&self) -> ChildStatus {
        child_status_of(&self.supervisor.status())
    }

    /// 托盘弹窗接线⑤的入口：approve_request(self.approvals(), id)。
    pub fn approvals(&self) -> &crate::approvals::ApprovalManager {
        &self.entry_state.approvals
    }

    /// 轮换令牌并重启子进程（B1-12 接线②；顺序写死）。
    /// 1. TokenStore.rotate() 先换文件里的令牌（入口下一次校验即用新值，旧令牌立即失效）；
    ///    旧令牌一死，屏上已显的旧二维码当场清掉（display.clear()，不留死码等人误扫）；
    /// 2. 监管器重启子进程并带新 --auth-key（stub 形态从 token_file 现读）；
    /// 3. 等子进程 /health 就绪才返回。返回新令牌。
    /// 就绪超时抛错：旧令牌已失效、子进程未就绪——托盘小窗报这个错，不静默放行、
    /// 不回滚旧令牌（回滚会把已失效的旧令牌复活，等于两个令牌同时有效）。
    /// 新令牌的二维码不在这里补：rotate_token() 本身不产生完整显示事件
    /// （显示事件只有第 2 步首次复制/扫码与设置页显式重新生成，见 commands::regenerate_token）。
    pub async fn rotate_token(&self, ready_timeout: std::time::Duration) -> Result<String, String> {
        let new_token = self.store.rotate().map_err(|e| e.to_string())?;
        self.display.clear(); // 旧令牌已死，旧二维码当场清掉，不留死码
        // 无桌面子进程（sidecar 未装）时只换令牌，不重启——文件线不受影响。
        let Some((command, _env)) = build_child_command(
            self.child_exe.as_deref(),
            self.child_port,
            &new_token,
            self.store.path(),
            "python3",
            None,
        ) else {
            self.log.record_system("token rotated, no desktop child to restart", 0);
            return Ok(new_token);
        };
        let ready_url = format!("http://127.0.0.1:{}/health", self.child_port);
        let ok = self
            .supervisor
            .restart_with_command(command, Some(&ready_url), ready_timeout)
            .await;
        self.log
            .record_system(&format!("token rotated, child restarted ready={ok}"), 0);
        if !ok {
            return Err("令牌已轮换，但桌面子进程重启后未就绪（/health 未通）".to_string());
        }
        Ok(new_token)
    }

    /// 吊销令牌（托盘 / 设置页点“吊销”时调它，不直接调 TokenStore.revoke()）。
    /// 令牌文件删掉 + 内存清掉，之后 current() 是 None、入口一律 401；屏上已显的旧二维码当场清掉。
    /// 不重启子进程、不回滚。
    pub fn revoke_token(&self) {
        self.store.revoke();
        self.display.clear();
        self.log.record_system("token revoked", 0);
    }

    pub async fn stop(&mut self) {
        self.server.stop().await;
        self.supervisor.stop().await;
        self.log.record_system("entry stopped", 0);
    }
}

/// 按“令牌 → 子进程 → 入口”顺序起服务。
/// 校验失败（令牌形状非法、白名单格式非法、授权目录缺失、子进程起不来）返回 Err，
/// 消息即托盘小窗要报的原因；调用方捕获后走 report_startup_error()。
pub async fn start_service(
    base_dir: &Path,
    cfg: &AgentConfig,
    child_exe: Option<&str>,
    port_override: Option<u16>,
    python_exe: &str,
    python_path: Option<&str>,
) -> Result<ServiceHandle, String> {
    std::fs::create_dir_all(base_dir).map_err(|e| e.to_string())?;

    let port = crate::entry::resolve_port(cfg.port, port_override, &cfg.profile);
    let child_port = cfg.child_port;

    // ① TokenStore 接入：启动时 ensure，无令牌则生成（0600，只存本机）。
    let store = Arc::new(TokenStore::new(&cfg.token_file).map_err(|e| e.to_string())?);
    let token = store.ensure().map_err(|e| e.to_string())?;

    let (log, _rx) = Audit::new(cfg.log_file.clone(), 10 * 1024 * 1024, 5);
    let log = Arc::new(log);
    // 令牌原文绝不进日志：注册为涂黑词（pin service.rs 同款做法）。
    log.protect_secret(&token);

    let log_clone = log.clone();
    let on_child_event: SupervisorEvent = Arc::new(move |kind: &str, text: &str| {
        log_clone.record_system(&format!("supervisor {kind}: {text}"), 0);
    });

    // ③ 启动前建好 base_dir 内的默认根目录（validate_roots 之前）。
    let created = ensure_roots(&cfg.roots, base_dir).map_err(|e| e.to_string())?;
    for path in created {
        log.record_system(&format!("root created: {}", path.display()), 0);
    }

    let child_cmd = build_child_command(
        child_exe,
        child_port,
        &token,
        &cfg.token_file,
        python_exe,
        python_path,
    );
    let supervisor = match child_cmd {
        Some((command, env)) => {
            let supervisor = Arc::new(Supervisor::new(command, env, Some(on_child_event)));
            supervisor.start().await;
            log.record_system(
                &format!("desktop child started pid={:?}", supervisor.status().pid),
                0,
            );
            supervisor
        }
        // 无 sidecar 且 stub 未放行：桌面线不装，只起文件线；监管器是 disabled 的，
        // is_alive() 恒 false，状态条报“未装 sidecar”，不拿 python3 顶出货默认。
        None => {
            log.record_system(
                "desktop child missing (no sidecar, stub not allowed): file line only",
                0,
            );
            Arc::new(Supervisor::new_disabled())
        }
    };

    let entry_state = match EntryState::new(
        Some(token.clone()),
        Some(store.clone()),
        port,
        child_port,
        cfg.roots.clone(),
        cfg.allowlist.clone(),
        log.clone(),
        "muse",
    ) {
        Ok(s) => Arc::new(s),
        Err(e) => {
            // 入口校验失败（白名单/授权目录/令牌）：子进程已起，须先停干净再把错抛给调用方，
            // 否则 stub 子进程泄漏、占住 child_port。
            supervisor.stop().await;
            return Err(e);
        }
    };
    let server = match EntryServer::bind(entry_state.clone()).await {
        Ok(s) => s,
        Err(e) => {
            supervisor.stop().await;
            return Err(e.to_string());
        }
    };
    Ok(ServiceHandle {
        server,
        supervisor,
        store,
        log,
        entry_state,
        child_exe: child_exe.map(str::to_string),
        child_port,
        base_dir: base_dir.to_path_buf(),
        display: TokenDisplay::new(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::supervisor::{SupervisorState, SupervisorStatus};

    // 环境变量是进程全局的：改它的测试串行跑（同一把锁），不与并行测试抢。
    static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn status(
        disabled: bool,
        alive: bool,
        state: SupervisorState,
        spawn_error: Option<&str>,
    ) -> SupervisorStatus {
        SupervisorStatus {
            state,
            restarts: 0,
            pid: None,
            alive,
            return_code: None,
            disabled,
            spawn_error: spawn_error.map(str::to_string),
        }
    }

    #[test]
    fn child_status_distinguishes_missing_failed_crashed() {
        assert_eq!(
            child_status_of(&status(true, false, SupervisorState::Stopped, None)),
            ChildStatus::Missing
        );
        assert_eq!(
            child_status_of(&status(
                false,
                false,
                SupervisorState::Stopped,
                Some("No such file or directory")
            )),
            ChildStatus::StartFailed
        );
        assert_eq!(
            child_status_of(&status(false, false, SupervisorState::CrashLoop, None)),
            ChildStatus::CrashLoop
        );
        assert_eq!(
            child_status_of(&status(false, true, SupervisorState::Running, None)),
            ChildStatus::Running
        );
        assert_eq!(
            child_status_of(&status(false, false, SupervisorState::Restarting, None)),
            ChildStatus::Restarting
        );
        assert_eq!(
            child_status_of(&status(false, false, SupervisorState::Stopped, None)),
            ChildStatus::Stopped
        );
        assert_eq!(ChildStatus::Missing.as_str(), "missing");
        assert!(ChildStatus::Missing.label_zh().contains("未装"));
    }

    #[test]
    fn stub_only_when_allowed_and_sidecar_default() {
        let _guard = ENV_LOCK.lock().unwrap();
        unsafe { std::env::remove_var("NOTEBOOK_AGENT_ALLOW_STUB"); }
        unsafe { std::env::remove_var("NOTEBOOK_AGENT_CHILD_EXE"); }
        let dir = std::env::temp_dir().join(format!("muse-service-{}", crate::token::generate()));
        let token_file = dir.join("token");
        // 出货默认：无 sidecar、无放行 → None（不拿 python3 顶）。
        assert!(build_child_command(None, 18080, "TOKEN", &token_file, "python3", None).is_none());
        assert!(default_sidecar_exe(&dir).is_none());
        // 开发/测试放行 → stub 命令。
        unsafe { std::env::set_var("NOTEBOOK_AGENT_ALLOW_STUB", "1"); }
        let (cmd, _env) =
            build_child_command(None, 18080, "TOKEN", &token_file, "python3", None).unwrap();
        assert_eq!(cmd[0], "python3");
        assert!(cmd.contains(&"notebook_agent.stub_child".to_string()));
        // 有 child_exe 时放行与否都走真实命令。
        unsafe { std::env::remove_var("NOTEBOOK_AGENT_ALLOW_STUB"); }
        let (cmd, _env) = build_child_command(
            Some("C:\\app\\windows-mcp.exe"),
            18080,
            "TOKEN",
            &token_file,
            "python3",
            None,
        )
        .unwrap();
        assert_eq!(cmd[0], "C:\\app\\windows-mcp.exe");
        assert!(cmd.contains(&"serve".to_string()));
        // 环境变量覆盖：指哪就用哪（拼错了由 supervisor 报启动失败，不静默换别的）。
        unsafe { std::env::set_var("NOTEBOOK_AGENT_CHILD_EXE", "D:\\x\\windows-mcp.exe"); }
        assert_eq!(
            default_sidecar_exe(&dir).as_deref(),
            Some("D:\\x\\windows-mcp.exe")
        );
        // 安装目录下的 sidecar 文件被找到（不用环境变量时）。
        unsafe { std::env::remove_var("NOTEBOOK_AGENT_CHILD_EXE"); }
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("windows-mcp.exe"), b"fake").unwrap();
        assert_eq!(
            default_sidecar_exe(&dir).map(|p| p.replace('\\', "/")),
            Some(dir.join("windows-mcp.exe").to_string_lossy().replace('\\', "/"))
        );
        unsafe { std::env::remove_var("NOTEBOOK_AGENT_ALLOW_STUB"); }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn device_name_prefers_computername_then_hostname() {
        let _guard = ENV_LOCK.lock().unwrap();
        unsafe { std::env::set_var("COMPUTERNAME", "MY-PC"); }
        assert_eq!(local_device_name(), "MY-PC");
        unsafe { std::env::remove_var("COMPUTERNAME"); }
        unsafe { std::env::set_var("HOSTNAME", "my-host"); }
        assert_eq!(local_device_name(), "my-host");
        unsafe { std::env::remove_var("HOSTNAME"); }
        assert_eq!(local_device_name(), "本机");
    }
}
