//! 端到端：真实入口（Rust/axum）+ Python stub 子进程，跑 B1-11 §四的验收四操作。
//!
//! 1. 读文件 2. 写文件 3. 点击（Click label=1）4. 被拒的三级操作（PowerShell 无审批 → 403，
//!    本地批了重发 → 200）。另验：health 免鉴权、roots 回包、path_guard 拦 `../`、
//!    /agent/v1/exec 不暴露、未知工具 403、统一日志里无令牌原文。
//!
//! 沙箱 Linux 跑通；Windows 出货形态（windows-mcp.exe 真实子进程）在 B2 真机上验。

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;

use notebook_core::audit::Audit;
use notebook_core::config::RootEntry;
use notebook_core::entry::{EntryServer, EntryState};
use notebook_core::supervisor::Supervisor;
use notebook_core::token::TokenStore;

fn free_port() -> u16 {
    std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn pyroot() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/home/hatch".to_string());
    PathBuf::from(home).join("workspace").join("notebook-agent")
}

async fn wait_stub_up(url: &str, token: &str) {
    let client = reqwest::Client::new();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(15);
    while std::time::Instant::now() < deadline {
        let r = client
            .post(url)
            .header("Authorization", format!("Bearer {token}"))
            .json(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}))
            .send()
            .await;
        if let Ok(resp) = r {
            if resp.status().is_success() {
                return;
            }
        }
        tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    }
    panic!("stub child did not come up at {url}");
}

#[tokio::test]
async fn e2e_four_ops_in_order() {
    // reqwest 只开 rustls-no-provider：先装 ring provider 再建 Client（pin 同款）。
    notebook_core::ensure_tls_provider();
    let dir = std::env::temp_dir().join(format!("muse-e2e-{}", notebook_core::token::generate()));
    let demo = dir.join("roots").join("demo");
    std::fs::create_dir_all(&demo).unwrap();
    std::fs::write(demo.join("hello.txt"), "hello world\n").unwrap();

    // 令牌先生成（stub 启动时要读 token 文件）。
    let token_file = dir.join("token");
    let store = Arc::new(TokenStore::new(&token_file).unwrap());
    let token = store.ensure().unwrap();
    let log_path = dir.join("audit.log");
    let (log, _rx) = Audit::new(log_path.clone(), 10 * 1024 * 1024, 5);
    let log = Arc::new(log);
    log.protect_secret(&token);

    // 起 stub 子进程（监管器接管；stub 只在开发/测试放行，见 service::stub_allowed）。
    unsafe { std::env::set_var("NOTEBOOK_AGENT_ALLOW_STUB", "1"); }
    let child_port = free_port();
    let (cmd, env) = notebook_core::service::build_child_command(
        None,
        child_port,
        &token,
        &token_file,
        "python3",
        Some(&pyroot().to_string_lossy()),
    )
    .expect("开发/测试已放行 stub，build_child_command 不应返回 None");
    let mut cmd = cmd;
    cmd.push("--audit-log".to_string());
    cmd.push(log_path.to_string_lossy().to_string());
    let supervisor = Arc::new(Supervisor::new(cmd, env, None));
    supervisor.start().await;
    wait_stub_up(
        &format!("http://127.0.0.1:{child_port}/mcp/"),
        &token,
    )
    .await;

    // 起统一入口（端口 0 → 系统分配，读实际端口）。
    let mut roots = BTreeMap::new();
    roots.insert(
        "demo".to_string(),
        RootEntry {
            path: demo.clone(),
            search: false,
            read: true,
            write: true,
        },
    );
    let state = Arc::new(
        EntryState::new(
            Some(token.clone()),
            Some(store.clone()),
            0,
            child_port,
            roots,
            vec!["127.0.0.1/32".to_string()],
            log.clone(),
            "muse",
        )
        .unwrap(),
    );
    let mut server = EntryServer::bind(state.clone()).await.unwrap();
    let port = server.port();
    assert_eq!(server.bind_host(), "127.0.0.1");
    let base = format!("http://127.0.0.1:{port}");
    let client = reqwest::Client::new();
    let auth = |r: reqwest::RequestBuilder| r.header("Authorization", format!("Bearer {token}"));

    // health 免鉴权。
    let r = client.get(format!("{base}/api/health")).send().await.unwrap();
    assert_eq!(r.status(), 200);
    assert_eq!(r.json::<serde_json::Value>().await.unwrap()["status"], "ok");

    // 无令牌 → 401。
    let r = client.get(format!("{base}/agent/v1/roots")).send().await.unwrap();
    assert_eq!(r.status(), 401);

    // roots 回包：version 1；search 显式授予才进列表（默认空，与 pin legacy 一致）。
    let r = auth(client.get(format!("{base}/agent/v1/roots"))).send().await.unwrap();
    assert_eq!(r.status(), 200);
    let v: serde_json::Value = r.json().await.unwrap();
    assert_eq!(v["version"], "1");
    assert_eq!(v["roots"]["read"], serde_json::json!(["demo"]));
    assert_eq!(v["roots"]["search"], serde_json::json!([]));

    // ① 读文件。
    let r = auth(client.get(format!("{base}/agent/v1/read?root=demo&path=hello.txt")))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 200);
    let v: serde_json::Value = r.json().await.unwrap();
    assert_eq!(v["content"], "hello world\n");

    // ② 写文件。
    let r = auth(client.post(format!("{base}/agent/v1/write")))
        .json(&serde_json::json!({"root": "demo", "path": "note.txt", "content": "note"}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 200);
    assert_eq!(
        std::fs::read_to_string(demo.join("note.txt")).unwrap(),
        "note"
    );

    // path_guard：`../` 逃出根 → 403。
    let r = auth(client.get(format!("{base}/agent/v1/read?root=demo&path=../outside.txt")))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 403);

    // /agent/v1/exec 不暴露 → 404。
    let r = auth(client.post(format!("{base}/agent/v1/exec")))
        .json(&serde_json::json!({}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 404);

    // ③ 点击（Click label=1，tier2）：子进程返回 result。
    let r = auth(client.post(format!("{base}/desktop/mcp")))
        .json(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "Click", "arguments": {"label": 1, "button": "left", "clicks": 1}}}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 200);
    let v: serde_json::Value = r.json().await.unwrap();
    assert!(v.get("result").is_some(), "Click 应有 result：{v}");

    // 未知工具 → 403 denied。
    let r = auth(client.post(format!("{base}/desktop/mcp")))
        .json(&serde_json::json!({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "NoSuchTool", "arguments": {}}}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 403);

    // ④ 被拒的三级操作：PowerShell 无审批 → 403 approval required。
    let r = auth(client.post(format!("{base}/desktop/mcp")))
        .json(&serde_json::json!({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "PowerShell", "arguments": {"command": "Get-Process"}}}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 403);
    let v: serde_json::Value = r.json().await.unwrap();
    assert_eq!(v["error"], "approval required");
    let approval_id = v["approval_id"].as_str().unwrap().to_string();

    // 本地批了重发 → 200，子进程执行。
    // _approval_id 放 params 顶层（与 Python entry.py / test_b1_11.py:281 一致，
    // 不是 arguments 里——入口只从 params 顶层剥）。
    assert!(state.approvals.approve(&approval_id, "local-user"));
    let r = auth(client.post(format!("{base}/desktop/mcp")))
        .json(&serde_json::json!({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "PowerShell", "arguments": {"command": "Get-Process"}, "_approval_id": approval_id}}))
        .send()
        .await
        .unwrap();
    assert_eq!(r.status(), 200);
    let v: serde_json::Value = r.json().await.unwrap();
    assert!(v.get("result").is_some(), "批了的 PowerShell 应有 result：{v}");

    // 统一日志：文件条目 + approval-blocked 条目 + 子进程 Click 详细条目；令牌原文绝不进日志。
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let text = std::fs::read_to_string(&log_path).unwrap();
    assert!(!text.contains(&token), "日志里绝不能有令牌原文");
    let rows: Vec<serde_json::Value> = text
        .lines()
        .filter_map(|l| serde_json::from_str(l).ok())
        .collect();
    assert!(rows.iter().any(|r| r["kind"] == "file" && r["endpoint"] == "/agent/v1/read"));
    assert!(rows.iter().any(|r| r["kind"] == "file" && r["endpoint"] == "/agent/v1/write"));
    assert!(rows.iter().any(|r| r["kind"] == "desktop"
        && r["tool"] == "PowerShell"
        && r["result"] == "approval-blocked"));
    let click = rows
        .iter()
        .find(|r| r["kind"] == "desktop" && r["tool"] == "Click")
        .expect("子进程 Click 详细条目应在日志里");
    assert_eq!(click["tier"], 2);
    assert!(click.get("duration_ms").is_some());
    assert_eq!(
        click["target"], "Click label=1 button=left clicks=1",
        "目标归一化须与 B1-11 §四第 3 条一字相同"
    );

    server.stop().await;
    supervisor.stop().await;
    std::fs::remove_dir_all(dir).unwrap();
}
