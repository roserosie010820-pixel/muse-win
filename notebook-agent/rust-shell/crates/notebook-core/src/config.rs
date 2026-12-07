//! 配置：`run/config.json`（B1-12 main.py default_config / load_config 的 Rust 移植）。
//!
//! pin 版 `config.rs` 的机制照搬：`expand_path`（`~/` 与 `%VAR%` 展开）、原子写回时保留未知字段、
//! BOM 剥离、`ensure_roots`（只验证用户选定目录，不替用户建 base_dir 外的目录）。
//! 字段与 pin 版不同：pin 版只有 port/read_only/roots；本单的字段是 main.py default_config 的
//! 全集（profile/port/child_port/token_file/log_file/allowlist/roots{path,read,write}），
//! 因为入口、子进程、令牌、日志、引导共用这一份配置。字段差异已记明，不是漏抄。

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

pub const DEFAULT_PORT: u16 = 18790;
pub const DEV_PORT: u16 = 18795;
pub const DEFAULT_CHILD_PORT: u16 = 18080;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RootEntry {
    pub path: PathBuf,
    /// search 授权是显式授予的（pin access.rs：legacy 配置转过去 search 是 Off；
    /// Python entry.py _handle_roots 用 e.get("search")，缺省即空列表）。默认 false，
    /// 与 pin/Python 一致——不要把它默认成 read。
    #[serde(default)]
    pub search: bool,
    #[serde(default = "default_true")]
    pub read: bool,
    #[serde(default = "default_true")]
    pub write: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentConfig {
    #[serde(default = "default_profile")]
    pub profile: String,
    /// None = 未指定，走 profile 默认（生产 18790 / 开发 18795）。
    #[serde(default)]
    pub port: Option<u16>,
    #[serde(default = "default_child_port")]
    pub child_port: u16,
    #[serde(default = "default_token_file")]
    pub token_file: PathBuf,
    #[serde(default = "default_log_file")]
    pub log_file: PathBuf,
    #[serde(default = "default_allowlist")]
    pub allowlist: Vec<String>,
    #[serde(default)]
    pub roots: BTreeMap<String, RootEntry>,
}

fn default_profile() -> String {
    // 发布形态默认生产（端口 18790）；开发用在 config.json 里显式写 "development"（18795）。
    "production".to_string()
}

fn default_child_port() -> u16 {
    DEFAULT_CHILD_PORT
}

fn default_token_file() -> PathBuf {
    PathBuf::from("run/token")
}

fn default_log_file() -> PathBuf {
    PathBuf::from("run/audit.log")
}

fn default_allowlist() -> Vec<String> {
    vec!["127.0.0.1/32".to_string()]
}

impl Default for AgentConfig {
    fn default() -> Self {
        let mut roots = BTreeMap::new();
        roots.insert(
            "demo".to_string(),
            RootEntry {
                path: PathBuf::from("run/roots/demo"),
                search: false,
                read: true,
                write: true,
            },
        );
        Self {
            profile: default_profile(),
            port: None,
            child_port: DEFAULT_CHILD_PORT,
            token_file: default_token_file(),
            log_file: default_log_file(),
            allowlist: default_allowlist(),
            roots,
        }
    }
}

/// 端口取值：override > config.port > profile 默认（pin 行为；entry.py resolve_port 同款）。
pub fn resolve_port(config_port: Option<u16>, port_override: Option<u16>, profile: &str) -> u16 {
    if let Some(p) = port_override {
        return p;
    }
    if let Some(p) = config_port {
        return p;
    }
    if profile == "development" {
        DEV_PORT
    } else {
        DEFAULT_PORT
    }
}

impl AgentConfig {
    pub fn load_from(path: &Path, base_dir: &Path) -> std::io::Result<Self> {
        let mut cfg = Self::default_for_base(base_dir);
        if path.exists() {
            let raw = std::fs::read_to_string(path)?;
            let user: serde_json::Value =
                serde_json::from_str(raw.trim_start_matches('\u{feff}'))?;
            cfg = merge_config(cfg, user);
        }
        Ok(cfg)
    }

    /// 默认配置（base_dir 相关的路径落到 base_dir 内；与 main.py default_config 同款）。
    pub fn default_for_base(base_dir: &Path) -> Self {
        let mut cfg = Self::default();
        cfg.token_file = base_dir.join("token");
        cfg.log_file = base_dir.join("audit.log");
        if let Some(demo) = cfg.roots.get_mut("demo") {
            demo.path = base_dir.join("roots").join("demo");
        }
        cfg
    }

    pub fn save_to(&self, path: &Path) -> std::io::Result<()> {
        // 保留未知字段，不用反序列化后的结构覆盖整份配置（pin config.rs save_to 同款）。
        let mut value = std::fs::read_to_string(path)
            .ok()
            .and_then(|s| {
                serde_json::from_str::<serde_json::Value>(s.trim_start_matches('\u{feff}')).ok()
            })
            .filter(|v| v.is_object())
            .unwrap_or_else(|| serde_json::json!({}));
        let known = serde_json::to_value(self)?;
        for (key, val) in known.as_object().unwrap() {
            value[key] = val.clone();
        }
        crate::storage::atomic_write(path, &serde_json::to_vec_pretty(&value)?)
    }

    /// 只验证用户选定目录，不因配置拼写错误创建新目录（pin ensure_roots 同款）。
    pub fn ensure_roots(&self) -> std::io::Result<()> {
        for (alias, entry) in &self.roots {
            if !entry.path.is_absolute() || !entry.path.is_dir() {
                return Err(std::io::Error::other(format!(
                    "根目录必须是已存在的绝对目录：{alias}={}",
                    entry.path.display()
                )));
            }
        }
        Ok(())
    }
}

fn merge_config(mut base: AgentConfig, user: serde_json::Value) -> AgentConfig {
    let Some(obj) = user.as_object() else {
        return base;
    };
    if let Some(v) = obj.get("profile").and_then(|v| v.as_str()) {
        base.profile = v.to_string();
    }
    if let Some(v) = obj.get("port").and_then(|v| v.as_u64()) {
        base.port = Some(v as u16);
    }
    if let Some(v) = obj.get("child_port").and_then(|v| v.as_u64()) {
        base.child_port = v as u16;
    }
    if let Some(v) = obj.get("token_file").and_then(|v| v.as_str()) {
        base.token_file = expand_path(Path::new(v));
    }
    if let Some(v) = obj.get("log_file").and_then(|v| v.as_str()) {
        base.log_file = expand_path(Path::new(v));
    }
    if let Some(v) = obj.get("allowlist").and_then(|v| v.as_array()) {
        base.allowlist = v
            .iter()
            .filter_map(|x| x.as_str().map(str::to_string))
            .collect();
    }
    if let Some(v) = obj.get("roots").and_then(|v| v.as_object()) {
        let mut roots = BTreeMap::new();
        for (alias, entry) in v {
            let Some(e) = entry.as_object() else { continue };
            let Some(p) = e.get("path").and_then(|x| x.as_str()) else {
                continue;
            };
            roots.insert(
                alias.clone(),
                RootEntry {
                    path: expand_path(Path::new(p)),
                    search: e.get("search").and_then(|x| x.as_bool()).unwrap_or(false),
                    read: e.get("read").and_then(|x| x.as_bool()).unwrap_or(true),
                    write: e.get("write").and_then(|x| x.as_bool()).unwrap_or(true),
                },
            );
        }
        base.roots = roots;
    }
    base
}

/// `~/` 与 `%VAR%` 展开（pin config.rs expand_path 原文移植）。
pub fn expand_path(path: &Path) -> PathBuf {
    let mut s = path.to_string_lossy().to_string();
    if (s == "~" || s.starts_with("~/") || s.starts_with("~\\"))
        && let Some(home) = dirs::home_dir()
    {
        s = format!("{}{}", home.display(), &s[1..]);
    }
    // 与 Windows Python expandvars 的 %NAME% 兼容；未知变量保持原样。
    let mut out = String::new();
    let mut rest = s.as_str();
    while let Some(start) = rest.find('%') {
        out.push_str(&rest[..start]);
        let tail = &rest[start + 1..];
        if let Some(end) = tail.find('%') {
            let name = &tail[..end];
            out.push_str(&std::env::var(name).unwrap_or_else(|_| format!("%{name}%")));
            rest = &tail[end + 1..];
        } else {
            out.push_str(&rest[start..]);
            rest = "";
            break;
        }
    }
    out.push_str(rest);
    PathBuf::from(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn port_resolution_override_beats_config_beats_profile() {
        assert_eq!(resolve_port(Some(18790), Some(19000), "development"), 19000);
        assert_eq!(resolve_port(Some(18790), None, "development"), 18790);
        assert_eq!(resolve_port(None, None, "development"), 18795);
        assert_eq!(resolve_port(None, None, "production"), 18790);
    }

    #[test]
    fn config_roundtrip_keeps_unknown_fields() {
        let dir = std::env::temp_dir()
            .join(format!("muse-config-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.json");
        let input = serde_json::json!({"roots":{"r":{"path":dir,"read":true,"write":false}},"future_option":{"enabled":true}});
        std::fs::write(&path, format!("\u{feff}{input}")).unwrap();
        let cfg = AgentConfig::load_from(&path, &dir).unwrap();
        assert_eq!(cfg.port, None);
        assert_eq!(cfg.roots["r"].write, false);
        let mut cfg2 = cfg.clone();
        cfg2.profile = "production".to_string();
        cfg2.save_to(&path).unwrap();
        let value: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!(value["future_option"]["enabled"], true);
        assert_eq!(value["profile"], "production");
        assert!(!std::fs::read(&path).unwrap().starts_with(&[239, 187, 191]));
        std::fs::remove_dir_all(dir).unwrap();
    }
}
