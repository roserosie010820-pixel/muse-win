//! 三级操作本地审批（entry.py ApprovalManager 的 Rust 移植；TTL 120 秒，pin
//! exec_runtime.rs APPROVAL_TTL L23 原样）。
//!
//! 流程（单次有效、超时按拒绝算）：
//! 1. 入口收到 tier3 调用 → request() 建一条 pending，返回审批 id，调用不执行（403）。
//! 2. 本地用户在托盘弹窗点“允许” → approve(id)；点“拒绝” → deny(id)。
//!    批准接口只在进程内，不暴露为 HTTP 端点（远端调用方永远不能自己批自己的 tier3 调用）。
//! 3. 调用方重发同一调用并带 _approval_id → consume() 校验：已批准 + 未过期 +
//!    工具与目标一致，才放行；放行即消耗（单次有效）。
//! 4. 超过 TTL 无人点 → 按拒绝算（consume 失败）。
//! 审批 id：8 位 hex（4 随机字节，Python secrets.token_hex(4) 同款）。

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const APPROVAL_TTL_SECONDS: u64 = 120;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApprovalStatus {
    Pending,
    Approved,
    Denied,
    Expired,
    Used,
}

impl ApprovalStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            ApprovalStatus::Pending => "pending",
            ApprovalStatus::Approved => "approved",
            ApprovalStatus::Denied => "denied",
            ApprovalStatus::Expired => "expired",
            ApprovalStatus::Used => "used",
        }
    }
}

#[derive(Debug, Clone)]
struct PendingApproval {
    tool: String,
    target: String,
    #[allow(dead_code)]
    tier: u8,
    #[allow(dead_code)]
    client: String,
    status: ApprovalStatus,
    approver: Option<String>,
    decided_at: Option<String>,
    expires_at: Instant,
}

pub struct ApprovalManager {
    ttl: Duration,
    pending: Mutex<HashMap<String, PendingApproval>>,
}

fn approval_id() -> String {
    let mut buf = [0u8; 4];
    getrandom::getrandom(&mut buf).expect("系统随机源不可用");
    buf.iter().map(|b| format!("{b:02x}")).collect()
}

fn now_iso() -> String {
    chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string()
}

impl ApprovalManager {
    pub fn new() -> Self {
        Self::with_ttl(Duration::from_secs(APPROVAL_TTL_SECONDS))
    }

    pub fn with_ttl(ttl: Duration) -> Self {
        Self {
            ttl,
            pending: Mutex::new(HashMap::new()),
        }
    }

    /// 建一条待审批，返回审批 id。
    pub fn request(&self, tool: &str, target: &str, tier: u8, client: &str) -> String {
        let id = approval_id();
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        pending.insert(
            id.clone(),
            PendingApproval {
                tool: tool.to_string(),
                target: target.to_string(),
                tier,
                client: client.to_string(),
                status: ApprovalStatus::Pending,
                approver: None,
                decided_at: None,
                expires_at: Instant::now() + self.ttl,
            },
        );
        id
    }

    fn sweep(rec: &mut PendingApproval) -> ApprovalStatus {
        if rec.status == ApprovalStatus::Pending && Instant::now() > rec.expires_at {
            rec.status = ApprovalStatus::Expired;
        }
        rec.status.clone()
    }

    pub fn status(&self, approval_id: &str) -> Option<ApprovalStatus> {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let rec = pending.get_mut(approval_id)?;
        Some(Self::sweep(rec))
    }

    /// 待审批列表（托盘弹窗 / 工作台审批队列用）：id + 工具 + 目标 + 状态。
    /// 已过期未点的在读出时顺手标 expired（与 status() 同款 sweep）。
    pub fn pending_list(&self) -> Vec<serde_json::Value> {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let mut out = Vec::new();
        for (id, rec) in pending.iter_mut() {
            let status = Self::sweep(rec);
            if status == ApprovalStatus::Pending {
                out.push(serde_json::json!({
                    "id": id,
                    "tool": rec.tool,
                    "target": rec.target,
                    "tier": rec.tier,
                    "client": rec.client,
                    "status": status.as_str(),
                }));
            }
        }
        out
    }

    /// 本地用户点“允许”。只有 pending 且未过期的才能批。
    pub fn approve(&self, approval_id: &str, approver: &str) -> bool {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let Some(rec) = pending.get_mut(approval_id) else {
            return false;
        };
        if Self::sweep(rec) != ApprovalStatus::Pending {
            return false;
        }
        rec.status = ApprovalStatus::Approved;
        rec.approver = Some(approver.to_string());
        rec.decided_at = Some(now_iso());
        true
    }

    /// 本地用户点“拒绝”。只有 pending 且未过期的才能拒。
    pub fn deny(&self, approval_id: &str, approver: &str) -> bool {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let Some(rec) = pending.get_mut(approval_id) else {
            return false;
        };
        if Self::sweep(rec) != ApprovalStatus::Pending {
            return false;
        }
        rec.status = ApprovalStatus::Denied;
        rec.approver = Some(approver.to_string());
        rec.decided_at = Some(now_iso());
        true
    }

    /// 校验并消耗一次批准：已批准 + 未过期 + 工具与目标一致才放行。
    /// 放行即标记 used，同一审批 id 不能用第二次。
    pub fn consume(&self, approval_id: &str, tool: &str, target: &str) -> bool {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        let Some(rec) = pending.get_mut(approval_id) else {
            return false;
        };
        if Self::sweep(rec) != ApprovalStatus::Approved {
            return false;
        }
        if rec.tool != tool || rec.target != target {
            return false;
        }
        rec.status = ApprovalStatus::Used;
        true
    }
}

impl Default for ApprovalManager {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn approve_consume_once_then_used() {
        let m = ApprovalManager::new();
        let id = m.request("PowerShell", "PowerShell", 3, "muse");
        assert_eq!(id.len(), 8);
        assert_eq!(m.status(&id), Some(ApprovalStatus::Pending));
        assert!(m.approve(&id, "local-user"));
        assert_eq!(m.status(&id), Some(ApprovalStatus::Approved));
        assert!(m.consume(&id, "PowerShell", "PowerShell"));
        assert_eq!(m.status(&id), Some(ApprovalStatus::Used));
        // 单次有效：第二次消耗失败。
        assert!(!m.consume(&id, "PowerShell", "PowerShell"));
    }

    #[test]
    fn consume_rejects_wrong_target_and_denied() {
        let m = ApprovalManager::new();
        let id = m.request("FileSystem", "FileSystem:delete:a.txt", 3, "muse");
        assert!(m.approve(&id, "local-user"));
        // 工具与目标绑定：批了删 a.txt 不能拿去删 b.txt。
        assert!(!m.consume(&id, "FileSystem", "FileSystem:delete:b.txt"));
        let id2 = m.request("PowerShell", "PowerShell", 3, "muse");
        assert!(m.deny(&id2, "local-user"));
        assert_eq!(m.status(&id2), Some(ApprovalStatus::Denied));
        assert!(!m.consume(&id2, "PowerShell", "PowerShell"));
    }

    #[test]
    fn pending_expires_after_ttl() {
        let m = ApprovalManager::with_ttl(Duration::from_millis(50));
        let id = m.request("PowerShell", "PowerShell", 3, "muse");
        std::thread::sleep(Duration::from_millis(80));
        assert_eq!(m.status(&id), Some(ApprovalStatus::Expired));
        assert!(!m.approve(&id, "local-user"));
    }
}
