//! muse-win Tauri 壳：工作台 + 托盘 + 设置页的宿主。
//!
//! 启动流程（B1-12 定稿的“单个 .exe 自安装”）：
//! 1. 首次双击下载来的 exe（installed.json 不存在）→ 跑安装器 7 步
//!    （Tailscale 自检（只提示、不阻塞）→ 自复制到 %LOCALAPPDATA%\muse-win →
//!    拷 sidecar windows-mcp.exe → 写 marker →
//!    注册登录自启计划任务 → 生成令牌（只生成 + 存码，不显示；完整显示一次留给
//!    第 2 步首次点「复制连接码」）→ 起服务等 /api/health，
//!    起服务那一步直接用 --tray --show-workbench 拉起工作台）→ 本进程退出；
//! 2. 已安装的 exe（--tray 或双击）→ 起服务 → 托盘 + 工作台窗口；
//!    --tray 时工作台窗口默认隐藏，点托盘/菜单再开；--show-workbench 时打开。
//! 3. `--uninstall`：跑卸载（删计划任务 + exe/marker/.token-shown；
//!    roots/audit.log/token 保留并报路径），退出。
//!
//! 令牌原文只在首次显示事件里经 show_token_once 完整显示一次（设置页显式点“重新生成”时
//! 再完整显示一次，P1）；其余地方只显前 4 位。
//!
//! 桌面子进程：出货默认是 bundle 里的 sidecar（default_sidecar_exe 按顺序找
//! 安装目录 → 当前 exe 旁边）；找不到就不起子进程（disabled 监管器，文件线照常），
//! 不拿 python3 stub 顶——stub 只在 NOTEBOOK_AGENT_ALLOW_STUB=1 的开发/测试时放行。

use std::path::PathBuf;

use notebook_core::config::AgentConfig;
use notebook_core::entry::resolve_port;
use notebook_core::guide::Guide;
use notebook_core::installer::{Installer, EXE_NAME};
use notebook_core::service::{
    default_config, default_sidecar_exe, load_config, report_startup_error, show_error_dialog,
    start_service, ServiceHandle,
};
use notebook_core::update::{UpdateConfig, UpdateFlow, LATEST_JSON_URL, PUBKEY_PLACEHOLDER};
use tauri::{Emitter, Manager};

pub mod commands;
pub mod tray;
pub mod updater;

/// 全部共享态。services 是 Option：更新安装前会先停掉（pin AGENTS.md：suspend_for_update）。
pub struct AppState {
    pub services: tokio::sync::Mutex<Option<ServiceHandle>>,
    pub config: tokio::sync::Mutex<AgentConfig>,
    pub config_path: PathBuf,
    pub guide: tokio::sync::Mutex<Guide>,
    pub update_flow: tokio::sync::Mutex<UpdateFlow>,
    pub pending_update: tokio::sync::Mutex<Option<tauri_plugin_updater::Update>>,
    pub install_dir: PathBuf,
    pub base_dir: PathBuf,
    pub child_exe: Option<String>,
}

fn install_dir() -> PathBuf {
    #[cfg(windows)]
    {
        dirs::data_local_dir()
            .unwrap_or_else(|| PathBuf::from("C:\\Users\\Public\\muse-win"))
            .join("muse-win")
    }
    #[cfg(not(windows))]
    {
        // 沙箱/Linux 开发用：与 Windows 的 %LOCALAPPDATA%\muse-win 对应。
        dirs::data_local_dir()
            .unwrap_or_else(|| PathBuf::from("/tmp"))
            .join("muse-win")
    }
}

fn marker_exists(dir: &PathBuf) -> bool {
    dir.join("installed.json").exists()
}

fn run_installer_first_run(install_dir: &PathBuf, args: &[String]) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    // --skip-tailscale-check 只供 CI；安装器端口取默认配置的 profile 默认（生产 18790）。
    let skip = args.iter().any(|a| a == "--skip-tailscale-check");
    let base_dir = install_dir.join("run");
    let port = resolve_port(None, None, &default_config(&base_dir).profile);
    let mut installer = Installer::new(install_dir, Some(exe), port, false, skip);
    let steps = installer.install().map_err(|e| e.to_string())?;
    for s in &steps {
        println!("install: {} — {}", s.name, s.detail);
    }
    // 不再另拉一次：安装器第 7 步（start-service）已用 --tray --show-workbench
    // 起了已装的 exe 并打开工作台；本进程直接退出。
    Ok(())
}

fn run_uninstaller(install_dir: &PathBuf) -> Result<(), String> {
    let mut installer = Installer::new(install_dir, None, 0, false, false);
    let steps = installer.uninstall();
    for s in &steps {
        println!("uninstall: {} — {}", s.name, s.detail);
    }
    Ok(())
}

pub fn run() {
    // pin 同款：进程启动即装 ring provider（reqwest 只开 rustls-no-provider）。
    notebook_core::ensure_tls_provider();
    let args: Vec<String> = std::env::args().collect();
    let dir = install_dir();

    if args.iter().any(|a| a == "--uninstall") {
        if let Err(e) = run_uninstaller(&dir) {
            report_startup_error(&e);
            show_error_dialog("muse-win 卸载失败", &e);
            std::process::exit(2);
        }
        std::process::exit(0);
    }

    // 首次运行：先自安装，再拉起已安装的 exe，本进程退出。
    let current_exe = std::env::current_exe().unwrap_or_default();
    let installed_exe = dir.join(EXE_NAME);
    let is_installed_exe = current_exe == installed_exe;
    if args.iter().any(|a| a == "--install") || (!marker_exists(&dir) && !is_installed_exe) {
        if let Err(e) = run_installer_first_run(&dir, &args) {
            // release 下没有控制台：stderr 之外再弹原生窗口，用户才看得见失败原因。
            report_startup_error(&e);
            show_error_dialog("muse-win 安装失败", &e);
            std::process::exit(2);
        }
        std::process::exit(0);
    }

    let base_dir = dir.join("run");
    let config_path = base_dir.join("config.json");
    let show_workbench = args.iter().any(|a| a == "--show-workbench")
        || !args.iter().any(|a| a == "--tray");
    // 出货默认：bundle 里的 sidecar（安装目录 → 当前 exe 旁边）；找不到就不起子进程，
    // 文件线照常，不拿 python3 stub 顶。
    let child_exe = default_sidecar_exe(&dir);
    let install_dir = dir;

    let result = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // 第二个实例启动时：把已在跑的实例的工作台窗口拉到前面。
            if let Some(w) = app.get_webview_window("main") {
                let _ = w.show();
                let _ = w.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            commands::get_status,
            commands::get_guide_status,
            commands::run_guide_step,
            commands::reopen_guide,
            commands::get_logs_tail,
            commands::mark_log_viewed,
            commands::get_roots,
            commands::set_roots,
            commands::get_token_display,
            commands::show_token_once,
            commands::rotate_token,
            commands::regenerate_token,
            commands::revoke_token,
            commands::get_pending_approvals,
            commands::approve,
            commands::deny,
            commands::diagnose,
            commands::reconnect,
            commands::take_screenshot,
            commands::check_for_updates,
            commands::confirm_update_download,
            commands::dismiss_update,
            commands::restart_to_install,
            commands::show_workbench,
            commands::open_settings,
            commands::quit_app,
        ])
        .setup(move |app| {
            // 起服务（在 Tauri runtime 上起，server 的后台任务随 runtime 活；
            // 起不来直接报 setup 错，run() 返回 Err 后 exit(2)，不进 UI 假装）。
            let cfg = match load_config(&config_path, &base_dir) {
                Ok(c) => c,
                Err(_) => default_config(&base_dir),
            };
            let service = tauri::async_runtime::block_on(start_service(
                &base_dir,
                &cfg,
                child_exe.as_deref(),
                None,
                "python3",
                None,
            ))
            // setup 闭包返回 Box<dyn Error>；String → Box<dyn Error> 有 From，直接 ?。
            ?;

            // 引导：第 2 步（安装）在已安装的应用里直接记 done。
            let mut guide =
                Guide::new(&install_dir, Some(base_dir.clone()), Some(config_path.clone()));
            let _ = guide.mark_step_done("install", "已安装");

            // 更新提示门：公钥占位 → NotConfigured（B2-5 填公钥后才变 Idle）。
            let update_cfg = UpdateConfig::new(
                LATEST_JSON_URL,
                Some(PUBKEY_PLACEHOLDER.to_string()),
                env!("CARGO_PKG_VERSION"),
            );
            let update_flow = UpdateFlow::new(update_cfg.pubkey_configured());

            app.manage(AppState {
                services: tokio::sync::Mutex::new(Some(service)),
                config: tokio::sync::Mutex::new(cfg),
                config_path,
                guide: tokio::sync::Mutex::new(guide),
                update_flow: tokio::sync::Mutex::new(update_flow),
                pending_update: tokio::sync::Mutex::new(None),
                install_dir,
                base_dir,
                child_exe,
            });

            tray::build_tray(app.handle())?;
            if show_workbench {
                tray::show_main(app.handle());
            }
            // B2-18 启动时检查一次（后台跑 5 秒后查，不堵启动；未配置时直接报，不提示）。
            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep(std::time::Duration::from_secs(5)).await;
                let state = handle.state::<AppState>();
                let check = {
                    let mut flow = state.update_flow.lock().await;
                    updater::core_check(&mut flow)
                };
                if let Ok(notebook_core::update::UpdateCheck::Available {
                    version, notes, ..
                }) = check
                {
                    let _ = handle.emit(
                        "update-available",
                        serde_json::json!({ "version": version, "notes": notes }),
                    );
                }
            });
            Ok(())
        })
        .run(tauri::generate_context!());
    if let Err(e) = result {
        report_startup_error(&e.to_string());
        show_error_dialog("muse-win 启动失败", &e.to_string());
        std::process::exit(2);
    }
}
