//! 更新口子（B2-18）—— 新版本出了能自动提示、自动更新，不手动重装。
//!
//! 路线（已定）：Tauri updater（MuseLink 已依赖 tauri-plugin-updater 2.14.1，Minisign 公钥固化，
//! 见 B1-2 依赖清单）；端点走 GitHub Releases（仓库 muse-win）；行为：启动时检查 +
//! 设置页可手动检查，有新版先提示、用户点了再下、装完提示重启，不静默强更；只连 GitHub Releases，不连别处。
//!
//! 私钥不进仓库：Minisign 私钥放 GitHub Actions secret（`TAURI_SIGNING_PRIVATE_KEY`，
//! 浏览器设，B2-5 阶段办）；本单只留公钥占位与配置，不编“已设”。公钥未填（空或 TODO 占位）时
//! 更新检查直接报 NotConfigured，不静默跳过、不假装能更新。
//!
//! 模块归属：本文件是更新逻辑（检查 + 版本比较 + 提示门状态机），单独放，不与核心入口
//! （entry.rs）揉在一起。真正的下载/安装走 Tauri 侧 `crates/notebook-agent/src/updater.rs`
//! （tauri-plugin-updater 的 thin adapter，驱动本模块的状态机）；本模块不直接调 Tauri，
//! 沙箱里可测。

use std::cmp::Ordering;

/// GitHub Releases 端点前缀——更新只连这里，不连别处（仓库 muse-win；
/// 若 Sudo 定了别的仓库名，改这一处 + tauri.conf.json 的 endpoints，两处联动）。
pub const RELEASES_PREFIX: &str = "https://github.com/roserosie010820-pixel/muse-win/releases/";
pub const LATEST_JSON_URL: &str =
    "https://github.com/roserosie010820-pixel/muse-win/releases/latest/download/latest.json";

/// 公钥占位：B2-5 阶段填入 Minisign 公钥（与 Actions secret 里的私钥配对）。
/// 占位以 TODO 开头，检查时一律按“未配置”处理。
pub const PUBKEY_PLACEHOLDER: &str = "TODO-B2-5-填入-Minisign-公钥";

#[derive(Debug, Clone)]
pub struct UpdateConfig {
    /// 检查端点（latest.json 的 URL）；必须在 RELEASES_PREFIX 之下。
    pub endpoint: String,
    /// Minisign 公钥（tauri.conf.json plugins.updater.pubkey 同款）；None/空/TODO 占位 = 未配置。
    pub pubkey: Option<String>,
    /// 当前版本（Cargo.toml 的 version，如 "0.1.0"）。
    pub current_version: String,
}

impl UpdateConfig {
    pub fn new(endpoint: &str, pubkey: Option<String>, current_version: &str) -> Self {
        Self {
            endpoint: endpoint.to_string(),
            pubkey,
            current_version: current_version.to_string(),
        }
    }

    /// 公钥是否已配好（非空、不是 TODO 占位）。
    pub fn pubkey_configured(&self) -> bool {
        match &self.pubkey {
            Some(k) => !k.trim().is_empty() && !k.starts_with("TODO"),
            None => false,
        }
    }

    /// 端点是否只走 GitHub Releases（仓库 muse-win）。
    pub fn endpoint_allowed(&self) -> bool {
        self.endpoint.starts_with(RELEASES_PREFIX)
    }
}

/// 版本比较：数字段逐段比（1.10.0 > 1.9.0）；`-` 后的预发布后缀低于正式版（1.0.0-rc.1 < 1.0.0）；
/// 非数字段按字典序比。非法版本串按 "0.0.0" 计（不抛错、不阻塞检查）。
pub fn compare_versions(a: &str, b: &str) -> Ordering {
    fn parts(v: &str) -> (Vec<String>, Option<String>) {
        let (core, pre) = match v.split_once('-') {
            Some((c, p)) => (c, Some(p.to_string())),
            None => (v, None),
        };
        let segs = core
            .split('.')
            .map(|s| s.trim().to_string())
            .collect::<Vec<_>>();
        (segs, pre)
    }
    let (sa, pa) = parts(a);
    let (sb, pb) = parts(b);
    for i in 0..sa.len().max(sb.len()) {
        let x = sa.get(i).map(|s| s.as_str()).unwrap_or("0");
        let y = sb.get(i).map(|s| s.as_str()).unwrap_or("0");
        let ord = match (x.parse::<u64>(), y.parse::<u64>()) {
            (Ok(nx), Ok(ny)) => nx.cmp(&ny),
            _ => x.cmp(y),
        };
        if ord != Ordering::Equal {
            return ord;
        }
    }
    match (pa, pb) {
        (None, None) => Ordering::Equal,
        (Some(_), None) => Ordering::Less, // 预发布 < 正式版
        (None, Some(_)) => Ordering::Greater,
        (Some(x), Some(y)) => x.cmp(&y),
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum UpdateCheck {
    /// 更新未配置（公钥未填或端点不合法）：不检查、不提示、不假装能更新。
    NotConfigured { reason: String },
    UpToDate,
    Available {
        version: String,
        notes: String,
        pub_date: Option<String>,
    },
}

/// latest.json 抓取函数（可注入；默认走 reqwest blocking）。返回 (URL → body)。
pub type FetchFn = dyn Fn(&str) -> Result<String, String> + Send + Sync;

pub fn default_fetch(url: &str) -> Result<String, String> {
    crate::ensure_tls_provider();
    let client = reqwest::blocking::Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .build()
        .map_err(|e| e.to_string())?;
    let resp = client
        .get(url)
        .header("User-Agent", "muse-win-updater")
        .send()
        .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("更新检查 HTTP {}", resp.status()));
    }
    resp.text().map_err(|e| e.to_string())
}

/// 检查一次：只读，不下载、不安装、不重启。返回 NotConfigured / UpToDate / Available。
pub fn check_update(config: &UpdateConfig, fetch: Option<&FetchFn>) -> Result<UpdateCheck, String> {
    if !config.pubkey_configured() {
        return Ok(UpdateCheck::NotConfigured {
            reason: "更新未配置：Minisign 公钥未填（B2-5 阶段由浏览器设进 Actions secret 并填公钥，见 tauri.conf.json 占位）"
                .to_string(),
        });
    }
    if !config.endpoint_allowed() {
        return Ok(UpdateCheck::NotConfigured {
            reason: "更新端点不合法：只许走 GitHub Releases（仓库 muse-win），不连别处".to_string(),
        });
    }
    let fetch_fn: &FetchFn = match fetch {
        Some(f) => f,
        None => &default_fetch,
    };
    let body = fetch_fn(&config.endpoint)?;
    let value: serde_json::Value = serde_json::from_str(&body).map_err(|e| e.to_string())?;
    let version = value
        .get("version")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "latest.json 缺 version 字段".to_string())?;
    let notes = value
        .get("notes")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let pub_date = value
        .get("pub_date")
        .and_then(|v| v.as_str())
        .map(str::to_string);
    if compare_versions(version, &config.current_version) == Ordering::Greater {
        Ok(UpdateCheck::Available {
            version: version.to_string(),
            notes,
            pub_date,
        })
    } else {
        Ok(UpdateCheck::UpToDate)
    }
}

// ---------------------------------------------------------------------------
// 提示门状态机：检查 → 提示 → 用户点 → 下载 → 装完提示重启。不静默强更。
// 任何一步没按顺序走都报错，不许跳步：没提示就不能下载，没下载完就不能装，
// 没装完就不能提示重启。
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UpdateState {
    /// 更新未配置（公钥未填）：检查入口直接拒绝，不进 Checking。
    NotConfigured,
    Idle,
    Checking,
    /// 有新版，已提示，等用户点“下载并安装”或“以后再说”。
    Available { version: String },
    Downloading { version: String },
    /// 装完，等用户点“重启”（不自动重启）。
    ReadyToRestart { version: String },
}

pub struct UpdateFlow {
    pub state: UpdateState,
}

impl UpdateFlow {
    pub fn new(configured: bool) -> Self {
        Self {
            state: if configured {
                UpdateState::Idle
            } else {
                UpdateState::NotConfigured
            },
        }
    }

    /// 开始检查：只许从 Idle / UpToDate 后的 Idle / Available（重查）出发。
    pub fn begin_check(&mut self) -> Result<(), String> {
        match &self.state {
            UpdateState::Idle | UpdateState::Available { .. } => {
                self.state = UpdateState::Checking;
                Ok(())
            }
            UpdateState::NotConfigured => Err("更新未配置：Minisign 公钥未填，先配好再检查".to_string()),
            other => Err(format!("当前状态 {other:?} 不能开始检查")),
        }
    }

    /// 检查完成：Available → 提示态；UpToDate → 回 Idle；NotConfigured → 回 NotConfigured。
    pub fn on_checked(&mut self, check: UpdateCheck) -> Result<(), String> {
        if self.state != UpdateState::Checking {
            return Err(format!("当前状态 {:?} 不在检查中", self.state));
        }
        match check {
            UpdateCheck::Available { version, .. } => {
                self.state = UpdateState::Available { version };
            }
            UpdateCheck::UpToDate => {
                self.state = UpdateState::Idle;
            }
            UpdateCheck::NotConfigured { .. } => {
                self.state = UpdateState::NotConfigured;
            }
        }
        Ok(())
    }

    /// 用户点了“下载并安装”：只许从 Available 出发（没提示就不能下载）。
    pub fn confirm_download(&mut self) -> Result<String, String> {
        match &self.state {
            UpdateState::Available { version } => {
                let v = version.clone();
                self.state = UpdateState::Downloading { version: v.clone() };
                Ok(v)
            }
            other => Err(format!("当前状态 {other:?} 不能下载：须先有新版提示、用户点了再下")),
        }
    }

    /// 下载并安装完成：只许从 Downloading 出发。
    pub fn on_downloaded(&mut self) -> Result<(), String> {
        match &self.state {
            UpdateState::Downloading { version } => {
                let v = version.clone();
                self.state = UpdateState::ReadyToRestart { version: v };
                Ok(())
            }
            other => Err(format!("当前状态 {other:?} 不能标记装完：下载还没走完")),
        }
    }

    /// 用户点了“重启”：只许从 ReadyToRestart 出发（装完不自动重启）。
    pub fn confirm_restart(&mut self) -> Result<String, String> {
        match &self.state {
            UpdateState::ReadyToRestart { version } => Ok(version.clone()),
            other => Err(format!("当前状态 {other:?} 不能重启：新版还没装完")),
        }
    }

    /// 用户点了“以后再说”：只许从 Available 出发，回 Idle。
    pub fn dismiss(&mut self) -> Result<(), String> {
        match &self.state {
            UpdateState::Available { .. } => {
                self.state = UpdateState::Idle;
                Ok(())
            }
            other => Err(format!("当前状态 {other:?} 没有可驳回的提示")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_compare_numeric_segments() {
        assert_eq!(compare_versions("0.2.0", "0.1.0"), Ordering::Greater);
        assert_eq!(compare_versions("1.10.0", "1.9.0"), Ordering::Greater);
        assert_eq!(compare_versions("1.0.0", "1.0.0"), Ordering::Equal);
        assert_eq!(compare_versions("1.0.0-rc.1", "1.0.0"), Ordering::Less);
        assert_eq!(compare_versions("0.1.0", "0.2.0"), Ordering::Less);
    }

    #[test]
    fn endpoint_only_github_releases() {
        let ok = UpdateConfig::new(LATEST_JSON_URL, Some("dGVzdGtleQ".to_string()), "0.1.0");
        assert!(ok.endpoint_allowed());
        let bad = UpdateConfig::new("https://example.com/latest.json", Some("k".to_string()), "0.1.0");
        assert!(!bad.endpoint_allowed());
        assert!(matches!(
            check_update(&bad, None).unwrap(),
            UpdateCheck::NotConfigured { .. }
        ));
    }

    #[test]
    fn pubkey_placeholder_is_not_configured() {
        let c = UpdateConfig::new(LATEST_JSON_URL, Some(PUBKEY_PLACEHOLDER.to_string()), "0.1.0");
        assert!(!c.pubkey_configured());
        assert!(matches!(
            check_update(&c, None).unwrap(),
            UpdateCheck::NotConfigured { .. }
        ));
        let c2 = UpdateConfig::new(LATEST_JSON_URL, None, "0.1.0");
        assert!(!c2.pubkey_configured());
    }

    #[test]
    fn check_parses_latest_json() {
        let cfg = UpdateConfig::new(LATEST_JSON_URL, Some("YWJjZA".to_string()), "0.1.0");
        let fetch = |_url: &str| {
            Ok(r#"{"version":"0.2.0","notes":"新功能","pub_date":"2026-12-03T00:00:00Z"}"#.to_string())
        };
        let check = check_update(&cfg, Some(&fetch)).unwrap();
        assert_eq!(
            check,
            UpdateCheck::Available {
                version: "0.2.0".to_string(),
                notes: "新功能".to_string(),
                pub_date: Some("2026-12-03T00:00:00Z".to_string()),
            }
        );
        let same = check_update(&cfg, Some(&|_url: &str| {
            Ok(r#"{"version":"0.1.0","notes":""}"#.to_string())
        }))
        .unwrap();
        assert_eq!(same, UpdateCheck::UpToDate);
    }

    #[test]
    fn flow_enforces_prompt_before_download_and_restart_after_install() {
        let mut f = UpdateFlow::new(true);
        // 没检查就不能下载。
        assert!(f.confirm_download().is_err());
        assert!(f.confirm_restart().is_err());
        f.begin_check().unwrap();
        f.on_checked(UpdateCheck::Available {
            version: "0.2.0".to_string(),
            notes: String::new(),
            pub_date: None,
        })
        .unwrap();
        assert_eq!(f.state, UpdateState::Available { version: "0.2.0".to_string() });
        // 装完前不能重启。
        assert!(f.confirm_restart().is_err());
        let v = f.confirm_download().unwrap();
        assert_eq!(v, "0.2.0");
        assert!(f.confirm_restart().is_err());
        f.on_downloaded().unwrap();
        assert_eq!(f.state, UpdateState::ReadyToRestart { version: "0.2.0".to_string() });
        assert_eq!(f.confirm_restart().unwrap(), "0.2.0");
    }

    #[test]
    fn flow_dismiss_returns_to_idle() {
        let mut f = UpdateFlow::new(true);
        f.begin_check().unwrap();
        f.on_checked(UpdateCheck::Available {
            version: "0.2.0".to_string(),
            notes: String::new(),
            pub_date: None,
        })
        .unwrap();
        f.dismiss().unwrap();
        assert_eq!(f.state, UpdateState::Idle);
    }

    #[test]
    fn flow_not_configured_blocks_check() {
        let mut f = UpdateFlow::new(false);
        assert_eq!(f.state, UpdateState::NotConfigured);
        assert!(f.begin_check().is_err());
    }
}
