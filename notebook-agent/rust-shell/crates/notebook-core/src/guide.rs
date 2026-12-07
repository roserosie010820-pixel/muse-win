//! 引导流程（方案 §⑤之二）—— 从打开安装包到连上能用，全链条引导着走（guide.py 的 Rust 移植）。
//!
//! 6 步（brief 编号；与方案 §⑤之二的对应见 B1-13 交回 §一对照表）：
//! 1. tailscale   点一下，连接你的电脑（应用里直接装好连接、登上账号、开一直在线；
//!                装不上/登不上时同一句话原因 + 同一个按钮“再试一次”，不加第二个按钮）
//! 2. install     下载 → 双击 → 打开即用（复用 Installer.install 7 步；
//!                连接码配对动作——复制——直接在这一步里走完，扫码在设置页）
//! 3. roots       授权文件夹（默认 demo 根；可加/改；validate_roots 校验）
//! 4. first-task  第一次真实任务（读 demo 文件 + 截一张图 tier1 只读）
//! 5. recovery    断线/异常引导（跑一次自检，确认断了能报出原因）
//! 6. done        引导完成（记进 installed.json，不再重复弹；设置页可重开）
//!
//! 状态机：每步 pending → done / blocked；第 5 步不是线性关卡——它在第 2 步装完后随时可用；
//! run_step5 跑一次自检，确认诊断通路本身能工作。完成条件：第 1–5 步 done → 第 6 步 done；
//! 没走完 complete() 拒绝，不假装完成。
//!
//! 形态定稿（B1-14 §二，B2-16）：**工作台内分步提示**。安装向导页与托盘状态两条已否掉
//! （写进渲染稿附录，P20 门走过）。工作台 UI 层（crates/notebook-agent/ui）按本模块的
//! 接口渲染：STEP_DEFS 文案、status_summary()、recovery_guidance()、diagnose()、
//! reconnect()、reopen()、complete()、should_show_guide()。
//!
//! 文案一律大白话：每步一句话说清“这一步干什么、卡住怎么办”（STEP_DEFS 逐字取自 guide.py）。

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::config::{AgentConfig, RootEntry};
use crate::entry::validate_roots;
use crate::installer::{
    Installer, TailscaleSetupOutcome, TailscaleStatus, default_tailscale_probe, setup_tailscale,
};
use crate::service::{default_config, ensure_roots};

pub const DEMO_FILENAME: &str = "欢迎.txt";
pub const DEMO_FILE_CONTENT: &str =
    "欢迎使用 muse-win！\n这是引导任务的演示文件，读到它就说明文件线通了。\n";
pub const GUIDE_VERSION: &str = "0.1.0";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StepDef {
    pub id: &'static str,
    pub title: &'static str,
    pub what: &'static str,
    pub stuck: &'static str,
}

pub const STEP_DEFS: &[StepDef] = &[
    StepDef {
        id: "tailscale",
        title: "点一下，连接你的电脑",
        what: "点一下面的按钮，应用帮你装好连接、登上你的账号；装好登上，这一步就过了。",
        stuck: "装不上、登不上时，同一个按钮会变成“再试一次”，点它重来，不用做别的。",
    },
    StepDef {
        id: "install",
        title: "下载、双击、打开即用",
        what: "这一步把程序装上，打开工作台；你的连接码就在这一步复制，贴进 Muse 的安全卡一次就连上，想扫码就去设置页点「扫码」。",
        stuck: "哪一步失败就报哪一步的原因，修好重来；连接码只完整显示一次，丢了去设置页重新生成。",
    },
    StepDef {
        id: "roots",
        title: "授权文件夹",
        what: "这一步选 Muse 能读写哪些文件夹；默认有个 demo 文件夹给你试手，不用自己找文件。",
        stuck: "想加自己的文件夹就选一个存在的目录；选了不存在的目录就停在这步，换一个再选；一个都不选也停在这步。",
    },
    StepDef {
        id: "first-task",
        title: "第一次真实任务",
        what: "这一步让 Muse 真做一次事：读一个 demo 文件，再截一张图，工作区里看得到结果，证明连上且能用。",
        stuck: "走不通就停在这步报原因，不假装完成；修好点“再试一次”。",
    },
    StepDef {
        id: "recovery",
        title: "断线了怎么办",
        what: "这一步先自检一次：确认以后断线时能报出原因、给下一步，不把你丢在报错前。",
        stuck: "按报的原因走：点一键重连、重开向导、看日志，三选一。",
    },
    StepDef {
        id: "done",
        title: "完成",
        what: "引导走完了，以后打开不再重复弹；想重看去设置页点“重新打开引导”。",
        stuck: "",
    },
];

pub const STEP_IDS: &[&str] = &["tailscale", "install", "roots", "first-task", "recovery", "done"];
const ACTIONABLE: &[&str] = &["tailscale", "install", "roots", "first-task", "recovery"];

#[derive(Debug, Clone, Serialize)]
pub struct RecoveryRow {
    pub reason: &'static str,
    pub next: &'static str,
    pub actions: &'static [&'static str],
}

pub fn recovery_table() -> BTreeMap<&'static str, RecoveryRow> {
    let mut m = BTreeMap::new();
    m.insert(
        "ok",
        RecoveryRow {
            reason: "现在一切正常，文件线和桌面线都通。",
            next: "不用做什么；以后断了，按报的原因走下一步。",
            actions: &["看日志"],
        },
    );
    m.insert(
        "tailscale_down",
        RecoveryRow {
            reason: "连接断了：这台电脑和 Muse 没连上。",
            next: "点电脑右下角的连接图标，确认已登录，再点一键重连。",
            actions: &["一键重连", "看日志"],
        },
    );
    m.insert(
        "service_down",
        RecoveryRow {
            reason: "服务没起来：入口 /api/health 不通，文件线和桌面线都断了。",
            next: "把程序退出再打开（托盘 → 退出，再双击打开）；还不通就看日志。",
            actions: &["一键重连", "看日志", "重开向导"],
        },
    );
    m.insert(
        "child_down",
        RecoveryRow {
            reason: "桌面子进程挂了：文件线还通，桌面操作做不了。",
            next: "监管器会自动重启子进程，等 10 秒点一键重连；还不通就看日志或重开向导。",
            actions: &["一键重连", "看日志", "重开向导"],
        },
    );
    m.insert(
        "token_rotated",
        RecoveryRow {
            reason: "连接码换过了：你手里是旧的，换过之后旧的马上失效。",
            next: "去设置页看连接码状态，用新的连接码重新贴给 Muse。",
            actions: &["一键重连", "重开向导"],
        },
    );
    m.insert(
        "token_revoked",
        RecoveryRow {
            reason: "连接码已作废：设置页点过吊销，旧的作废了。",
            next: "去设置页重新生成一个连接码，再贴给 Muse。",
            actions: &["一键重连", "重开向导"],
        },
    );
    m.insert(
        "token_401",
        RecoveryRow {
            reason: "连接码不对：贴错了，或者格式不对，认不出来。",
            next: "核对连接码是不是完整复制的（43 个字符），错了重贴；还不行就去设置页重新生成。",
            actions: &["一键重连", "重开向导"],
        },
    );
    m
}

/// 断线/异常引导：原因一句话 + 下一步一句话 + 动作（三选一子集）。
/// kind 不在表里即报错，不编一个通用的顶上去——引导表缺项是 bug，要在 B1 暴露，不在 B2 真机上才发现。
pub fn recovery_guidance(kind: &str) -> Result<serde_json::Value, String> {
    let table = recovery_table();
    let Some(row) = table.get(kind) else {
        return Err(format!("没有这种断线原因：{kind:?}（引导表须补一项）"));
    };
    Ok(serde_json::json!({
        "kind": kind,
        "reason": row.reason,
        "next": row.next,
        "actions": row.actions,
    }))
}

pub fn tailscale_outcome(status: &TailscaleStatus) -> (&'static str, String) {
    if !status.checked {
        return (
            "not-checked",
            "连接状态没探到：在这台电脑上复核，确认已装已登录再继续。".to_string(),
        );
    }
    if status.installed != Some(true) {
        return (
            "not-installed",
            "还没装连接：点下面的按钮，应用帮你装好、登上。".to_string(),
        );
    }
    if status.logged_in != Some(true) {
        return (
            "not-logged-in",
            "还没登上：点下面的按钮打开登录页，用你的账号登一下。".to_string(),
        );
    }
    ("ok", "已装已登录".to_string())
}

// ---------------------------------------------------------------------------
// 状态落盘：installed.json 里 "guide" 一节
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GuideStepState {
    #[serde(default = "default_pending")]
    pub status: String,
    #[serde(default)]
    pub detail: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub probe: Option<serde_json::Value>,
}

fn default_pending() -> String {
    "pending".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GuideState {
    #[serde(default)]
    pub completed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_at: Option<String>,
    #[serde(default = "default_current_step")]
    pub current_step: String,
    #[serde(default)]
    pub reopen_count: u32,
    #[serde(default)]
    pub steps: BTreeMap<String, GuideStepState>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub roots: Option<serde_json::Value>,
}

fn default_current_step() -> String {
    "tailscale".to_string()
}

pub fn fresh_guide_state() -> GuideState {
    let mut steps = BTreeMap::new();
    for def in STEP_DEFS {
        steps.insert(
            def.id.to_string(),
            GuideStepState {
                status: "pending".to_string(),
                detail: String::new(),
                probe: None,
            },
        );
    }
    GuideState {
        completed: false,
        completed_at: None,
        current_step: "tailscale".to_string(),
        reopen_count: 0,
        steps,
        roots: None,
    }
}

pub fn load_guide_state(marker_path: &Path) -> GuideState {
    let mut state = fresh_guide_state();
    let Ok(text) = std::fs::read_to_string(marker_path) else {
        return state;
    };
    let Ok(marker) = serde_json::from_str::<serde_json::Value>(&text) else {
        return state;
    };
    let Some(stored) = marker.get("guide") else {
        return state;
    };
    if !stored.is_object() {
        return state;
    }
    if let Some(v) = stored.get("completed").and_then(|v| v.as_bool()) {
        state.completed = v;
    }
    if let Some(v) = stored.get("completed_at").and_then(|v| v.as_str()) {
        state.completed_at = Some(v.to_string());
    }
    if let Some(v) = stored.get("current_step").and_then(|v| v.as_str()) {
        if STEP_IDS.contains(&v) {
            state.current_step = v.to_string();
        }
    }
    if let Some(v) = stored.get("reopen_count").and_then(|v| v.as_u64()) {
        state.reopen_count = v as u32;
    }
    if let Some(steps) = stored.get("steps").and_then(|v| v.as_object()) {
        for (id, row) in steps {
            let Some(slot) = state.steps.get_mut(id) else {
                continue;
            };
            if let Some(s) = row.get("status").and_then(|v| v.as_str()) {
                if ["pending", "done", "blocked"].contains(&s) {
                    slot.status = s.to_string();
                }
            }
            if let Some(d) = row.get("detail").and_then(|v| v.as_str()) {
                slot.detail = d.to_string();
            }
            if id == "tailscale" {
                if let Some(p) = row.get("probe") {
                    slot.probe = Some(p.clone());
                }
            }
        }
    }
    if let Some(r) = stored.get("roots") {
        state.roots = Some(r.clone());
    }
    state
}

pub fn save_guide_state(marker_path: &Path, state: &GuideState) -> Result<(), String> {
    let mut marker: serde_json::Value = std::fs::read_to_string(marker_path)
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .filter(|v: &serde_json::Value| v.is_object())
        .unwrap_or_else(|| serde_json::json!({}));
    marker["guide"] = serde_json::to_value(state).map_err(|e| e.to_string())?;
    if let Some(parent) = marker_path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
    }
    let tmp = marker_path.with_extension("json.tmp");
    std::fs::write(&tmp, serde_json::to_string_pretty(&marker).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, marker_path).map_err(|e| e.to_string())?;
    Ok(())
}

/// 引导该不该弹：没完成过就弹，完成过就不弹（设置页可重开）。
pub fn should_show_guide(marker_path: &Path) -> bool {
    !load_guide_state(marker_path).completed
}

// ---------------------------------------------------------------------------
// HTTP 请求（可注入；默认 reqwest blocking，与 Python 的 urllib 同款同步语义）
// ---------------------------------------------------------------------------

/// (method, url, token, body) -> (status, body_bytes)。status 0 = 连不上。
pub type HttpFn = dyn Fn(&str, &str, Option<&str>, Option<&serde_json::Value>) -> (u16, Vec<u8>)
    + Send
    + Sync;

pub fn default_http_request(
    method: &str,
    url: &str,
    token: Option<&str>,
    body: Option<&serde_json::Value>,
) -> (u16, Vec<u8>) {
    crate::ensure_tls_provider();
    let client = match reqwest::blocking::Client::builder()
        .timeout(std::time::Duration::from_secs(10))
        .build()
    {
        Ok(c) => c,
        Err(e) => return (0, e.to_string().into_bytes()),
    };
    let mut req = match method {
        "POST" => client.post(url),
        _ => client.get(url),
    };
    if let Some(t) = token {
        req = req.header("Authorization", format!("Bearer {t}"));
    }
    if let Some(b) = body {
        req = req.header("Content-Type", "application/json").body(b.to_string());
    }
    match req.send() {
        Ok(resp) => {
            let status = resp.status().as_u16();
            let bytes = resp.bytes().map(|b| b.to_vec()).unwrap_or_default();
            (status, bytes)
        }
        Err(e) => {
            if let Some(status) = e.status() {
                (status.as_u16(), e.to_string().into_bytes())
            } else {
                (0, e.to_string().into_bytes())
            }
        }
    }
}

fn parse_json(raw: &[u8]) -> Option<serde_json::Value> {
    let parsed: serde_json::Value = serde_json::from_slice(raw).ok()?;
    if parsed.is_object() {
        Some(parsed)
    } else {
        None
    }
}

/// 诊断时 handle 提供的本地状态（有 handle 时 401 再分轮换/吊销/贴错，没 handle 统称 token_401）。
pub struct DiagnoseHandle<'a> {
    pub current_token: Option<String>,
    pub child_alive: bool,
    pub _phantom: std::marker::PhantomData<&'a ()>,
}

impl<'a> DiagnoseHandle<'a> {
    pub fn new(current_token: Option<String>, child_alive: bool) -> Self {
        Self {
            current_token,
            child_alive,
            _phantom: std::marker::PhantomData,
        }
    }
}

/// 断线诊断（按根因顺序查，第一个命中的就是原因，不往下猜）。
/// 顺序：连接（给了 probe 才查）→ 服务 /api/health →
/// 连接码（/agent/v1/roots 401：有 handle 时再分轮换/吊销/贴错）→
/// 桌面子进程（有 handle 看监管器，没 handle 调 tools/list）。
/// 返回 recovery_guidance(kind) + detail（原始证据，如 HTTP 码）。
pub fn diagnose(
    base_url: &str,
    token: Option<&str>,
    handle: Option<&DiagnoseHandle>,
    tailscale_probe: Option<&dyn Fn() -> TailscaleStatus>,
    request: Option<&HttpFn>,
) -> serde_json::Value {
    let req: &HttpFn = match request {
        Some(r) => r,
        None => &default_http_request,
    };
    if let Some(probe) = tailscale_probe {
        let status = probe();
        let (outcome, guidance) = tailscale_outcome(&status);
        if status.checked && outcome != "ok" {
            let mut row = recovery_guidance("tailscale_down").unwrap();
            row["detail"] = serde_json::Value::String(guidance);
            return row;
        }
    }
    let (code, _) = req("GET", &format!("{base_url}/api/health"), None, None);
    if code != 200 {
        let mut row = recovery_guidance("service_down").unwrap();
        row["detail"] = serde_json::Value::String(format!("/api/health 返回 {code}（0 = 连不上）"));
        return row;
    }
    let (code, _) = req("GET", &format!("{base_url}/agent/v1/roots"), token, None);
    if code == 401 {
        let kind = match handle {
            Some(h) => {
                if h.current_token.is_none() {
                    "token_revoked"
                } else if h.current_token.as_deref() != token {
                    "token_rotated"
                } else {
                    "token_401"
                }
            }
            None => "token_401",
        };
        let mut row = recovery_guidance(kind).unwrap();
        row["detail"] = serde_json::Value::String("/agent/v1/roots 返回 401".to_string());
        return row;
    }
    if code != 200 {
        let mut row = recovery_guidance("service_down").unwrap();
        row["detail"] = serde_json::Value::String(format!("/agent/v1/roots 返回 {code}"));
        return row;
    }
    let alive = match handle {
        Some(h) => h.child_alive,
        None => {
            let (code, raw) = req(
                "POST",
                &format!("{base_url}/desktop/mcp"),
                token,
                Some(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})),
            );
            code == 200 && parse_json(&raw).map(|p| p.get("result").is_some()).unwrap_or(false)
        }
    };
    if !alive {
        let mut row = recovery_guidance("child_down").unwrap();
        row["detail"] = serde_json::Value::String(
            if handle.is_some() {
                "桌面子进程没活着（监管器状态）".to_string()
            } else {
                "tools/list 没返回结果".to_string()
            },
        );
        return row;
    }
    let mut row = recovery_guidance("ok").unwrap();
    row["detail"] = serde_json::Value::String("文件线 + 桌面线都通".to_string());
    row
}

fn percent_encode(s: &str) -> String {
    // urllib.parse.quote(safe='') 同款：只留字母、数字与 _.-~，其余按 UTF-8 字节 %XX。
    let mut out = String::new();
    for b in s.as_bytes() {
        let c = *b as char;
        if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-' | '~') {
            out.push(c);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn next_step(step_id: &str) -> &'static str {
    let order = ["tailscale", "install", "roots", "first-task", "recovery", "done"];
    for (i, s) in order.iter().enumerate() {
        if *s == step_id {
            return order.get(i + 1).copied().unwrap_or("done");
        }
    }
    "done"
}

// ---------------------------------------------------------------------------
// 引导状态机
// ---------------------------------------------------------------------------

pub struct Guide {
    pub install_dir: PathBuf,
    pub marker_path: PathBuf,
    pub base_dir: PathBuf,
    pub config_path: PathBuf,
    pub state: GuideState,
    probe: Box<dyn Fn() -> TailscaleStatus + Send + Sync>,
}

pub struct StepOutcome {
    pub ok: bool,
    pub outcome: Option<String>,
    pub guidance: Option<String>,
    pub error: Option<String>,
}

impl Guide {
    pub fn new(
        install_dir: impl Into<PathBuf>,
        base_dir: Option<PathBuf>,
        config_path: Option<PathBuf>,
    ) -> Self {
        Self::with_probe(install_dir, base_dir, config_path, Box::new(default_tailscale_probe))
    }

    pub fn with_probe(
        install_dir: impl Into<PathBuf>,
        base_dir: Option<PathBuf>,
        config_path: Option<PathBuf>,
        probe: Box<dyn Fn() -> TailscaleStatus + Send + Sync>,
    ) -> Self {
        let install_dir = install_dir.into();
        let marker_path = install_dir.join("installed.json");
        let base_dir = base_dir.unwrap_or_else(|| install_dir.join("run"));
        let config_path = config_path.unwrap_or_else(|| base_dir.join("config.json"));
        let state = load_guide_state(&marker_path);
        Self {
            install_dir,
            marker_path,
            base_dir,
            config_path,
            state,
            probe,
        }
    }

    fn set_step(&mut self, step_id: &str, status: &str, detail: &str) {
        if let Some(slot) = self.state.steps.get_mut(step_id) {
            slot.status = status.to_string();
            slot.detail = detail.to_string();
        }
        if status == "done" {
            self.state.current_step = next_step(step_id).to_string();
        }
    }

    fn save(&self) -> Result<(), String> {
        save_guide_state(&self.marker_path, &self.state)
    }

    /// 把某一步记为 done（安装器已装完时，工作台打开即把第 2 步记 done，不重跑安装）。
    /// 只在该步还是 pending/blocked 时改，已 done 的不动。
    pub fn mark_step_done(&mut self, step_id: &str, detail: &str) -> Result<(), String> {
        let current = self
            .state
            .steps
            .get(step_id)
            .map(|s| s.status.clone())
            .unwrap_or_default();
        if current != "done" {
            self.set_step(step_id, "done", detail);
            self.save()?;
        }
        Ok(())
    }

    /// B1-14 用：当前步 + 每步状态 + 完成与否（渲染用，不含连接码）。
    pub fn status_summary(&self) -> serde_json::Value {
        let mut steps = serde_json::Map::new();
        for def in STEP_DEFS {
            let st = self
                .state
                .steps
                .get(def.id)
                .map(|s| s.status.clone())
                .unwrap_or_else(|| "pending".to_string());
            steps.insert(
                def.id.to_string(),
                serde_json::json!({"status": st, "title": def.title}),
            );
        }
        serde_json::json!({
            "completed": self.state.completed,
            "current_step": self.state.current_step,
            "reopen_count": self.state.reopen_count,
            "steps": steps,
        })
    }

    /// 默认授权目录：base_dir 内的 demo 根（只含演示文件，不是用户文件）。
    pub fn default_roots(&self) -> BTreeMap<String, RootEntry> {
        let mut roots = BTreeMap::new();
        roots.insert(
            "demo".to_string(),
            RootEntry {
                path: self.base_dir.join("roots").join("demo"),
                search: false,
                read: true,
                write: true,
            },
        );
        roots
    }

    // -- 第 1 步 --------------------------------------------------------
    /// 点一下，连接你的电脑：应用里直接装好连接、登上账号、开一直在线。
    /// 探针已过直接 done；没过就跑 setup_tailscale()：装不上/登不上时
    /// 只回一句话原因，前端同一个按钮变“再试一次”重跑本函数，不加第二个按钮。
    /// “先用文件线”分支已删（老大 2026-12-07 新令：第 1 步直接装好登上，不留跳过按钮）。
    pub fn run_step1(&mut self) -> Result<StepOutcome, String> {
        let status = (self.probe)();
        let (outcome, guidance) = tailscale_outcome(&status);
        if let Some(slot) = self.state.steps.get_mut("tailscale") {
            slot.probe = Some(serde_json::json!({
                "installed": status.installed,
                "logged_in": status.logged_in,
                "checked": status.checked,
            }));
        }
        if outcome == "ok" {
            self.set_step("tailscale", "done", "已装已登录");
            self.save()?;
            return Ok(StepOutcome {
                ok: true,
                outcome: Some(outcome.to_string()),
                guidance: Some(guidance),
                error: None,
            });
        }
        match setup_tailscale() {
            Ok(TailscaleSetupOutcome::Ready) => {
                // 装完再探一次：通了才算 done。
                let status = (self.probe)();
                let (outcome, guidance) = tailscale_outcome(&status);
                if outcome == "ok" {
                    self.set_step("tailscale", "done", "已装已登录");
                    self.save()?;
                    Ok(StepOutcome {
                        ok: true,
                        outcome: Some(outcome.to_string()),
                        guidance: Some(guidance),
                        error: None,
                    })
                } else {
                    self.set_step("tailscale", "blocked", &guidance);
                    self.save()?;
                    Ok(StepOutcome {
                        ok: false,
                        outcome: Some(outcome.to_string()),
                        guidance: Some(guidance),
                        error: None,
                    })
                }
            }
            Ok(TailscaleSetupOutcome::LoginOpened) => {
                let guidance =
                    "浏览器已打开登录页，用你的账号登一下，登完点“再试一次”。".to_string();
                self.set_step("tailscale", "blocked", &guidance);
                self.save()?;
                Ok(StepOutcome {
                    ok: false,
                    outcome: Some("login-opened".to_string()),
                    guidance: Some(guidance),
                    error: None,
                })
            }
            Err(e) => {
                self.set_step("tailscale", "blocked", &e.reason);
                self.save()?;
                Ok(StepOutcome {
                    ok: false,
                    outcome: Some(e.phase.to_string()),
                    guidance: Some(e.reason),
                    error: Some(e.detail),
                })
            }
        }
    }

    // -- 第 2 步 --------------------------------------------------------
    /// 下载 → 双击 → 打开即用：复用 Installer.install 7 步。
    /// 第 1 步的结论带过来，不重复问：第 1 步已过且探过 ok 时，安装器的前置自检直接用缓存的结论；否则走 fresh probe。
    pub fn run_step2(
        &mut self,
        payload_path: Option<PathBuf>,
        dry_run: bool,
        skip_tailscale_check: bool,
    ) -> Result<StepOutcome, String> {
        let cached_ok = self.state.steps.get("tailscale").map(|s| s.status.as_str()) == Some("done")
            && self
                .state
                .steps
                .get("tailscale")
                .and_then(|s| s.probe.as_ref())
                .map(|p| {
                    p.get("checked").and_then(|v| v.as_bool()).unwrap_or(false)
                        && p.get("installed").and_then(|v| v.as_bool()).unwrap_or(false)
                        && p.get("logged_in").and_then(|v| v.as_bool()).unwrap_or(false)
                })
                .unwrap_or(false);
        let probe: Box<dyn Fn() -> TailscaleStatus + Send + Sync> = if cached_ok {
            Box::new(|| TailscaleStatus {
                installed: Some(true),
                logged_in: Some(true),
                checked: true,
                guidance: String::new(),
            })
        } else {
            Box::new(default_tailscale_probe)
        };
        let port = crate::config::DEFAULT_PORT;
        let mut installer = Installer::with_probe(
            &self.install_dir,
            payload_path,
            port,
            dry_run,
            skip_tailscale_check,
            probe,
        );
        match installer.install() {
            Ok(_steps) => {
                self.set_step("install", "done", "7 步全过");
                self.save()?;
                Ok(StepOutcome {
                    ok: true,
                    outcome: None,
                    guidance: None,
                    error: None,
                })
            }
            Err(e) => {
                self.set_step("install", "blocked", &e.message);
                self.save()?;
                Ok(StepOutcome {
                    ok: false,
                    outcome: None,
                    guidance: None,
                    error: Some(e.message),
                })
            }
        }
    }

    // -- 第 3 步 --------------------------------------------------------
    /// 授权文件夹：默认 demo 根已备好；用户可加/改。
    /// 至少要有一个已授权的根才能进第 4 步——用户一个都不选（空 dict）就停在这步。
    /// 目录不存在 → validate_roots 拒收，停步给重选引导；base_dir 外的根不自动建，缺了同样拒收。
    /// 选好的根写进 config.json（服务下次启动按这份授权起；运行中的服务由 B1-14 设置页重起生效）。
    pub fn run_step3(&mut self, roots: Option<BTreeMap<String, RootEntry>>) -> Result<StepOutcome, String> {
        let roots = roots.unwrap_or_else(|| self.default_roots());
        if roots.is_empty() {
            let reason = "至少授权一个目录才能继续：默认 demo 目录已备好，点一下就用；不想用它就选一个自己的目录。";
            self.set_step("roots", "blocked", reason);
            self.save()?;
            return Ok(StepOutcome {
                ok: false,
                outcome: None,
                guidance: None,
                error: Some(reason.to_string()),
            });
        }
        ensure_roots(&roots, &self.base_dir).map_err(|e| e.to_string())?;
        if let Err(e) = validate_roots(&roots) {
            let reason = format!("{e}。重新选一个存在的目录。");
            self.set_step("roots", "blocked", &reason);
            self.save()?;
            return Ok(StepOutcome {
                ok: false,
                outcome: None,
                guidance: None,
                error: Some(e),
            });
        }
        self.save_roots_to_config(&roots)?;
        self.state.roots = Some(serde_json::to_value(&roots).map_err(|e| e.to_string())?);
        let names: Vec<String> = roots.keys().cloned().collect();
        self.set_step("roots", "done", &format!("已授权：{}", names.join("、")));
        self.save()?;
        Ok(StepOutcome {
            ok: true,
            outcome: None,
            guidance: None,
            error: None,
        })
    }

    fn save_roots_to_config(&self, roots: &BTreeMap<String, RootEntry>) -> Result<(), String> {
        let mut cfg = if self.config_path.exists() {
            AgentConfig::load_from(&self.config_path, &self.base_dir).map_err(|e| e.to_string())?
        } else {
            default_config(&self.base_dir)
        };
        cfg.roots = roots.clone();
        if let Some(parent) = self.config_path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
        }
        cfg.save_to(&self.config_path).map_err(|e| e.to_string())
    }

    // -- 第 4 步 --------------------------------------------------------
    /// 第一次真实任务：读 demo 文件 + 截一张图（tier1 只读）。
    /// 走不通停在这步报原因，不假装完成。沙箱 stub 的 Screenshot 只返回 stub 标记、不执行真实桌面动作——
    /// 真截图只在 B2 真机上验，这里只证明桌面线通（JSON-RPC 有 result、无 error）。
    pub fn run_step4(
        &mut self,
        base_url: &str,
        token: Option<&str>,
        request: Option<&HttpFn>,
        demo_filename: &str,
    ) -> Result<StepOutcome, String> {
        let req: &HttpFn = match request {
            Some(r) => r,
            None => &default_http_request,
        };
        let demo_dir = self.default_roots()["demo"].path.clone();
        std::fs::create_dir_all(&demo_dir).map_err(|e| e.to_string())?;
        let seed_path = demo_dir.join(demo_filename);
        if !seed_path.exists() {
            std::fs::write(&seed_path, DEMO_FILE_CONTENT).map_err(|e| e.to_string())?;
        }
        let url = format!(
            "{base_url}/agent/v1/read?root=demo&path={}",
            percent_encode(demo_filename)
        );
        let (code, raw) = req("GET", &url, token, None);
        if code != 200 {
            let reason = format!("文件线读不到 demo 文件：HTTP {code}，先确认服务在跑、连接码没错。");
            self.set_step("first-task", "blocked", &reason);
            self.save()?;
            return Ok(StepOutcome {
                ok: false,
                outcome: None,
                guidance: None,
                error: Some(reason),
            });
        }
        let parsed = parse_json(&raw);
        let content_ok = parsed
            .as_ref()
            .and_then(|p| p.get("content"))
            .and_then(|c| c.as_str())
            == Some(DEMO_FILE_CONTENT);
        if !content_ok {
            let reason = "文件线读回来的内容不对：demo 文件可能被改过，删掉它让引导重建一个。";
            self.set_step("first-task", "blocked", reason);
            self.save()?;
            return Ok(StepOutcome {
                ok: false,
                outcome: None,
                guidance: None,
                error: Some(reason.to_string()),
            });
        }
        let (code, raw) = req(
            "POST",
            &format!("{base_url}/desktop/mcp"),
            token,
            Some(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "Screenshot", "arguments": {}}})),
        );
        let parsed = parse_json(&raw);
        if code != 200 || parsed.as_ref().map(|p| p.get("result").is_some()).unwrap_or(false) == false {
            let mut detail = String::new();
            if let Some(p) = &parsed {
                if let Some(err) = p.get("error").and_then(|e| e.get("message")).and_then(|m| m.as_str()) {
                    detail = format!("：{err}");
                }
            }
            let reason = format!("桌面线截屏失败：HTTP {code}{detail}，先确认桌面子进程在跑，再点“再试一次”。");
            self.set_step("first-task", "blocked", &reason);
            self.save()?;
            return Ok(StepOutcome {
                ok: false,
                outcome: None,
                guidance: None,
                error: Some(reason),
            });
        }
        self.set_step("first-task", "done", &format!("读了 {demo_filename}，截了一张图（tier1 只读）"));
        self.save()?;
        Ok(StepOutcome {
            ok: true,
            outcome: None,
            guidance: None,
            error: None,
        })
    }

    // -- 第 5 步 --------------------------------------------------------
    /// 断线/异常引导：跑一次自检，确认断了能报出原因。
    /// 一切正常 → done（异常引导已就绪）；查出问题 → blocked，原因 + 下一步写进状态，修好点 reconnect() 再跑一次。
    pub fn run_step5(
        &mut self,
        base_url: &str,
        token: Option<&str>,
        handle: Option<&DiagnoseHandle>,
        request: Option<&HttpFn>,
    ) -> Result<serde_json::Value, String> {
        let probe = (self.probe)();
        let probe_fn = move || probe.clone();
        let diag = diagnose(base_url, token, handle, Some(&probe_fn), request);
        if diag.get("kind").and_then(|k| k.as_str()) == Some("ok") {
            self.set_step("recovery", "done", "自检通过：断了能报出原因");
            self.save()?;
            Ok(serde_json::json!({"ok": true, "diagnosis": diag}))
        } else {
            let reason = format!(
                "{}下一步：{}",
                diag.get("reason").and_then(|v| v.as_str()).unwrap_or(""),
                diag.get("next").and_then(|v| v.as_str()).unwrap_or("")
            );
            self.set_step("recovery", "blocked", &reason);
            self.save()?;
            Ok(serde_json::json!({"ok": false, "diagnosis": diag}))
        }
    }

    /// 一键重连：把第 5 步的自检再跑一次（修好后点它）。
    pub fn reconnect(
        &mut self,
        base_url: &str,
        token: Option<&str>,
        handle: Option<&DiagnoseHandle>,
        request: Option<&HttpFn>,
    ) -> Result<serde_json::Value, String> {
        self.run_step5(base_url, token, handle, request)
    }

    // -- 第 6 步 --------------------------------------------------------
    /// 引导完成：第 1–5 步须全 done，否则拒绝，不假装完成。
    pub fn complete(&mut self) -> Result<GuideState, String> {
        let missing: Vec<&str> = ACTIONABLE
            .iter()
            .filter(|s| {
                self.state.steps.get(**s).map(|r| r.status.as_str()) != Some("done")
            })
            .copied()
            .collect();
        if !missing.is_empty() {
            return Err(format!("引导没走完，不能算完成：{} 还没走通", missing.join("、")));
        }
        self.state.completed = true;
        self.state.completed_at = Some(chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string());
        self.set_step("done", "done", "引导走完了");
        self.state.current_step = "done".to_string();
        self.save()?;
        Ok(self.state.clone())
    }

    /// 设置页“重新打开引导”：完成态清掉，从第一个没走完的步重走；全走完过就从第 1 步重走一遍。
    pub fn reopen(&mut self) -> Result<GuideState, String> {
        self.state.completed = false;
        self.state.completed_at = None;
        self.state.reopen_count += 1;
        let mut current = "tailscale";
        for step_id in ACTIONABLE {
            if self.state.steps.get(*step_id).map(|r| r.status.as_str()) != Some("done") {
                current = step_id;
                break;
            }
        }
        self.state.current_step = current.to_string();
        self.save()?;
        Ok(self.state.clone())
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
    fn step_defs_verbatim_six_steps() {
        assert_eq!(STEP_DEFS.len(), 6);
        assert_eq!(STEP_DEFS[0].title, "点一下，连接你的电脑");
        assert_eq!(STEP_DEFS[1].title, "下载、双击、打开即用");
        assert!(STEP_DEFS[1].what.contains("连接码"));
        assert!(STEP_DEFS[1].what.contains("扫码"));
        assert!(!STEP_DEFS[1].what.contains("贴令牌"));
        assert!(!STEP_DEFS[1].title.contains("贴令牌"));
        assert_eq!(STEP_DEFS[5].title, "完成");
        assert_eq!(recovery_table().len(), 7);
        assert!(recovery_guidance("no-such-kind").is_err());
    }

    /// 引导文案禁词清零：Tailscale / 内网 / 令牌不许出现在用户看得到的引导文案里
    ///（STEP_DEFS 六步 + 断线原因表 + tailscale_outcome 的未就绪文案）。
    /// 内部标识（step id "tailscale"、kind 键 "token_rotated" 等）不在此列——
    /// 它们不进界面，只在代码里。
    #[test]
    fn guide_copy_has_no_banned_words() {
        const BANNED: [&str; 3] = ["Tailscale", "内网", "令牌"];
        for def in STEP_DEFS {
            for text in [def.title, def.what, def.stuck] {
                for b in BANNED {
                    assert!(
                        !text.contains(b),
                        "第 {} 步文案含禁词 {b:?}: {text}",
                        def.id
                    );
                }
            }
        }
        for (kind, row) in recovery_table() {
            for text in [row.reason, row.next] {
                for b in BANNED {
                    assert!(
                        !text.contains(b),
                        "断线原因 {kind} 含禁词 {b:?}: {text}"
                    );
                }
            }
        }
        for status in [
            TailscaleStatus {
                installed: None,
                logged_in: None,
                checked: false,
                guidance: String::new(),
            },
            TailscaleStatus {
                installed: Some(false),
                logged_in: Some(false),
                checked: true,
                guidance: String::new(),
            },
            TailscaleStatus {
                installed: Some(true),
                logged_in: Some(false),
                checked: true,
                guidance: String::new(),
            },
        ] {
            let (_, guidance) = tailscale_outcome(&status);
            for b in BANNED {
                assert!(!guidance.contains(b), "未就绪文案含禁词 {b:?}: {guidance}");
            }
        }
    }

    #[test]
    fn step1_blocked_with_retry_guidance_when_setup_fails() {
        let dir = std::env::temp_dir().join(format!("muse-guide-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let bad_probe = || TailscaleStatus {
            installed: Some(false),
            logged_in: Some(false),
            checked: true,
            guidance: "没装".to_string(),
        };
        let mut g = Guide::with_probe(&dir, None, None, Box::new(bad_probe));
        // 第 1 步没过：不卡死，记 blocked，原因一句话、无禁词，同一个按钮“再试一次”重跑。
        let o = g.run_step1().unwrap();
        assert!(!o.ok);
        assert_eq!(g.state.steps["tailscale"].status, "blocked");
        let guidance = o.guidance.unwrap();
        assert!(guidance.contains("再试一次"));
        assert!(!guidance.contains("Tailscale"));
        assert!(!guidance.contains("内网"));
        assert!(!guidance.contains("令牌"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn guide_state_roundtrip_and_complete_gate() {
        let dir = std::env::temp_dir().join(format!("muse-guide-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut g = Guide::with_probe(&dir, None, None, Box::new(ok_probe));
        // 没走完 complete 拒绝。
        assert!(g.complete().is_err());
        // 第 1 步 ok → done。
        let o = g.run_step1().unwrap();
        assert!(o.ok);
        assert_eq!(g.state.steps["tailscale"].status, "done");
        assert_eq!(g.state.current_step, "install");
        // 状态落盘：重读还在。
        let g2 = Guide::with_probe(&dir, None, None, Box::new(ok_probe));
        assert_eq!(g2.state.steps["tailscale"].status, "done");
        assert!(!g2.state.completed);
        assert!(should_show_guide(&dir.join("installed.json")));
        // reopen：完成态清掉、计数 +1（即使没完成过也照规则走）。
        let st = g.reopen().unwrap();
        assert_eq!(st.reopen_count, 1);
        assert!(!st.completed);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn diagnose_order_tailscale_first() {
        let bad_probe = || TailscaleStatus {
            installed: Some(false),
            logged_in: Some(false),
            checked: true,
            guidance: "没装".to_string(),
        };
        let d = diagnose("http://127.0.0.1:18795", None, None, Some(&bad_probe), None);
        assert_eq!(d["kind"], "tailscale_down");
        // 服务不通 → service_down（不探 Tailscale 时）。
        let d = diagnose("http://127.0.0.1:9", None, None, None, None);
        assert_eq!(d["kind"], "service_down");
    }

    #[test]
    fn run_step3_empty_roots_blocked() {
        let dir = std::env::temp_dir().join(format!("muse-guide-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut g = Guide::with_probe(&dir, None, None, Box::new(ok_probe));
        let o = g.run_step3(Some(BTreeMap::new())).unwrap();
        assert!(!o.ok);
        assert_eq!(g.state.steps["roots"].status, "blocked");
        // 默认 demo 根：建目录 + 写 config，通过。
        let o = g.run_step3(None).unwrap();
        assert!(o.ok);
        assert_eq!(g.state.steps["roots"].status, "done");
        std::fs::remove_dir_all(dir).unwrap();
    }
}
