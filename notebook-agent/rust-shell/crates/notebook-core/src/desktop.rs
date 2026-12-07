//! 桌面线 21 处插桩的目标归一化（B1-11 §二/§三；stub_child.py `_target_for` /
//! `_detail_for` 的 Rust 移植，格式字符串逐字对过）。
//!
//! 归属：本模块是**真实 windows-mcp.exe 侧 21 处 @mcp.tool 插桩的规范**（B2-13 落点）。
//! 出货形态下，21 处插桩由 windows-mcp.exe 内的对应包装执行（按本模块的规则逐项落，
//! B2 真机复核时逐项对照）；本壳的入口代理层只用本模块算 approval-blocked / denied /
//! 502 三类条目的 target（子进程没见到的调用），不替子进程记执行条目（B1-12：
//! 入口不再记桌面线占位条目）。
//!
//! 永不记（B1-11 §三）：Type / MultiEdit 的 text 只记字符数；Clipboard 内容永不记；
//! 文件内容永不记，只记路径 + 字节数；Registry value 永不记；Notification 正文只记长度，
//! 标题截断 100 字符；UIA 元素名永不记，只记 label id + 坐标；密码框 value 永不记；
//! PowerShell 命令全文记，上限 2000 字符，过 redact；Scrape 的 URL 记；
//! Snapshot / Screenshot 只记 region + 元素计数。

/// PowerShell 命令全文上限（B1-11 §二；stub_child.py `_PS_MAX_CHARS`）。
pub const PS_MAX_CHARS: usize = 2000;

fn short(value: Option<&serde_json::Value>, limit: usize) -> String {
    let text = match value {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
        None => String::new(),
    };
    if text.chars().count() <= limit {
        text
    } else {
        let mut s: String = text.chars().take(limit).collect();
        s.push('…');
        s
    }
}

/// JSON 值转目标串（不截断）：字符串取原文（不带引号），其余照 serde_json 的
/// Display（数字/布尔照原样，对象/数组照 JSON）。与 Python stub 的 f-string
/// 插值一致——`Value::to_string()` 会给字符串加引号，不能直接用。
fn bare(value: Option<&serde_json::Value>) -> String {
    match value {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
        None => String::new(),
    }
}

fn loc(arguments: &serde_json::Value) -> String {
    let mut parts: Vec<String> = Vec::new();
    for key in ["loc", "label", "from_loc"] {
        if let Some(v) = arguments.get(key) {
            if !v.is_null() {
                parts.push(format!("{key}={}", bare(Some(v))));
            }
        }
    }
    parts.join(" ")
}

fn count_of(arguments: &serde_json::Value) -> usize {
    let locs = arguments
        .get("locs")
        .or_else(|| arguments.get("labels"));
    match locs {
        Some(serde_json::Value::Array(a)) => a.len(),
        _ => 0,
    }
}

/// 目标归一化：只记识别目标所需参数，永不记载荷内容。
/// 任何参数缺失 / 类型不对都不抛错，退化为只记工具名（stub_child.py 同款）。
pub fn normalize_target(name: &str, arguments: Option<&serde_json::Value>) -> String {
    let Some(args) = arguments else {
        return name.to_string();
    };
    let Some(obj) = args.as_object() else {
        return name.to_string();
    };
    let _ = obj;
    match name {
        "App" => format!(
            "App mode={} name={} executable={}",
            bare(args.get("mode")),
            short(args.get("name"), 100),
            short(args.get("executable"), 100)
        )
        .trim()
        .to_string(),
        "Click" => format!(
            "Click {} button={} clicks={}",
            loc(args),
            bare(args.get("button")),
            args.get("clicks").map(|v| v.to_string()).unwrap_or_default()
        )
        .trim()
        .to_string(),
        "Clipboard" => {
            if args.get("mode").and_then(|v| v.as_str()) == Some("set") {
                let n = args
                    .get("text")
                    .and_then(|v| v.as_str())
                    .map(|s| s.chars().count())
                    .unwrap_or(0);
                format!("Clipboard mode=set chars={n}")
            } else {
                "Clipboard mode=get".to_string()
            }
        }
        "ControlStatus" => "ControlStatus release".to_string(),
        "DisplayInventory" => "DisplayInventory".to_string(),
        "FileSystem" => {
            let mode = args.get("mode").and_then(|v| v.as_str()).unwrap_or("");
            let path = short(args.get("path"), 100);
            match mode {
                "write" => {
                    let n = args
                        .get("content")
                        .and_then(|v| v.as_str())
                        .map(|s| s.len())
                        .unwrap_or(0);
                    format!("FileSystem mode=write path={path} bytes={n}")
                }
                "copy" | "move" => format!(
                    "FileSystem mode={mode} path={path} destination={}",
                    short(args.get("destination"), 100)
                ),
                _ => format!("FileSystem mode={mode} path={path}").trim().to_string(),
            }
        }
        "Move" => format!("Move {}", loc(args)).trim().to_string(),
        "MultiEdit" => format!("MultiEdit targets={}", count_of(args)),
        "MultiSelect" => format!(
            "MultiSelect targets={} press_ctrl={}",
            count_of(args),
            args.get("press_ctrl").map(|v| v.to_string()).unwrap_or_default()
        ),
        "Notification" => {
            let n = args
                .get("message")
                .and_then(|v| v.as_str())
                .map(|s| s.chars().count())
                .unwrap_or(0);
            format!(
                "Notification title={} message_chars={n} app_id={}",
                short(args.get("title"), 100),
                short(args.get("app_id"), 100)
            )
            .trim()
            .to_string()
        }
        "PowerShell" => {
            let text = args
                .get("command")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            format!("PowerShell command={}", short(Some(&serde_json::Value::String(text.to_string())), PS_MAX_CHARS))
        }
        "Process" => format!(
            "Process mode={} name={} pid={} force={}",
            bare(args.get("mode")),
            short(args.get("name"), 100),
            args.get("pid").map(|v| v.to_string()).unwrap_or_default(),
            args.get("force").map(|v| v.to_string()).unwrap_or_default()
        )
        .trim()
        .to_string(),
        "Registry" => format!(
            "Registry mode={} path={} name={} type={}",
            bare(args.get("mode")),
            short(args.get("path"), 100),
            short(args.get("name"), 100),
            bare(args.get("type"))
        )
        .trim()
        .to_string(),
        "Scrape" => format!("Scrape url={}", short(args.get("url"), 100)),
        "Screenshot" => format!(
            "Screenshot display={} region={} save_path={}",
            args.get("display").map(|v| v.to_string()).unwrap_or_default(),
            args.get("region").map(|v| v.to_string()).unwrap_or_default(),
            short(args.get("save_path"), 100)
        )
        .trim()
        .to_string(),
        "Scroll" => format!(
            "Scroll {} type={} direction={} wheel_times={}",
            loc(args),
            bare(args.get("type")),
            bare(args.get("direction")),
            args.get("wheel_times").map(|v| v.to_string()).unwrap_or_default()
        )
        .trim()
        .to_string(),
        "Shortcut" => format!("Shortcut shortcut={}", short(args.get("shortcut"), 100)),
        "Snapshot" => format!(
            "Snapshot use_vision={} use_dom={} use_annotation={} use_ui_tree={} display={} region={}",
            args.get("use_vision").map(|v| v.to_string()).unwrap_or_default(),
            args.get("use_dom").map(|v| v.to_string()).unwrap_or_default(),
            args.get("use_annotation").map(|v| v.to_string()).unwrap_or_default(),
            args.get("use_ui_tree").map(|v| v.to_string()).unwrap_or_default(),
            args.get("display").map(|v| v.to_string()).unwrap_or_default(),
            args.get("region").map(|v| v.to_string()).unwrap_or_default()
        )
        .trim()
        .to_string(),
        "Type" => {
            let n = args
                .get("text")
                .and_then(|v| v.as_str())
                .map(|s| s.chars().count())
                .unwrap_or(0);
            format!(
                "Type {} chars={n} clear={} press_enter={}",
                loc(args),
                args.get("clear").map(|v| v.to_string()).unwrap_or_default(),
                args.get("press_enter").map(|v| v.to_string()).unwrap_or_default()
            )
            .trim()
            .to_string()
        }
        "Wait" => format!(
            "Wait duration={}",
            args.get("duration").map(|v| v.to_string()).unwrap_or_default()
        ),
        "WaitFor" => format!(
            "WaitFor condition={} window_name={} timeout={}",
            short(args.get("condition"), 100),
            short(args.get("window_name"), 100),
            args.get("timeout").map(|v| v.to_string()).unwrap_or_default()
        )
        .trim()
        .to_string(),
        _ => name.to_string(),
    }
}

/// 结构化补充（只记计数 / 形态，不记内容；stub_child.py `_detail_for` 同款）。
/// `content` 是工具返回的 result 内容（Snapshot 的 elements 列表等）。
pub fn detail_for(
    name: &str,
    arguments: Option<&serde_json::Value>,
    content: Option<&serde_json::Value>,
) -> Option<serde_json::Value> {
    match name {
        "Snapshot" => {
            let n = content
                .and_then(|c| c.get("elements"))
                .and_then(|e| e.as_array())
                .map(|a| a.len())
                .unwrap_or(0);
            Some(serde_json::json!({"elements": n}))
        }
        "PowerShell" => Some(serde_json::json!({
            "timeout": arguments.and_then(|a| a.get("timeout")).cloned().unwrap_or(serde_json::Value::Null)
        })),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(json: &str) -> serde_json::Value {
        serde_json::from_str(json).unwrap()
    }

    #[test]
    fn all_21_tools_normalize_without_payload() {
        // B1-11 §四第 3 条：Click（label=1）→ "Click label=1 button=left clicks=1"。
        assert_eq!(
            normalize_target("Click", Some(&args(r#"{"label":1,"button":"left","clicks":1}"#))),
            "Click label=1 button=left clicks=1"
        );
        // Type 只记字符数，不记打字内容。
        let t = normalize_target(
            "Type",
            Some(&args(r#"{"label":2,"text":"secret-password","clear":true,"press_enter":false}"#)),
        );
        assert_eq!(t, "Type label=2 chars=15 clear=true press_enter=false");
        assert!(!t.contains("secret-password"));
        // Clipboard set 只记字符数。
        assert_eq!(
            normalize_target("Clipboard", Some(&args(r#"{"mode":"set","text":"abc"}"#))),
            "Clipboard mode=set chars=3"
        );
        assert_eq!(
            normalize_target("Clipboard", Some(&args(r#"{"mode":"get"}"#))),
            "Clipboard mode=get"
        );
        // PowerShell 全文记（上限 2000 字符），不截断短命令。
        assert_eq!(
            normalize_target("PowerShell", Some(&args(r#"{"command":"Get-Process"}"#))),
            "PowerShell command=Get-Process"
        );
        // FileSystem write 只记字节数，不记内容。
        assert_eq!(
            normalize_target(
                "FileSystem",
                Some(&args(r#"{"mode":"write","path":"a.txt","content":"hello"}"#))
            ),
            "FileSystem mode=write path=a.txt bytes=5"
        );
        // Notification 标题截断 100 字符，正文只记长度。
        let n = normalize_target(
            "Notification",
            Some(&args(r#"{"title":"hi","message":"private message","app_id":"app"}"#)),
        );
        assert_eq!(n, "Notification title=hi message_chars=15 app_id=app");
        assert!(!n.contains("private message"));
        // 其余工具只断言工具名前缀与不抛错（缺参数退化为工具名/空值）。
        for name in [
            "App", "ControlStatus", "DisplayInventory", "Move", "MultiEdit", "MultiSelect",
            "Process", "Registry", "Scrape", "Screenshot", "Scroll", "Shortcut", "Snapshot",
            "Wait", "WaitFor",
        ] {
            let out = normalize_target(name, Some(&args("{}")));
            assert!(out.starts_with(name), "{name} -> {out}");
        }
        assert_eq!(normalize_target("NoSuchTool", None), "NoSuchTool");
    }

    #[test]
    fn detail_counts_elements_only() {
        let d = detail_for(
            "Snapshot",
            None,
            Some(&args(r#"{"elements":[{"a":1},{"a":2}]}"#)),
        );
        assert_eq!(d, Some(serde_json::json!({"elements": 2})));
        assert_eq!(detail_for("Click", None, None), None);
    }
}
