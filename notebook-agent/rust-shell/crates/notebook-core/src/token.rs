//! 令牌：43 字符 base64url（32 随机字节），首字符避开 '-'。
//! 与 Python 版同一文件（~/.muse-bridge/token），格式与轮换行为兼容。
//!
//! 来源：pin 版 MuseLink v0.3.3（提交 a1064b9）
//! `muse-connector/src-tauri/src/core/token.rs` 原文复用（MIT，见 LICENSES/MuseLink-LICENSE.txt）。
//! `TokenStore` / `is_valid_shape` / `display_token` 是融合侧新增（B1-9/B1-10 定稿，
//! 由 Python 参考骨架 `notebook_agent/token.py` 移植；pin 版 token.rs 本身没有 TokenStore）。

use std::path::Path;

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use subtle::ConstantTimeEq;

pub fn generate() -> String {
    loop {
        let mut buf = [0u8; 32];
        getrandom::getrandom(&mut buf).expect("系统随机源不可用");
        let tok = URL_SAFE_NO_PAD.encode(buf);
        if !tok.starts_with('-') {
            return tok; // 恒为 43 字符
        }
    }
}

pub fn load(path: &Path) -> std::io::Result<String> {
    let value = std::fs::read_to_string(path)?.trim().to_string();
    if value.is_empty() {
        return Err(std::io::Error::other("令牌文件为空"));
    }
    Ok(value)
}

/// 轮换：新令牌只写本机文件，绝不通过任何响应返回。
/// 0600（仅属主可读）：Unix 下在临时文件上先设好权限再 rename（与 Python save() 的
/// os.chmod(tmp, 0o600) 同款；pin 版 storage::atomic_write 本身不设权限）。
pub fn save(path: &Path, token: &str) -> std::io::Result<()> {
    crate::storage::atomic_write_with(path, |file| {
        use std::io::Write;
        file.write_all(token.as_bytes())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(std::fs::Permissions::from_mode(0o600))?;
        }
        Ok(())
    })
}

/// 界面只用文件时间判断试读确认是否过期，无需读取或派生令牌内容。
pub fn file_version(path: &Path) -> Option<String> {
    let metadata = std::fs::metadata(path).ok()?;
    let stamp = |time: std::time::SystemTime| {
        time.duration_since(std::time::UNIX_EPOCH)
            .ok()
            .map(|value| value.as_nanos())
    };
    let modified = stamp(metadata.modified().ok()?)?;
    let created = metadata.created().ok().and_then(stamp).unwrap_or_default();
    Some(format!("{modified}:{created}:{}", metadata.len()))
}

/// 常数时间比较（对应 Python hmac.compare_digest）。
/// 长度不同时直接返回 false（与 compare_digest 对字符串的行为一致）。
pub fn constant_time_eq(a: &str, b: &str) -> bool {
    a.len() == b.len() && a.as_bytes().ct_eq(b.as_bytes()).unwrap_u8() == 1
}

/// 校验 Authorization 头。规则与 Python 版一致：必须 "Bearer " 前缀，值 trim 后比较。
pub fn check_auth_header(header_value: Option<&str>, token: &str) -> bool {
    let Some(v) = header_value else { return false };
    let Some(rest) = v.strip_prefix("Bearer ") else {
        return false;
    };
    constant_time_eq(rest.trim(), token)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_shape() {
        let t = generate();
        assert_eq!(t.len(), 43);
        assert!(!t.starts_with('-'));
        assert!(
            t.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        );
    }

    #[test]
    fn auth_header_rules() {
        assert!(check_auth_header(Some("Bearer abc"), "abc"));
        assert!(
            !check_auth_header(Some("bearer abc"), "abc"),
            "前缀大小写敏感"
        );
        assert!(check_auth_header(Some("Bearer abc "), "abc"), "值会 trim");
        assert!(!check_auth_header(Some("Bearer xyz"), "abc"));
        assert!(!check_auth_header(None, "abc"));
        assert!(!check_auth_header(Some(""), "abc"));
    }
}

pub const TOKEN_LENGTH: usize = 43;

/// 形状校验：43 字符、base64url 字母表、首字符不是 '-'（对应 Python token.py is_valid_shape）。
pub fn is_valid_shape(token: &str) -> bool {
    token.len() == TOKEN_LENGTH
        && !token.starts_with('-')
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

/// 设置页显示用：只显前 4 位 + 省略号。令牌原文绝不出现在界面、日志、响应里。
pub fn display_token(token: &str) -> String {
    format!("{}…", &token[..token.len().min(4)])
}

/// 本机令牌存储（单令牌，pin 版形态；多令牌不引入，见 B1-7 §5）。
///
/// 语义对 pin 版（B1-7 已核）：
/// - `rotate()` 对应 api.rs rotate_token：先原子保存新令牌，保存成功才发布到内存；
///   保存失败时旧令牌仍有效（抛错，不改内存）。
/// - `revoke()` 对应 service.rs set_agent_access(false)：删文件 + 清内存，之后
///   `current()` 返回 None，入口一律 401。
/// - 轮换只写本机文件（0600 由 atomic_write 的同目录临时文件 + rename 保证；
///   Unix 下新建文件默认权限由 umask 决定，见 storage.rs 的注记），绝不通过任何响应返回。
pub struct TokenStore {
    path: std::path::PathBuf,
    token: std::sync::Mutex<Option<String>>,
}

impl TokenStore {
    pub fn new(path: impl Into<std::path::PathBuf>) -> std::io::Result<Self> {
        let path = path.into();
        let token = if path.exists() {
            let value = load(&path)?;
            if !is_valid_shape(&value) {
                return Err(std::io::Error::other("token file has invalid shape"));
            }
            Some(value)
        } else {
            None
        };
        Ok(Self {
            path,
            token: std::sync::Mutex::new(token),
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn current(&self) -> Option<String> {
        self.token.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    /// 没有令牌时生成并保存一个（启动时用）；已有则返回现有值。
    pub fn ensure(&self) -> std::io::Result<String> {
        let mut guard = self.token.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(t) = guard.clone() {
            return Ok(t);
        }
        let token = generate();
        save(&self.path, &token)?; // 保存失败时抛错，内存不改
        *guard = Some(token.clone());
        Ok(token)
    }

    /// 轮换：生成新令牌并原子保存，成功后立即生效，旧令牌立即失效。
    /// 保存失败时抛错，旧令牌仍有效。子进程的 --auth-key 仍是旧值，
    /// 须重启子进程换新 key（ServiceHandle.rotate_token 接线，见 service.rs）。
    pub fn rotate(&self) -> std::io::Result<String> {
        let mut guard = self.token.lock().unwrap_or_else(|e| e.into_inner());
        let token = generate();
        save(&self.path, &token)?; // 保存失败时抛错，内存不改
        *guard = Some(token.clone());
        Ok(token)
    }

    /// 吊销：删令牌文件 + 清内存；之后 current() 为 None，入口一律 401。
    pub fn revoke(&self) {
        let mut guard = self.token.lock().unwrap_or_else(|e| e.into_inner());
        let _ = std::fs::remove_file(&self.path);
        *guard = None;
    }
}
