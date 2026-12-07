//! 桌面子进程的启动命令 —— 出货形态与沙箱形态分开写死（child.py 的 Rust 移植）。
//!
//! 出货形态（Windows，B1-12 打包后）：
//!   windows-mcp.exe serve --transport streamable-http
//!       --host 127.0.0.1 --port <child_port>
//!       --auth-key <统一令牌>
//!       --ip-allowlist "127.0.0.1/32"
//!       --stateless-http
//! - windows-mcp.exe 是 B1-6 定稿的打包产物：PyInstaller onefile + --collect-all
//!   （C1 spike 全绿，唯一通路；plain onefile 已证失败）。
//! - 只听 loopback，不直接对外暴露端口（方案 §②写死）。
//! - loopback 上走 plain HTTP：TLS 终结在 Tailscale Serve；pin 版 MuseLink serve()
//!   本身也是 loopback plain HTTP（service.rs L757 bind 127.0.0.1，无 TLS 配置）。
//! - --auth-key 就是统一令牌（B1-10 定稿，同值；三条理由见 child.py）。
//! - 不加 --ssl-certfile/--ssl-keyfile；绝不加 --allow-insecure-remote。
//!
//! 沙箱形态（Linux，本骨架可跑）：python3 -m notebook_agent.stub_child --port …
//! --token-file …；stub 只实现 JSON-RPC 的形状，不执行任何真实桌面操作。

pub const DEFAULT_CHILD_PORT: u16 = 18080;

/// 出货形态的启动命令（Windows）。exe_path 是打包好的 windows-mcp.exe。
pub fn build_real_command(exe_path: &str, port: u16, token: &str) -> Vec<String> {
    vec![
        exe_path.to_string(),
        "serve".to_string(),
        "--transport".to_string(),
        "streamable-http".to_string(),
        "--host".to_string(),
        "127.0.0.1".to_string(),
        "--port".to_string(),
        port.to_string(),
        "--auth-key".to_string(),
        token.to_string(),
        "--ip-allowlist".to_string(),
        "127.0.0.1/32".to_string(),
        "--stateless-http".to_string(),
    ]
}

/// 沙箱形态：stub 子进程（不执行真实桌面操作）。
/// `python_exe` 是 python3 可执行文件路径；`stub_module` 默认
/// `notebook_agent.stub_child`；`python_path` 追加进 PYTHONPATH（保证 stub 在任何
/// 工作目录下都能 import）。
pub fn build_stub_command(
    python_exe: &str,
    port: u16,
    token_file: &str,
    python_path: Option<&str>,
) -> (Vec<String>, Vec<(String, String)>) {
    let cmd = vec![
        python_exe.to_string(),
        "-m".to_string(),
        "notebook_agent.stub_child".to_string(),
        "--port".to_string(),
        port.to_string(),
        "--token-file".to_string(),
        token_file.to_string(),
    ];
    let mut env = vec![];
    if let Some(pp) = python_path {
        env.push(("PYTHONPATH".to_string(), pp.to_string()));
    }
    (cmd, env)
}

/// 子进程环境：遥测默认关（方案 §③：ANONYMIZED_TELEMETRY=false；
/// pin `__main__.py` L380 是环境变量，不是 config.toml 项，B1-8 已核）。
pub fn child_env(extra: &[(String, String)]) -> Vec<(String, String)> {
    let mut env = vec![("ANONYMIZED_TELEMETRY".to_string(), "false".to_string())];
    env.extend(extra.iter().cloned());
    env
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn real_command_shape_is_frozen() {
        let cmd = build_real_command("windows-mcp.exe", 18080, "TOKEN");
        assert_eq!(
            cmd,
            vec![
                "windows-mcp.exe",
                "serve",
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                "18080",
                "--auth-key",
                "TOKEN",
                "--ip-allowlist",
                "127.0.0.1/32",
                "--stateless-http",
            ]
        );
        // 绝不加 --allow-insecure-remote / --ssl-certfile。
        assert!(!cmd.iter().any(|a| a.contains("allow-insecure-remote")));
        assert!(!cmd.iter().any(|a| a.contains("ssl-certfile")));
    }
}
