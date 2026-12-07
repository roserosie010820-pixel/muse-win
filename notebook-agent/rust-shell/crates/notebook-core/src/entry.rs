//! 统一入口 —— 一个入口、一个令牌、两条线（方案 §②；entry.py 的 Rust 移植，axum 0.8）。
//!
//! 绑定面（写死，不可配）：
//! - 只绑 127.0.0.1（常量 BIND_HOST；出货时 Tailscale Serve 在 127.0.0.1:18790 前终结 TLS，只走内网）。
//! - 端口：port_override（CLI --port / 环境变量 NOTEBOOK_AGENT_PORT）> config.port >
//!   profile 默认（生产 18790 / 开发 18795）。与 pin 版一致：config.rs L9 DEFAULT_PORT = 18790；
//!   profile.rs default_port()：开发态 18795，否则 18790（B1-7 已核）。
//!
//! 路由：GET /api/health（免鉴权、免白名单，只返回 {"status":"ok"}）；
//! GET /agent/v1/roots|list|read|locations/desktop；POST /agent/v1/write|mkdir|search；
//! POST /desktop/mcp（JSON-RPC 代理到子进程）；/api/* legacy 默认不启用（pin 默认行为）；
//! /agent/v1/exec 不暴露（B1-10 定稿）。
//!
//! 校验顺序（一次校验，进任何一条线之前）：1. allowlist → 2. 令牌 →
//! 3. 文件线再过 roots ACL + path_guard（pin path_guard.rs 原文）。
//!
//! 每条请求都记统一日志（audit；桌面线只留文件审计 + 子进程 21 处插桩的详细条目，
//! 入口自 B1-12 起不再记桌面线占位条目；入口只在子进程没见到的调用上记桌面线条目：
//! approval-blocked、failed 502、denied）。

use std::collections::BTreeMap;
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{ConnectInfo, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use serde_json::{json, Value};

use crate::approvals::ApprovalManager;
use crate::audit::Audit;
use crate::config::{RootEntry, DEFAULT_PORT, DEV_PORT};
use crate::path_guard;
use crate::tiers::{approval_target, classify_desktop_tool};
use crate::token::{self, TokenStore};

pub const BIND_HOST: &str = "127.0.0.1";

// ---------------------------------------------------------------------------
// 白名单（只认 IP / CIDR；主机名 / 乱写 / 空串非法；0.0.0.0/0 拒绝；空表拒绝）
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct IpNet {
    addr: IpAddr,
    prefix: u8,
}

impl IpNet {
    pub fn parse(raw: &str) -> Result<Self, String> {
        let s = raw.trim();
        let (addr_s, prefix_s) = match s.split_once('/') {
            Some((a, p)) => (a, Some(p)),
            None => (s, None),
        };
        let addr: IpAddr = addr_s.parse().map_err(|_| format!("{raw}（只接受 IP / CIDR 格式）"))?;
        let max_prefix = match addr {
            IpAddr::V4(_) => 32,
            IpAddr::V6(_) => 128,
        };
        let prefix: u8 = match prefix_s {
            Some(p) => p
                .parse()
                .map_err(|_| format!("{raw}（只接受 IP / CIDR 格式）"))?,
            None => max_prefix,
        };
        if prefix > max_prefix {
            return Err(format!("{raw}（只接受 IP / CIDR 格式）"));
        }
        if addr == IpAddr::V4(std::net::Ipv4Addr::UNSPECIFIED) && prefix == 0 {
            return Err(format!("{raw}（不允许放 0.0.0.0/0）"));
        }
        Ok(Self {
            addr: network_addr(addr, prefix),
            prefix,
        })
    }

    pub fn contains(&self, ip: &IpAddr) -> bool {
        network_addr(*ip, self.prefix) == self.addr
    }
}

fn network_addr(addr: IpAddr, prefix: u8) -> IpAddr {
    match addr {
        IpAddr::V4(v4) => {
            let bits = u32::from(v4);
            let mask: u32 = if prefix == 0 {
                0
            } else {
                u32::MAX << (32 - prefix)
            };
            IpAddr::V4(std::net::Ipv4Addr::from(bits & mask))
        }
        IpAddr::V6(v6) => {
            let bits = u128::from(v6);
            let mask: u128 = if prefix == 0 {
                0
            } else {
                u128::MAX << (128 - prefix)
            };
            IpAddr::V6(std::net::Ipv6Addr::from(bits & mask))
        }
    }
}

pub fn validate_allowlist(entries: &[String]) -> Result<Vec<IpNet>, String> {
    if entries.is_empty() {
        return Err("allowlist 为空：至少须放一条（默认 127.0.0.1/32）".to_string());
    }
    let mut parsed = Vec::new();
    let mut bad: Vec<String> = Vec::new();
    for raw in entries {
        match IpNet::parse(raw) {
            Ok(net) => parsed.push(net),
            Err(e) => bad.push(e),
        }
    }
    if !bad.is_empty() {
        return Err(format!(
            "allowlist 格式非法，拒绝启动：{}（只接受 IP / CIDR 格式）",
            bad.join("；")
        ));
    }
    Ok(parsed)
}

pub fn validate_roots(roots: &BTreeMap<String, RootEntry>) -> Result<(), String> {
    let mut bad: Vec<String> = Vec::new();
    for (alias, entry) in roots {
        if entry.path.as_os_str().is_empty() || !entry.path.is_dir() {
            bad.push(format!("{alias}={}（不存在或不是目录）", entry.path.display()));
        }
    }
    if !bad.is_empty() {
        return Err(format!(
            "授权目录不存在或不是真实目录，拒绝启动：{}",
            bad.join("；")
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// 入口状态
// ---------------------------------------------------------------------------

pub struct EntryState {
    pub token_store: Option<Arc<TokenStore>>,
    pub fixed_token: Option<String>,
    pub port: u16,
    pub child_port: u16,
    pub roots: BTreeMap<String, RootEntry>,
    pub allowlist: Vec<IpNet>,
    pub log: Arc<Audit>,
    pub client_name: String,
    pub approvals: Arc<ApprovalManager>,
    pub http: reqwest::Client,
}

impl EntryState {
    /// 构造时即做硬性校验（方案 §③）：白名单格式非法、授权目录不存在或不是真实目录、
    /// 令牌形状非法，一律抛错拒绝启动，不降级。错误消息即托盘小窗要报的原因。
    pub fn new(
        token: Option<String>,
        token_store: Option<Arc<TokenStore>>,
        port: u16,
        child_port: u16,
        roots: BTreeMap<String, RootEntry>,
        allowlist: Vec<String>,
        log: Arc<Audit>,
        client_name: &str,
    ) -> Result<Self, String> {
        let current = token_store
            .as_ref()
            .and_then(|s| s.current())
            .or(token.clone());
        if let Some(t) = &current {
            if !token::is_valid_shape(t) {
                return Err("token has invalid shape, refusing to start".to_string());
            }
        }
        validate_roots(&roots)?;
        let allowlist = validate_allowlist(&allowlist)?;
        crate::ensure_tls_provider();
        let http = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(30))
            .build()
            .map_err(|e| e.to_string())?;
        Ok(Self {
            token_store,
            fixed_token: token,
            port,
            child_port,
            roots,
            allowlist,
            log,
            client_name: client_name.to_string(),
            approvals: Arc::new(ApprovalManager::new()),
            http,
        })
    }

    /// 当前有效令牌：接 TokenStore 时每次现取（轮换/吊销立即生效），否则返回构造时传入的令牌。
    pub fn current_token(&self) -> Option<String> {
        if let Some(store) = &self.token_store {
            return store.current();
        }
        self.fixed_token.clone()
    }

    fn roots_map(&self) -> BTreeMap<String, PathBuf> {
        self.roots
            .iter()
            .map(|(k, v)| (k.clone(), v.path.clone()))
            .collect()
    }

    fn audit_file(
        &self,
        method: &str,
        endpoint: &str,
        authed: bool,
        code: u16,
        root: Option<&str>,
        path: Option<&str>,
        bytes: Option<u64>,
    ) {
        self.log.record_file(
            &self.client_name,
            method,
            endpoint,
            authed,
            root,
            path,
            code,
            bytes,
        );
    }
}

/// 端口取值：override > config.port > profile 默认（pin 行为；config::resolve_port 同款）。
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

// ---------------------------------------------------------------------------
// 路由
// ---------------------------------------------------------------------------

pub fn router(state: Arc<EntryState>) -> Router {
    Router::new()
        .route("/api/health", get(health))
        .route("/agent/v1/roots", get(handle_roots))
        .route("/agent/v1/list", get(handle_list))
        .route("/agent/v1/read", get(handle_read))
        .route("/agent/v1/write", post(handle_write))
        .route("/agent/v1/mkdir", post(handle_mkdir))
        .route("/agent/v1/search", post(handle_search))
        .route("/agent/v1/locations/desktop", get(handle_desktop_location))
        .route("/desktop/mcp", post(handle_desktop_proxy))
        .fallback(fallback)
        .with_state(state)
}

fn json_body(status: StatusCode, value: Value) -> Response {
    (status, axum::Json(value)).into_response()
}

fn err_json(status: StatusCode, message: &str) -> Response {
    json_body(status, json!({"error": message}))
}

/// 入口两道门：allowlist → 令牌。返回 Some(Response) 表示已拒绝（已发送），None 表示通过。
fn require_entry(
    state: &EntryState,
    peer: &SocketAddr,
    method: &str,
    endpoint: &str,
    headers: &HeaderMap,
) -> Option<Response> {
    let peer_ip = peer.ip();
    if !state.allowlist.iter().any(|n| n.contains(&peer_ip)) {
        let resp = err_json(StatusCode::FORBIDDEN, "Forbidden: client not in allowlist");
        state.audit_file(method, endpoint, false, 403, None, None, None);
        return Some(resp);
    }
    let Some(current) = state.current_token() else {
        // 令牌已吊销：任何鉴权调用一律 401。
        let resp = err_json(StatusCode::UNAUTHORIZED, "unauthorized");
        state.audit_file(method, endpoint, false, 401, None, None, None);
        return Some(resp);
    };
    let header = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok());
    if !token::check_auth_header(header, &current) {
        let resp = err_json(StatusCode::UNAUTHORIZED, "unauthorized");
        state.audit_file(method, endpoint, false, 401, None, None, None);
        return Some(resp);
    }
    None
}

async fn health() -> Response {
    // 免鉴权、免白名单；只返回“服务在”，不返回任何数据。
    json_body(StatusCode::OK, json!({"status": "ok"}))
}

async fn fallback(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    req: axum::extract::Request,
) -> Response {
    let method = req.method().to_string();
    let path = req.uri().path().to_string();
    if let Some(resp) = require_entry(&state, &peer, &method, &path, &headers) {
        return resp;
    }
    state.audit_file(&method, &path, true, 404, None, None, None);
    err_json(StatusCode::NOT_FOUND, "not found")
}

fn root_entry<'a>(
    state: &'a EntryState,
    alias: &str,
    operation: &str,
) -> Result<&'a RootEntry, (StatusCode, String)> {
    let entry = state
        .roots
        .get(alias)
        .ok_or((StatusCode::NOT_FOUND, "unknown root".to_string()))?;
    let allowed = if operation == "read" {
        entry.read
    } else {
        entry.write
    };
    if !allowed {
        return Err((
            StatusCode::FORBIDDEN,
            format!("root {alias} does not allow {operation}"),
        ));
    }
    Ok(entry)
}

async fn handle_roots(State(state): State<Arc<EntryState>>, ConnectInfo(peer): ConnectInfo<SocketAddr>, headers: HeaderMap) -> Response {
    if let Some(resp) = require_entry(&state, &peer, "GET", "/agent/v1/roots", &headers) {
        return resp;
    }
    let mut roots = serde_json::Map::new();
    for op in ["search", "read", "write"] {
        let mut aliases: Vec<String> = state
            .roots
            .iter()
            .filter(|(_, e)| match op {
                "search" => e.search, // 显式授予才进列表（pin legacy 的 search 是 Off；Python 同款）
                "read" => e.read,
                _ => e.write,
            })
            .map(|(a, _)| a.clone())
            .collect();
        aliases.sort();
        roots.insert(op.to_string(), json!(aliases));
    }
    state.audit_file("GET", "/agent/v1/roots", true, 200, None, None, None);
    json_body(StatusCode::OK, json!({"version": "1", "roots": roots}))
}

async fn handle_list(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<BTreeMap<String, String>>,
) -> Response {
    let endpoint = "/agent/v1/list";
    if let Some(resp) = require_entry(&state, &peer, "GET", endpoint, &headers) {
        return resp;
    }
    let alias = q.get("root").cloned().unwrap_or_default();
    let rel = q.get("path").cloned().unwrap_or_default();
    let entry = match root_entry(&state, &alias, "read") {
        Ok(e) => e,
        Err((code, msg)) => {
            state.audit_file("GET", endpoint, true, code.as_u16(), Some(&alias), Some(&rel), None);
            return err_json(code, &msg);
        }
    };
    let target = match path_guard::resolve(&state.roots_map(), &alias, &rel) {
        Ok(r) => r.path,
        Err(e) => {
            state.audit_file("GET", endpoint, true, 403, Some(&alias), Some(&rel), None);
            return err_json(StatusCode::FORBIDDEN, e);
        }
    };
    if !target.is_dir() {
        state.audit_file("GET", endpoint, true, 404, Some(&alias), Some(&rel), None);
        return err_json(StatusCode::NOT_FOUND, "not a directory");
    }
    let _ = entry;
    let mut items: Vec<Value> = Vec::new();
    let mut names: Vec<String> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(&target) {
        for e in rd.flatten() {
            names.push(e.file_name().to_string_lossy().to_string());
        }
    }
    names.sort();
    for name in names {
        let full = target.join(&name);
        let md = std::fs::metadata(&full);
        items.push(json!({
            "name": name,
            "type": if full.is_dir() { "dir" } else { "file" },
            "size": md.map(|m| m.len()).unwrap_or(0),
        }));
    }
    state.audit_file("GET", endpoint, true, 200, Some(&alias), Some(&rel), None);
    json_body(StatusCode::OK, json!({"root": alias, "path": rel, "items": items}))
}

fn content_type_for(path: &std::path::Path) -> &'static str {
    match path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .as_deref()
    {
        Some("png") => "image/png",
        Some("jpg") | Some("jpeg") => "image/jpeg",
        Some("webp") => "image/webp",
        Some("gif") => "image/gif",
        Some("bmp") => "image/bmp",
        Some("svg") => "image/svg+xml",
        Some("pdf") => "application/pdf",
        Some("txt") | Some("md") | Some("log") => "text/plain; charset=utf-8",
        Some("json") => "application/json; charset=utf-8",
        Some("jsonl") => "application/json; charset=utf-8",
        Some("csv") => "text/csv; charset=utf-8",
        Some("zip") => "application/zip",
        _ => "application/octet-stream",
    }
}

async fn handle_read(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(q): Query<BTreeMap<String, String>>,
) -> Response {
    let endpoint = "/agent/v1/read";
    if let Some(resp) = require_entry(&state, &peer, "GET", endpoint, &headers) {
        return resp;
    }
    let alias = q.get("root").cloned().unwrap_or_default();
    let rel = q.get("path").cloned().unwrap_or_default();
    let entry = match root_entry(&state, &alias, "read") {
        Ok(e) => e,
        Err((code, msg)) => {
            state.audit_file("GET", endpoint, true, code.as_u16(), Some(&alias), Some(&rel), None);
            return err_json(code, &msg);
        }
    };
    let _ = entry;
    let target = match path_guard::resolve(&state.roots_map(), &alias, &rel) {
        Ok(r) => r.path,
        Err(e) => {
            state.audit_file("GET", endpoint, true, 403, Some(&alias), Some(&rel), None);
            return err_json(StatusCode::FORBIDDEN, e);
        }
    };
    if !target.is_file() {
        state.audit_file("GET", endpoint, true, 404, Some(&alias), Some(&rel), None);
        return err_json(StatusCode::NOT_FOUND, "not a file");
    }
    let data = match std::fs::read(&target) {
        Ok(d) => d,
        Err(e) => {
            state.audit_file("GET", endpoint, true, 500, Some(&alias), Some(&rel), None);
            return err_json(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string());
        }
    };
    let md = std::fs::metadata(&target).ok();
    let etag = match &md {
        Some(m) => {
            let mtime = m
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            format!("{}-{mtime}", m.len())
        }
        None => format!("{}-0", data.len()),
    };
    let nbytes = data.len() as u64;
    let raw = q
        .get("raw")
        .map(|v| matches!(v.as_str(), "1" | "true" | "True" | "TRUE"))
        .unwrap_or(false);
    let is_text = std::str::from_utf8(&data).is_ok();
    state.audit_file("GET", endpoint, true, 200, Some(&alias), Some(&rel), Some(nbytes));
    if raw || !is_text {
        let ctype = content_type_for(&target);
        Response::builder()
            .status(StatusCode::OK)
            .header("Content-Type", ctype)
            .header("Content-Length", data.len().to_string())
            .header("X-File-Etag", etag)
            .body(axum::body::Body::from(data))
            .unwrap()
    } else {
        let content = String::from_utf8_lossy(&data).to_string();
        json_body(
            StatusCode::OK,
            json!({"root": alias, "path": rel, "content": content, "etag": etag}),
        )
    }
}

fn parse_json_body(raw: &[u8]) -> Value {
    serde_json::from_slice(raw).unwrap_or(Value::Object(Default::default()))
}

async fn handle_write(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let endpoint = "/agent/v1/write";
    if let Some(resp) = require_entry(&state, &peer, "POST", endpoint, &headers) {
        return resp;
    }
    let parsed = parse_json_body(&body);
    let alias = parsed.get("root").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let rel = parsed.get("path").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let entry = match root_entry(&state, &alias, "write") {
        Ok(e) => e,
        Err((code, msg)) => {
            state.audit_file("POST", endpoint, true, code.as_u16(), Some(&alias), Some(&rel), None);
            return err_json(code, &msg);
        }
    };
    let target = match path_guard::resolve(&state.roots_map(), &alias, &rel) {
        Ok(r) => r.path,
        Err(e) => {
            state.audit_file("POST", endpoint, true, 403, Some(&alias), Some(&rel), None);
            return err_json(StatusCode::FORBIDDEN, e);
        }
    };
    let Some(content) = parsed.get("content") else {
        state.audit_file("POST", endpoint, true, 400, Some(&alias), Some(&rel), None);
        return err_json(StatusCode::BAD_REQUEST, "content is required");
    };
    let data: Vec<u8> = match content {
        Value::String(s) => s.as_bytes().to_vec(),
        Value::Array(arr) => arr
            .iter()
            .filter_map(|v| v.as_u64().map(|n| n as u8))
            .collect(),
        _ => content.to_string().into_bytes(),
    };
    let _ = entry;
    if let Some(parent) = target.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if let Err(e) = std::fs::write(&target, &data) {
        state.audit_file("POST", endpoint, true, 500, Some(&alias), Some(&rel), None);
        return err_json(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string());
    }
    let nbytes = data.len() as u64;
    state.audit_file("POST", endpoint, true, 200, Some(&alias), Some(&rel), Some(nbytes));
    json_body(StatusCode::OK, json!({"root": alias, "path": rel, "bytes": nbytes}))
}

async fn handle_mkdir(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let endpoint = "/agent/v1/mkdir";
    if let Some(resp) = require_entry(&state, &peer, "POST", endpoint, &headers) {
        return resp;
    }
    let parsed = parse_json_body(&body);
    let alias = parsed.get("root").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let rel = parsed.get("path").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let entry = match root_entry(&state, &alias, "write") {
        Ok(e) => e,
        Err((code, msg)) => {
            state.audit_file("POST", endpoint, true, code.as_u16(), Some(&alias), Some(&rel), None);
            return err_json(code, &msg);
        }
    };
    let _ = entry;
    let target = match path_guard::resolve(&state.roots_map(), &alias, &rel) {
        Ok(r) => r.path,
        Err(e) => {
            state.audit_file("POST", endpoint, true, 403, Some(&alias), Some(&rel), None);
            return err_json(StatusCode::FORBIDDEN, e);
        }
    };
    if let Err(e) = std::fs::create_dir_all(&target) {
        state.audit_file("POST", endpoint, true, 500, Some(&alias), Some(&rel), None);
        return err_json(StatusCode::INTERNAL_SERVER_ERROR, &e.to_string());
    }
    state.audit_file("POST", endpoint, true, 200, Some(&alias), Some(&rel), None);
    json_body(StatusCode::OK, json!({"root": alias, "path": rel}))
}

fn search_walk(dir: &std::path::Path, needle: &str, root: &std::path::Path, out: &mut Vec<Value>, alias: &str) {
    let Ok(rd) = std::fs::read_dir(dir) else {
        return;
    };
    for e in rd.flatten() {
        let p = e.path();
        if p.is_dir() {
            search_walk(&p, needle, root, out, alias);
        } else if let Some(name) = p.file_name().and_then(|n| n.to_str()) {
            if name.to_lowercase().contains(needle) {
                if let Ok(rel) = p.strip_prefix(root) {
                    out.push(json!({
                        "root": alias,
                        "path": rel.to_string_lossy().replace('\\', "/"),
                    }));
                }
            }
        }
    }
}

async fn handle_search(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let endpoint = "/agent/v1/search";
    if let Some(resp) = require_entry(&state, &peer, "POST", endpoint, &headers) {
        return resp;
    }
    let parsed = parse_json_body(&body);
    let alias = parsed.get("root").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let query = parsed.get("query").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let entry = match root_entry(&state, &alias, "read") {
        Ok(e) => e,
        Err((code, msg)) => {
            state.audit_file("POST", endpoint, true, code.as_u16(), Some(&alias), None, None);
            return err_json(code, &msg);
        }
    };
    let mut hits: Vec<Value> = Vec::new();
    let needle = query.to_lowercase();
    search_walk(&entry.path, &needle, &entry.path, &mut hits, &alias);
    state.audit_file("POST", endpoint, true, 200, Some(&alias), None, None);
    json_body(StatusCode::OK, json!({"root": alias, "query": query, "hits": hits}))
}

async fn handle_desktop_location(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
) -> Response {
    let endpoint = "/agent/v1/locations/desktop";
    if let Some(resp) = require_entry(&state, &peer, "GET", endpoint, &headers) {
        return resp;
    }
    // pin agent_desktop 返回 {"root": <alias>, "path": ""} 形状。
    let alias = state.roots.keys().next().cloned().unwrap_or_else(|| "desktop".to_string());
    state.audit_file("GET", endpoint, true, 200, None, None, None);
    json_body(StatusCode::OK, json!({"root": alias, "path": ""}))
}

// ---------------------------------------------------------------------------
// 桌面线：JSON-RPC 代理到子进程
// ---------------------------------------------------------------------------

async fn handle_desktop_proxy(
    State(state): State<Arc<EntryState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let endpoint = "/desktop/mcp";
    if let Some(resp) = require_entry(&state, &peer, "POST", endpoint, &headers) {
        return resp;
    }
    let mut req: Value = match serde_json::from_slice(&body) {
        Ok(v) => v,
        Err(_) => {
            state.audit_file("POST", endpoint, true, 400, None, None, None);
            return err_json(StatusCode::BAD_REQUEST, "bad json");
        }
    };
    let mut tool = String::new();
    let mut tier: Option<u8> = None;
    if req.get("method").and_then(|m| m.as_str()) == Some("tools/call") {
        let params = req.get("params").cloned().unwrap_or(Value::Null);
        tool = params
            .get("name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let args = params.get("arguments").cloned();
        // 三级分级门（方案 §③）：先定级，再决定放行还是要审批。
        // initialize / tools/list 是只读探针，不进此门。
        tier = classify_desktop_tool(&tool, args.as_ref());
        if tier.is_none() {
            // 未知工具或未知 mode：无法定级，拒绝转发，不猜、不放行。
            // tier=None 显性传（B1-11 §六-2）：条目里无 tier 键 = 无法定级。
            let msg = format!("unknown tool or mode: {tool}");
            state.log.record_desktop(
                &state.client_name,
                &tool,
                Some(crate::desktop::normalize_target(&tool, args.as_ref())),
                None,
                "denied",
                403,
                None,
                None,
                Some(msg.clone()),
                None,
            );
            state.audit_file("POST", endpoint, true, 403, None, None, None);
            return err_json(StatusCode::FORBIDDEN, &msg);
        }
        if tier == Some(3) {
            // 三级破坏性：默认关，每次执行须本地审批。
            let mut params_obj = params.clone();
            let approval_id = params_obj
                .as_object_mut()
                .and_then(|o| o.remove("_approval_id"))
                .and_then(|v| v.as_str().map(str::to_string));
            let target = approval_target(&tool, args.as_ref());
            let approved = match &approval_id {
                Some(id) => state.approvals.consume(id, &tool, &target),
                None => false,
            };
            if !approved {
                let pid = state.approvals.request(&tool, &target, 3, &state.client_name);
                state.log.record_desktop(
                    &state.client_name,
                    &tool,
                    Some(target.clone()),
                    Some(3),
                    "approval-blocked",
                    403,
                    Some(pid.clone()),
                    None,
                    None,
                    None,
                );
                state.audit_file("POST", endpoint, true, 403, None, None, None);
                return json_body(
                    StatusCode::FORBIDDEN,
                    json!({"error": "approval required", "approval_id": pid, "tool": tool, "tier": 3, "target": target}),
                );
            }
            // 批准已消耗：重序列化（_approval_id 已剥掉）再转发。
            // 审批 id 随转发带给子进程（B1-11 §六-1）：params 里的 _audit_approval_id
            // 只供子进程写日志用（记进详细条目的 approval 字段），子进程不凭它再判一次。
            if let Some(obj) = params_obj.as_object_mut() {
                obj.insert(
                    "_audit_approval_id".to_string(),
                    Value::String(approval_id.unwrap()),
                );
            }
            if let Some(obj) = req.as_object_mut() {
                obj.insert("params".to_string(), params_obj);
            }
        }
    }
    let forward: Vec<u8> = if req.get("method").and_then(|m| m.as_str()) == Some("tools/call")
        && tier == Some(3)
        && req.get("params").is_some()
    {
        serde_json::to_vec(&req).unwrap_or_else(|_| body.to_vec())
    } else {
        body.to_vec()
    };
    let child_url = format!("http://127.0.0.1:{}/mcp/", state.child_port);
    // 连不上子进程时有界重试（3 次、间隔 0.5 秒）：子进程正由监管器重启的窗口期是正常情况，
    // 不应立刻 502；3 次仍不通才 502。只重试连接类错误，不重试子进程已返回的 HTTP 错误。
    let mut payload: Option<(StatusCode, Vec<u8>, Option<String>)> = None;
    let mut last_error: Option<String> = None;
    let child_token = state.current_token().unwrap_or_default();
    for _attempt in 0..3 {
        match state
            .http
            .post(&child_url)
            .header("Content-Type", "application/json")
            .header("Authorization", format!("Bearer {child_token}"))
            .body(forward.clone())
            .send()
            .await
        {
            Ok(resp) => {
                let status = resp.status();
                let ctype = resp
                    .headers()
                    .get("content-type")
                    .and_then(|v| v.to_str().ok())
                    .map(str::to_string);
                let bytes = resp.bytes().await.unwrap_or_default().to_vec();
                payload = Some((status, bytes, ctype));
                break;
            }
            Err(e) => {
                last_error = Some(e.to_string());
                tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            }
        }
    }
    let Some((code, bytes, ctype)) = payload else {
        let msg = format!("desktop child unreachable: {}", last_error.unwrap_or_default());
        state.log.record_desktop(
            &state.client_name,
            &tool,
            Some(crate::desktop::normalize_target(&tool, None)),
            tier,
            "failed",
            502,
            None,
            None,
            Some(msg.clone()),
            None,
        );
        state.audit_file("POST", endpoint, true, 502, None, None, None);
        return err_json(StatusCode::BAD_GATEWAY, &msg);
    };
    // B1-12（B1-11 §七）：入口不再记桌面线占位条目——同一操作只留文件审计 +
    // 子进程的详细条目，不重复记。子进程在 JSON-RPC 体里返回 error 时 HTTP 仍是 200，
    // 入口原样转发、不记桌面线条目。
    state.audit_file("POST", endpoint, true, code.as_u16(), None, None, None);
    let mut builder = Response::builder().status(code);
    if let Some(ct) = ctype {
        builder = builder.header("Content-Type", ct);
    }
    builder
        .header("Content-Length", bytes.len().to_string())
        .body(axum::body::Body::from(bytes))
        .unwrap()
}

// ---------------------------------------------------------------------------
// 服务器（只绑 loopback）
// ---------------------------------------------------------------------------

pub struct EntryServer {
    bound: SocketAddr,
    shutdown_tx: Option<tokio::sync::oneshot::Sender<()>>,
    handle: Option<tokio::task::JoinHandle<std::io::Result<()>>>,
}

impl EntryServer {
    pub async fn bind(state: Arc<EntryState>) -> std::io::Result<Self> {
        let listener =
            tokio::net::TcpListener::bind((BIND_HOST, state.port)).await?;
        let bound = listener.local_addr()?;
        let (shutdown_tx, shutdown_rx) = tokio::sync::oneshot::channel::<()>();
        let router = router(state.clone());
        let serve = axum::serve(
            listener,
            router.into_make_service_with_connect_info::<SocketAddr>(),
        )
        .with_graceful_shutdown(async move {
            let _ = shutdown_rx.await;
        });
        let handle = tokio::spawn(async move {
            serve.await.map_err(std::io::Error::other)
        });
        Ok(Self {
            bound,
            shutdown_tx: Some(shutdown_tx),
            handle: Some(handle),
        })
    }

    pub fn port(&self) -> u16 {
        self.bound.port()
    }

    pub fn bind_host(&self) -> String {
        self.bound.ip().to_string()
    }

    pub async fn stop(&mut self) {
        if let Some(tx) = self.shutdown_tx.take() {
            let _ = tx.send(());
        }
        if let Some(h) = self.handle.take() {
            let _ = tokio::time::timeout(std::time::Duration::from_secs(5), h).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allowlist_rules() {
        assert!(validate_allowlist(&["127.0.0.1/32".to_string()]).is_ok());
        assert!(validate_allowlist(&["10.0.0.0/8".to_string()]).is_ok());
        assert!(validate_allowlist(&["::1".to_string()]).is_ok());
        assert!(validate_allowlist(&[]).is_err());
        assert!(validate_allowlist(&["localhost".to_string()]).is_err());
        assert!(validate_allowlist(&["0.0.0.0/0".to_string()]).is_err());
        assert!(validate_allowlist(&["".to_string()]).is_err());
        let nets = validate_allowlist(&["127.0.0.1/32".to_string()]).unwrap();
        assert!(nets[0].contains(&"127.0.0.1".parse().unwrap()));
        assert!(!nets[0].contains(&"127.0.0.2".parse().unwrap()));
        let nets = validate_allowlist(&["10.0.0.0/8".to_string()]).unwrap();
        assert!(nets[0].contains(&"10.1.2.3".parse().unwrap()));
        assert!(!nets[0].contains(&"11.0.0.1".parse().unwrap()));
    }

    #[test]
    fn roots_must_exist() {
        let dir = std::env::temp_dir().join(format!("muse-roots-{}", crate::token::generate()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut roots = BTreeMap::new();
        roots.insert(
            "demo".to_string(),
            RootEntry {
                path: dir.clone(),
                search: false,
                read: true,
                write: true,
            },
        );
        assert!(validate_roots(&roots).is_ok());
        roots.insert(
            "gone".to_string(),
            RootEntry {
                path: dir.join("no-such-dir"),
                search: false,
                read: true,
                write: true,
            },
        );
        assert!(validate_roots(&roots).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
