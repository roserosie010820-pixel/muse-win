//! 三级分级（entry.py 的 TIER1/2/3 + MODE_TIERS + classify_desktop_tool + approval_target 的 Rust 移植）。
//!
//! 桌面线 21 个工具按操作性质分级；带 mode 参数的工具按 mode 再分（mode 未知 / 缺失时
//! 分级为 None = 拒绝，宁可错杀不放行）。tier 表以 entry.py 为准（B1-11 已核：
//! Notification tier1、Scrape tier2；B1-4 的 winremote-mcp tiers.py 归属表不是融合侧定级）。
//! 文件线：list/read/search = tier1，write/mkdir = tier2；文件线不设删除端点。

use std::collections::HashMap;

pub const TIER1_TOOLS: &[&str] = &[
    "ControlStatus",
    "DisplayInventory",
    "Notification",
    "Screenshot",
    "Snapshot",
    "Wait",
    "WaitFor",
];

pub const TIER2_TOOLS: &[&str] = &[
    "Click", "Move", "MultiEdit", "MultiSelect", "Scrape", "Scroll", "Shortcut", "Type",
];

pub const TIER3_TOOLS: &[&str] = &["App", "PowerShell"];

/// 带 mode 的工具：mode → tier（mode 不在表里即未知，拒绝）。
pub fn mode_tiers() -> HashMap<&'static str, HashMap<&'static str, u8>> {
    let mut m: HashMap<&'static str, HashMap<&'static str, u8>> = HashMap::new();
    m.insert(
        "Clipboard",
        [("get", 1), ("set", 2)].into_iter().collect(),
    );
    m.insert(
        "FileSystem",
        [
            ("read", 1),
            ("list", 1),
            ("search", 1),
            ("info", 1),
            ("write", 2),
            ("copy", 2),
            ("move", 2),
            ("delete", 3),
        ]
        .into_iter()
        .collect(),
    );
    m.insert("Process", [("list", 1), ("kill", 3)].into_iter().collect());
    m.insert(
        "Registry",
        [("get", 1), ("list", 1), ("set", 3), ("delete", 3)]
            .into_iter()
            .collect(),
    );
    m
}

/// 桌面工具调用定级：返回 1 / 2 / 3；未知工具或未知 mode 返回 None。
/// None = 无法定级，入口拒绝转发（403），不猜、不放行。
pub fn classify_desktop_tool(name: &str, arguments: Option<&serde_json::Value>) -> Option<u8> {
    if TIER1_TOOLS.contains(&name) {
        return Some(1);
    }
    if TIER2_TOOLS.contains(&name) {
        return Some(2);
    }
    if TIER3_TOOLS.contains(&name) {
        return Some(3);
    }
    let modes = mode_tiers();
    let table = modes.get(name)?;
    let mode = arguments
        .and_then(|a| a.get("mode"))
        .and_then(|m| m.as_str())?;
    table.get(mode).copied()
}

/// 审批绑定目标：工具名 + mode + 关键路径参数。
/// 审批单只对同一工具、同一目标有效（批了删 A 文件不能拿去删 B 文件）。
pub fn approval_target(name: &str, arguments: Option<&serde_json::Value>) -> String {
    let mut parts = vec![name.to_string()];
    if let Some(args) = arguments {
        if let Some(mode) = args.get("mode").and_then(|m| m.as_str()) {
            if !mode.is_empty() {
                parts.push(mode.to_string());
            }
        }
        let key = args
            .get("path")
            .or_else(|| args.get("name"))
            .or_else(|| args.get("pid"))
            .map(|v| match v {
                serde_json::Value::String(s) => s.clone(),
                other => other.to_string(),
            })
            .unwrap_or_default();
        if !key.is_empty() {
            parts.push(key);
        }
    }
    parts.join(":")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(json: &str) -> serde_json::Value {
        serde_json::from_str(json).unwrap()
    }

    #[test]
    fn tier_table_matches_entry_py() {
        // B1-11 锁死值：Notification tier1、Scrape tier2。
        assert_eq!(classify_desktop_tool("Notification", None), Some(1));
        assert_eq!(classify_desktop_tool("Scrape", None), Some(2));
        assert_eq!(classify_desktop_tool("Screenshot", None), Some(1));
        assert_eq!(classify_desktop_tool("Click", None), Some(2));
        assert_eq!(classify_desktop_tool("PowerShell", None), Some(3));
        assert_eq!(
            classify_desktop_tool("FileSystem", Some(&args(r#"{"mode":"read"}"#))),
            Some(1)
        );
        assert_eq!(
            classify_desktop_tool("FileSystem", Some(&args(r#"{"mode":"delete"}"#))),
            Some(3)
        );
        assert_eq!(
            classify_desktop_tool("Clipboard", Some(&args(r#"{"mode":"set"}"#))),
            Some(2)
        );
        // 未知工具 / 未知 mode / 缺 mode → None（拒绝）。
        assert_eq!(classify_desktop_tool("NoSuchTool", None), None);
        assert_eq!(
            classify_desktop_tool("FileSystem", Some(&args(r#"{"mode":"explode"}"#))),
            None
        );
        assert_eq!(classify_desktop_tool("FileSystem", None), None);
    }

    #[test]
    fn approval_target_binds_tool_and_path() {
        assert_eq!(
            approval_target("FileSystem", Some(&args(r#"{"mode":"delete","path":"a.txt"}"#))),
            "FileSystem:delete:a.txt"
        );
        assert_eq!(approval_target("PowerShell", None), "PowerShell");
    }
}
