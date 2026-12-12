//! Tauri 壳的薄适配层（B2-18）：驱动 core 的 UpdateFlow，实际检查/下载/安装
//! 交给 tauri-plugin-updater 2.14.1；状态机只在 core 里，绝不另起一套。
//!
//! 行为（B2-18 定稿）：启动时检查一次 + 设置页可手动检查；有新版先提示，
//! 用户点了再下、装完提示重启，不静默强更。只连 GitHub Releases，不连别处。
//!
//! 端点与公钥的唯一来源是 core 的常量（LATEST_JSON_URL / PUBKEY_PLACEHOLDER）
//! 与 tauri.conf.json（plugins.updater）；改仓库名时两处一起改
//!（仓库名 muse-win）。

use notebook_core::update::{
    check_update, UpdateCheck, UpdateConfig, UpdateFlow, LATEST_JSON_URL, PUBKEY_PLACEHOLDER,
};
use tauri::Emitter;
use tauri_plugin_updater::{Update, UpdaterExt};

/// core 侧检查（只读，不下载、不安装、不重启）：走 check_update + 状态机。
/// 公钥未配（占位）时直接回 NotConfigured，不碰状态机、不静默跳过。
pub fn core_check(flow: &mut UpdateFlow) -> Result<UpdateCheck, String> {
    let cfg = UpdateConfig::new(
        LATEST_JSON_URL,
        Some(PUBKEY_PLACEHOLDER.to_string()),
        env!("CARGO_PKG_VERSION"),
    );
    if !cfg.pubkey_configured() {
        // 未配置：check_update 本身就回 NotConfigured，不进 begin_check。
        return check_update(&cfg, None);
    }
    flow.begin_check()?;
    let check = check_update(&cfg, None)?;
    flow.on_checked(check.clone())?;
    Ok(check)
}

/// Tauri 插件侧的真实检查：走 tauri.conf.json 的 endpoints + pubkey。
pub async fn plugin_check(app: &tauri::AppHandle) -> Result<Option<Update>, String> {
    let updater = app.updater().map_err(|e| format!("updater 初始化失败：{e}"))?;
    updater
        .check()
        .await
        .map_err(|e| format!("检查更新失败：{e}"))
}

/// 用户点了“下载并安装”后才跑：下载 + 安装（Windows 上装完退出并由安装器重启应用）。
/// 进度事件经 `update-progress` 发给前端；下载前 UpdateFlow 必须在 Available。
pub async fn plugin_download_and_install(
    app: &tauri::AppHandle,
    flow: &tokio::sync::Mutex<UpdateFlow>,
    update: Update,
) -> Result<(), String> {
    {
        let mut f = flow.lock().await;
        f.confirm_download()?;
    }
    let handle = app.clone();
    // tauri-plugin-updater 2.x：download_and_install(on_chunk, on_finish)，
    // on_chunk(downloaded, total)，on_finish() 无参。
    let result = update
        .download_and_install(
            |_downloaded, _total| {},
            move || {
                let _ = handle.emit(
                    "update-progress",
                    serde_json::json!({ "event": "downloaded" }),
                );
            },
        )
        .await;
    match result {
        Ok(()) => {
            let mut f = flow.lock().await;
            let _ = f.on_downloaded();
            Ok(())
        }
        Err(e) => Err(format!("下载/安装失败：{e}")),
    }
}
