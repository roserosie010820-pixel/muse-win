//! NotebookAgent 核心库：统一入口 / 令牌 / 审计 / 监管 / 安装 / 引导 / 更新。
//!
//! 移植对照（Python 参考骨架 `~/workspace/notebook-agent/notebook_agent/` → 本库）：
//! | Python 模块 | Rust 模块 | 备注 |
//! |---|---|---|
//! | token.py | token.rs | pin 版 token.rs 原文复用 + TokenStore（融合侧新增） |
//! | audit.py | audit.rs | pin 版 audit.rs 原文复用 + 桌面扩展字段 + 便利层 |
//! | path_guard.py | path_guard.rs | pin 版 path_guard.rs 原文复用 |
//! | entry.py | entry.rs | axum 0.8 移植（路由/分级/审批/代理 1:1） |
//! | supervisor.py | supervisor.rs | 退避 1/2/4/8/15/30 + crash-loop；Windows JobObject / Linux 进程组 |
//! | child.py | child.rs | 出货命令写死（windows-mcp.exe serve …） |
//! | main.py | service.rs | 启动顺序 + ServiceHandle + TokenDisplay |
//! | installer.py | installer.rs | 安装 7 步 + 卸载 |
//! | guide.py | guide.rs | 引导 6 步 + 诊断表（B2-16：工作台内分步提示） |
//! | qr_token.py | qr.rs | qrcode crate 0.15.0 `render::<svg::Color>()` |
//! | stub_child.py | desktop.rs | 21 处插桩的目标归一化（真实 windows-mcp.exe 侧的规范） |
//! | —（新增） | update.rs | B2-18 更新口子：检查 + 版本比较 + 提示门状态机 |
//! | —（新增） | tiers.rs / approvals.rs | entry.py 的分级表与 ApprovalManager 拆出 |
//! | —（pin） | storage.rs / config.rs | pin 版 storage.rs 原文；config.rs 按 pin 机制改写字段 |
//!
//! 出货形态：Tauri/Rust 壳（`crates/notebook-agent`）复用本库；Python 骨架不动，作为行为对照。

pub mod approvals;
pub mod audit;
pub mod child;
pub mod config;
pub mod desktop;
pub mod entry;
pub mod guide;
pub mod installer;
pub mod qr;
pub mod service;
pub mod storage;
pub mod supervisor;
pub mod tiers;
pub mod token;
pub mod update;
pub mod path_guard;

/// 装 rustls 的 ring 密码学 provider（pin 同款写法，见 pin lib.rs:736 /
/// service.rs 各处：`let _ = rustls::crypto::ring::default_provider().install_default();`）。
/// reqwest 只开了 `rustls-no-provider`，不装 provider 就建 Client 会在运行时 panic。
/// 已装过时 install_default() 返回 Err，直接忽略（幂等）。每个建 Client 的地方
/// 调用一次——调用本身极轻（OnceLock 式，装过即返回）。
pub fn ensure_tls_provider() {
    let _ = rustls::crypto::ring::default_provider().install_default();
}
