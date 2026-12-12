//! Tauri 命令：前端（工作台 / 托盘小窗 / 设置页）调 core 的唯一入口。
//!
//! 约束：
//! - 令牌原文绝不经命令回前端（show_token_once 的首次显示事件除外，且只返回一次）；
//! - 审批接口只在进程内（approve/deny 是 Tauri 命令，不是 HTTP 端点）；
//! - 日志轮询不记 view 条目（否则每 2 秒刷一条）；打开设置页日志 tab 时才记一次。

use std::collections::BTreeMap;
use std::sync::Arc;

use notebook_core::config::RootEntry;
use notebook_core::guide::{diagnose as guide_diagnose, DiagnoseHandle, DEMO_FILENAME, STEP_DEFS};
use notebook_core::installer::{default_tailscale_probe, Installer};
use notebook_core::service::{load_config, start_service};
use notebook_core::token::display_token;
use tauri::{AppHandle, Emitter, Manager, State};

use crate::updater;
use crate::AppState;

fn outcome_json(o: &notebook_core::guide::StepOutcome) -> serde_json::Value {
    serde_json::json!({
        "ok": o.ok,
        "outcome": o.outcome,
        "guidance": o.guidance,
        "error": o.error,
    })
}

fn service_snapshot(
    state: &State<'_, AppState>,
) -> Result<(u16, Option<String>, bool, Arc<notebook_core::entry::EntryState>, Arc<notebook_core::audit::Audit>), String> {
    let svc = state.services.blocking_lock();
    let h = svc.as_ref().ok_or("服务未启动")?;
    Ok((
        h.port(),
        h.store.current(),
        h.supervisor.is_alive(),
        Arc::clone(&h.entry_state),
        Arc::clone(&h.log),
    ))
}

/// 状态条：连接、子进程、端口、设备名、连接、引导当前步、连接码前 4 位、待审批数。
/// connected = 文件线（统一入口）在——服务句柄在即 true；桌面子进程另看 child_alive /
/// child_status。旧口径 connected == child_alive 是误导：文件线通、子进程挂时
/// 状态条会报“未连接”，其实文件读写还通。
#[tauri::command]
pub async fn get_status(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let (port, token, child_alive, entry_state, _log) = service_snapshot(&state)?;
    let guide = state.guide.lock().await;
    let summary = guide.status_summary();
    let ts = default_tailscale_probe();
    let pending = entry_state.approvals.pending_list().len();
    let child_status = {
        let svc = state.services.blocking_lock();
        match svc.as_ref() {
            Some(h) => h.child_status(),
            None => notebook_core::service::ChildStatus::Stopped,
        }
    };
    Ok(serde_json::json!({
        "connected": true,
        "child_alive": child_alive,
        "child_status": child_status.as_str(),
        "child_status_label": child_status.label_zh(),
        "port": port,
        "device": notebook_core::service::local_device_name(),
        "tailscale": {"checked": ts.checked, "installed": ts.installed, "logged_in": ts.logged_in},
        "guide": summary,
        "token_display": token.as_deref().map(display_token),
        "pending_approvals": pending,
    }))
}

/// 引导条：6 步定义 + 当前状态（走完不再弹，设置页可重开）。
#[tauri::command]
pub async fn get_guide_status(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let guide = state.guide.lock().await;
    Ok(serde_json::json!({
        "steps": STEP_DEFS,
        "state": guide.status_summary(),
    }))
}

/// 跑引导某一步。step_id：tailscale / install / roots / first-task / recovery / done。
/// “先用文件线”分支已删（老大 2026-12-07 新令：第 1 步直接装好登上，不留跳过按钮）。
/// install 步在已安装的应用里直接记 done（不重跑安装器）；first-task / recovery
/// 走真实入口 + 真实子进程。
#[tauri::command]
pub async fn run_guide_step(
    state: State<'_, AppState>,
    step_id: String,
    args: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let (port, token, child_alive, _entry, _log) = service_snapshot(&state)?;
    let base_url = format!("http://127.0.0.1:{port}");
    let handle = DiagnoseHandle::new(token.clone(), child_alive);
    let mut guide = state.guide.lock().await;
    match step_id.as_str() {
        "tailscale" => guide.run_step1().map(|o| outcome_json(&o)),
        "install" => {
            guide.mark_step_done("install", "已安装")?;
            Ok(serde_json::json!({"ok": true, "outcome": "installed"}))
        }
        "roots" => {
            let roots = args
                .as_ref()
                .and_then(|a| a.get("roots"))
                .and_then(|r| serde_json::from_value::<BTreeMap<String, RootEntry>>(r.clone()).ok());
            guide.run_step3(roots).map(|o| outcome_json(&o))
        }
        "first-task" => guide
            .run_step4(&base_url, token.as_deref(), None, DEMO_FILENAME)
            .map(|o| outcome_json(&o)),
        "recovery" => guide
            .run_step5(&base_url, token.as_deref(), Some(&handle), None)
            .map_err(|e| e),
        "done" => guide
            .complete()
            .map(|s| serde_json::json!({"ok": true, "state": s})),
        other => Err(format!("未知的引导步骤：{other}")),
    }
}

/// 设置页“重新打开引导”：完成态清掉，从第一个没走完的步重走。
#[tauri::command]
pub async fn reopen_guide(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let mut guide = state.guide.lock().await;
    guide
        .reopen()
        .map(|s| serde_json::json!({"ok": true, "state": s}))
}

/// 日志尾部（轮询用，不记 view 条目）。
#[tauri::command]
pub async fn get_logs_tail(
    state: State<'_, AppState>,
    limit: Option<usize>,
) -> Result<Vec<serde_json::Value>, String> {
    let (_port, _token, _alive, _entry, log) = service_snapshot(&state)?;
    Ok(log.tail(limit.unwrap_or(200)))
}

/// 打开设置页日志 tab 时记一条 view（不是每次轮询都记）。
#[tauri::command]
pub async fn mark_log_viewed(
    state: State<'_, AppState>,
    scope: String,
    count: Option<usize>,
) -> Result<(), String> {
    let (_port, _token, _alive, _entry, log) = service_snapshot(&state)?;
    log.record_view("settings", &scope, count);
    Ok(())
}

/// 设置页“授权文件夹”：读当前 roots（read/write/search 三列）。
#[tauri::command]
pub async fn get_roots(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let cfg = state.config.lock().await;
    Ok(serde_json::to_value(&cfg.roots).map_err(|e| e.to_string())?)
}

/// 改授权文件夹：写 config + 重启服务（B1-14：设置页改授权后负责重起服务）。
/// 根不存在或不在 base_dir 内 → 拒绝，不重启。
#[tauri::command]
pub async fn set_roots(
    state: State<'_, AppState>,
    roots: serde_json::Value,
) -> Result<serde_json::Value, String> {
    let new_roots: BTreeMap<String, RootEntry> =
        serde_json::from_value(roots).map_err(|e| format!("roots 格式不对：{e}"))?;
    let base_dir = state.base_dir.clone();
    let config_path = state.config_path.clone();
    let child_exe = state.child_exe.clone();
    // 先校验 + 写盘，再重启；写盘失败不重启。
    {
        let mut cfg = state.config.lock().await;
        cfg.roots = new_roots.clone();
        cfg.ensure_roots().map_err(|e| e.to_string())?;
        cfg.save_to(&config_path).map_err(|e| e.to_string())?;
    }
    // 停旧服务 → 用新配置起新服务。
    let mut old = {
        let mut svc = state.services.lock().await;
        svc.take()
    };
    if let Some(h) = old.as_mut() {
        h.stop().await;
    }
    let cfg = load_config(&config_path, &base_dir).map_err(|e| e.to_string())?;
    let handle = start_service(
        &base_dir,
        &cfg,
        child_exe.as_deref(),
        None,
        "python3",
        None,
    )
    .await?;
    {
        let mut svc = state.services.lock().await;
        *svc = Some(handle);
        let mut cfg_guard = state.config.lock().await;
        *cfg_guard = cfg;
    }
    Ok(serde_json::to_value(&new_roots).map_err(|e| e.to_string())?)
}

/// 令牌只显前 4 位 + "…"；已显二维码只在安装事件的内存里有（轮换/吊销后清掉）。
#[tauri::command]
pub async fn get_token_display(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let svc = state.services.blocking_lock();
    let h = svc.as_ref().ok_or("服务未启动")?;
    Ok(serde_json::json!({
        "display": h.store.current().as_deref().map(display_token),
        "shown_qr_svg": h.display.qr_svg(),
    }))
}

/// 首次完整显示一次（明文 + 二维码同一事件、同一 .token-shown 旗标）。
/// 第一次返回 (token, qr_svg)，之后返回 (null, null)。SVG 只进内存。
/// 注意：明文与二维码必须一次调用里一对取走——分开调两次，第二次调时旗标已立，
/// 二维码永远是 null（旧 bug：show_token_once 调完再调 show_token_qr_once）。
#[tauri::command]
pub async fn show_token_once(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let mut installer = Installer::new(&state.install_dir, None, 0, false, false);
    let (token, qr) = installer
        .show_token_pair_once()
        .map_err(|e| e.to_string())?;
    Ok(serde_json::json!({"token": token, "qr_svg": qr}))
}

/// 设置页“重新生成”（显式动作，P1）：轮换 → 清 .token-shown 旗标 → 新码完整显示一次
/// （明文 + 二维码同一事件，与首次显示同一套 show_token_once 旗标）。
/// 自动轮换（rotate_token）仍不重复显示、不清旗标（原口径不动）。
/// 子进程重启未就绪也不拦着显示新码：旧码已死，用户总要拿到新码才能重连；
/// 未就绪的原因放 child_warning 里，前端照实报，不假装一切正常。
#[tauri::command]
pub async fn regenerate_token(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    // ① 轮换（新码写盘 + 子进程重启带新 key；rotate_token 内部已清掉屏上旧二维码）。
    // ② 拿服务正在用的 live 码：轮换成功即返回值；轮换失败时读 store.current()——
    //    写盘失败旧码仍有效、子进程未就绪新码已生效，两种情况 current() 都是 live 码。
    let (live_token, child_warning) = {
        let svc = state.services.lock().await;
        let h = svc.as_ref().ok_or("服务未启动")?;
        match h.rotate_token(std::time::Duration::from_secs(30)).await {
            Ok(t) => (t, None),
            Err(e) => {
                let warning = Some(e);
                let live = h.store.current().ok_or("无连接码：重新生成失败")?;
                (live, warning)
            }
        }
    };
    // ③ 清旗标 → 新码完整显示一次（与首次显示同一旗标、同一对 token+二维码）。
    let mut installer = Installer::new(&state.install_dir, None, 0, false, false);
    installer
        .clear_token_shown_flag()
        .map_err(|e| e.to_string())?;
    let (token, qr) = installer
        .show_given_token_once(&live_token)
        .map_err(|e| e.to_string())?;
    Ok(serde_json::json!({"token": token, "qr_svg": qr, "child_warning": child_warning}))
}

/// 轮换令牌（顺序写死：换文件 → 清已显二维码 → 重启子进程带新 --auth-key → 等就绪）。
/// 返回的只有新令牌前 4 位——轮换后不单独开展示（组长已裁定）。
/// 设置页显式重新生成走 regenerate_token（轮换 + 清旗标 + 完整显示一次），不是这条。
#[tauri::command]
pub async fn rotate_token(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let new_token = {
        let svc = state.services.lock().await;
        let h = svc.as_ref().ok_or("服务未启动")?;
        h.rotate_token(std::time::Duration::from_secs(30)).await?
    };
    Ok(serde_json::json!({"ok": true, "display": display_token(&new_token)}))
}

/// 吊销令牌：删文件 + 清内存 + 清已显二维码，不重启子进程。
#[tauri::command]
pub async fn revoke_token(state: State<'_, AppState>) -> Result<(), String> {
    let svc = state.services.lock().await;
    let h = svc.as_ref().ok_or("服务未启动")?;
    h.revoke_token();
    Ok(())
}

/// 待审批列表（工作台审批队列 / 托盘弹窗用）。
#[tauri::command]
pub async fn get_pending_approvals(
    state: State<'_, AppState>,
) -> Result<Vec<serde_json::Value>, String> {
    let (_port, _token, _alive, entry, _log) = service_snapshot(&state)?;
    Ok(entry.approvals.pending_list())
}

#[tauri::command]
pub async fn approve(state: State<'_, AppState>, approval_id: String) -> Result<bool, String> {
    let (_port, _token, _alive, entry, _log) = service_snapshot(&state)?;
    Ok(entry.approvals.approve(&approval_id, "local-user"))
}

#[tauri::command]
pub async fn deny(state: State<'_, AppState>, approval_id: String) -> Result<bool, String> {
    let (_port, _token, _alive, entry, _log) = service_snapshot(&state)?;
    Ok(entry.approvals.deny(&approval_id, "local-user"))
}

/// 断线诊断：按根因顺序查，返回 recovery_guidance(kind) + detail。
#[tauri::command]
pub async fn diagnose(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let (port, token, child_alive, _entry, _log) = service_snapshot(&state)?;
    let base_url = format!("http://127.0.0.1:{port}");
    let handle = DiagnoseHandle::new(token.clone(), child_alive);
    let probe = default_tailscale_probe();
    let probe_fn = move || probe.clone();
    Ok(guide_diagnose(
        &base_url,
        token.as_deref(),
        Some(&handle),
        Some(&probe_fn),
        None,
    ))
}

/// 一键重连：第 5 步自检再跑一次。
#[tauri::command]
pub async fn reconnect(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let (port, token, child_alive, _entry, _log) = service_snapshot(&state)?;
    let base_url = format!("http://127.0.0.1:{port}");
    let handle = DiagnoseHandle::new(token.clone(), child_alive);
    let mut guide = state.guide.lock().await;
    guide.run_step5(&base_url, token.as_deref(), Some(&handle), None)
}

/// 工作台“截一张图”：走真实入口 /desktop/mcp 调 Screenshot（tier1 只读），
//  把结果里的图片（若有）原样回给前端显示。stub（沙箱）无真实截图 →
//  返回 ok:false + 原因；真机上 windows-mcp 的 Screenshot 返回形状在 B2 复核。
#[tauri::command]
pub async fn take_screenshot(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let (port, token, _alive, _entry, _log) = service_snapshot(&state)?;
    let token = token.ok_or("无连接码")?;
    let client = reqwest::Client::new();
    let resp = client
        .post(format!("http://127.0.0.1:{port}/desktop/mcp"))
        .header("Authorization", format!("Bearer {token}"))
        .json(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "Screenshot", "arguments": {}}}))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    let v: serde_json::Value = resp.json().await.map_err(|e| e.to_string())?;
    // windows-mcp 的 Screenshot 在 result.content 里带 image 项（data 为 base64 PNG）。
    if let Some(content) = v
        .get("result")
        .and_then(|r| r.get("content"))
        .and_then(|c| c.as_array())
    {
        for item in content {
            if item.get("type").and_then(|t| t.as_str()) == Some("image") {
                if let Some(data) = item.get("data").and_then(|d| d.as_str()) {
                    let mime = item
                        .get("mimeType")
                        .and_then(|m| m.as_str())
                        .unwrap_or("image/png");
                    return Ok(serde_json::json!({
                        "ok": true,
                        "image": format!("data:{mime};base64,{data}"),
                    }));
                }
            }
        }
    }
    Ok(serde_json::json!({"ok": false, "reason": "子进程未返回图片（沙箱 stub 无真实截图；真机复核）"}))
}

/// B2-18 更新：启动时检查 + 设置页手动检查（纯检查，不下载、不安装、不重启）。
/// core 检查作门（公钥占位 → NotConfigured，不静默跳过）；core 查到有新版时，
/// 再走插件侧检查拿真正可下载的 Update 对象。两边结果不一致时如实报，不假装。
#[tauri::command]
pub async fn check_for_updates(
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<serde_json::Value, String> {
    let check = {
        let mut flow = state.update_flow.lock().await;
        updater::core_check(&mut flow)?
    };
    match check {
        notebook_core::update::UpdateCheck::NotConfigured { reason } => Ok(serde_json::json!({
            "configured": false,
            "available": false,
            "reason": reason,
        })),
        notebook_core::update::UpdateCheck::UpToDate => Ok(serde_json::json!({
            "configured": true,
            "available": false,
        })),
        notebook_core::update::UpdateCheck::Available {
            version,
            notes,
            pub_date,
        } => {
            let plugin = updater::plugin_check(&app).await?;
            match plugin {
                Some(u) => {
                    let mut pending = state.pending_update.lock().await;
                    *pending = Some(u);
                    Ok(serde_json::json!({
                        "configured": true,
                        "available": true,
                        "version": version,
                        "notes": notes,
                        "pub_date": pub_date,
                    }))
                }
                None => Ok(serde_json::json!({
                    "configured": true,
                    "available": false,
                    "note": "core 检查到新版，但插件侧查到无新版（两边不一致，以插件侧为准，未下载）",
                })),
            }
        }
    }
}

/// 用户点了“下载并安装”才跑：先停服务（pin AGENTS.md：更新安装前须 suspend），
/// 再下载 + 安装。Windows 上装完退出并由安装器重启应用。
#[tauri::command]
pub async fn confirm_update_download(
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<serde_json::Value, String> {
    // ① 先停服务：入口 + 子进程都停干净，不让更新中途还有调用进来。
    {
        let mut svc = state.services.lock().await;
        if let Some(h) = svc.as_mut() {
            h.stop().await;
        }
        *svc = None;
    }
    // ② 取出插件侧查到的 Update，下载 + 安装。
    let update = {
        let mut pending = state.pending_update.lock().await;
        pending.take().ok_or("没有待安装的更新：请先点“检查更新”")?
    };
    updater::plugin_download_and_install(&app, &state.update_flow, update).await?;
    Ok(serde_json::json!({"ok": true, "flow": "ReadyToRestart"}))
}

/// “以后再说”：提示门回 Idle，不下载、不安装。只许从 Available 出发。
#[tauri::command]
pub async fn dismiss_update(state: State<'_, AppState>) -> Result<(), String> {
    let mut flow = state.update_flow.lock().await;
    flow.dismiss()
}

/// 装完提示重启时点“重启”：只许从 ReadyToRestart 出发（状态机卡死）。
/// Windows 上 download_and_install 已退出并由安装器重启，这条只供
/// macOS/Linux（或安装器未重启时）手动重启。
#[tauri::command]
pub async fn restart_to_install(
    app: AppHandle,
    state: State<'_, AppState>,
) -> Result<(), String> {
    {
        let mut flow = state.update_flow.lock().await;
        flow.confirm_restart()?;
    }
    tauri::process::restart(&app.env());
}

/// 托盘小窗“打开工作台”：把主窗口拉到前面（复用 tray::open_main）。
#[tauri::command]
pub async fn show_workbench(app: AppHandle) -> Result<(), String> {
    crate::tray::open_main(&app).map_err(|e| e.to_string())?;
    Ok(())
}

/// 托盘菜单“打开设置”：主窗口切到指定 tab。
#[tauri::command]
pub async fn open_settings(app: AppHandle, tab: String) -> Result<(), String> {
    if let Some(w) = app.get_webview_window("main") {
        w.emit("open-settings", tab).map_err(|e| e.to_string())?;
        let _ = w.show();
        let _ = w.set_focus();
    }
    Ok(())
}

#[tauri::command]
pub async fn quit_app(app: AppHandle) -> Result<(), String> {
    app.exit(0);
    Ok(())
}
