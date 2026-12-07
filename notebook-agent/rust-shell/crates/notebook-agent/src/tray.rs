//! 托盘：按 pin tray.rs 的菜单/左键模式改。
//!
//! 改动（与 pin 的差别，B1 定稿）：
//! - pin 的 `toggle`（暂停连接）不抄——骨架里没有暂停功能，不发明；
//! - 左键不开主窗口，开托盘小窗（360px，状态 + 最近三条 + 令牌前 4 位）；
//! - 菜单只有：状态（只读）、打开工作台、打开设置、退出。

use crate::AppState;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager};

struct TrayItems {
    status: MenuItem<tauri::Wry>,
    show: MenuItem<tauri::Wry>,
    settings: MenuItem<tauri::Wry>,
    quit: MenuItem<tauri::Wry>,
}

pub fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let status = MenuItem::with_id(app, "status", "状态：尚未探测", false, None::<&str>)?;
    let show = MenuItem::with_id(app, "show", "打开工作台", true, None::<&str>)?;
    let settings = MenuItem::with_id(app, "settings", "打开设置", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&status, &show, &settings, &sep, &quit])?;
    app.manage(TrayItems {
        status,
        show,
        settings,
        quit,
    });
    TrayIconBuilder::with_id("main")
        .icon(tauri::include_image!("icons/32x32.png"))
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "show" => {
                show_main(app);
            }
            "settings" => {
                show_main(app);
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.emit("open-settings", "connection");
                }
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_tray_mini(tray.app_handle());
            }
        })
        .build(app)?;
    refresh(app);
    Ok(())
}

/// 托盘菜单里的状态行 + 提示文字（只读，不可点）。
/// 三态区分（与工作台同一口径）：未装 sidecar / 启动失败 / 已崩溃 各说原因，
/// 不笼统写“子进程未启动”。
pub fn refresh(app: &AppHandle) {
    let (health, note) = {
        let state = app.state::<AppState>();
        let svc = state.services.blocking_lock();
        match svc.as_ref() {
            Some(h) => {
                let cs = h.child_status();
                (
                    match cs {
                        notebook_core::service::ChildStatus::Running => "已连接",
                        notebook_core::service::ChildStatus::Restarting => "桌面子进程重启中",
                        notebook_core::service::ChildStatus::Missing => {
                            "未装桌面子进程"
                        }
                        notebook_core::service::ChildStatus::StartFailed => {
                            "桌面子进程启动失败"
                        }
                        notebook_core::service::ChildStatus::CrashLoop => {
                            "桌面子进程已崩溃"
                        }
                        notebook_core::service::ChildStatus::Stopped => "桌面子进程已停",
                    },
                    match cs {
                        notebook_core::service::ChildStatus::Missing => {
                            format!("端口 {} · 文件读写正常，桌面操作暂不可用", h.port())
                        }
                        notebook_core::service::ChildStatus::StartFailed => {
                            format!("端口 {} · 桌面子进程起不来，看日志", h.port())
                        }
                        notebook_core::service::ChildStatus::CrashLoop => {
                            format!("端口 {} · 桌面子进程反复退出，已停住", h.port())
                        }
                        _ => format!("端口 {}", h.port()),
                    },
                )
            }
            None => ("尚未探测", "服务未启动".to_string()),
        }
    };
    if let Some(tray) = app.tray_by_id("main") {
        let _ = tray.set_tooltip(Some(format!("muse-win · {health}\n{note}")));
    }
    let items = app.state::<TrayItems>();
    let _ = items.status.set_text(format!("状态：{health} · {note}"));
    let _ = items.show.set_text("打开工作台");
    let _ = items.settings.set_text("打开设置");
    let _ = items.quit.set_text("退出");
}

/// 打开主窗口（工作台）。pin 同款：已存在则复用，不存在按 tauri.conf.json 重建。
pub fn show_main(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Err(e) = open_main(&handle) {
            eprintln!("无法打开主窗口：{e}");
        }
    });
}

pub(crate) fn open_main(app: &AppHandle) -> tauri::Result<tauri::WebviewWindow> {
    let window = if let Some(window) = app.get_webview_window("main") {
        window
    } else {
        let config = app
            .config()
            .app
            .windows
            .iter()
            .find(|window| window.label == "main")
            .expect("main window is configured");
        tauri::WebviewWindowBuilder::from_config(app, config)?.build()?
    };
    window.unminimize()?;
    window.show()?;
    let _ = window.emit("desktop-visibility", true);
    let _ = window.set_focus();
    Ok(window)
}

/// 托盘小窗（360×560）：状态 + 最近三条 + 令牌前 4 位 + 打开设置/工作台/退出。
/// 左键点托盘图标时开；已存在则复用并聚焦。
pub fn show_tray_mini(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let window = if let Some(w) = handle.get_webview_window("tray-mini") {
            w
        } else {
            let config = handle
                .config()
                .app
                .windows
                .iter()
                .find(|window| window.label == "tray-mini")
                .expect("tray-mini window is configured");
            match tauri::WebviewWindowBuilder::from_config(&handle, config) {
                Ok(w) => match w.build() {
                    Ok(w) => w,
                    Err(e) => {
                        eprintln!("无法打开托盘小窗：{e}");
                        return;
                    }
                },
                Err(e) => {
                    eprintln!("无法打开托盘小窗：{e}");
                    return;
                }
            }
        };
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    });
}
