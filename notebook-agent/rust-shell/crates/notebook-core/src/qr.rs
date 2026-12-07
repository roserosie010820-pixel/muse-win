//! 令牌二维码 —— 令牌原文 → 内存 SVG 字符串（离线生成，只显示一次）。
//!
//! 扫码单定稿（`~/workspace/notes/扫码贴令牌-实现交回.md`）：Rust 侧用 kennytm/qrcode crate
//! 0.15.0（MIT OR Apache-2.0；LICENSES/qrcode-rust-LICENSE-MIT.txt 与
//! LICENSES/qrcode-rust-LICENSE-APACHE.txt），依赖写法
//! `qrcode = { version = "=0.15.0", default-features = false, features = ["std", "svg"] }`
//! （不拉 `image` crate）；渲染调用 `code.render::<svg::Color>().build()` → String
//! （判断结论写的 `render::<svg::Svg>()` 是错的，svg.rs 里没有 `Svg` 这个类型，已纠正）。
//!
//! 与 segno（Python 侧）的版本差异：43 字符令牌，qrcode 0.15.0 出 Version Normal(3)、
//! SVG 6,934 字节；segno 出 Version 4——两家编码器选版策略不同，解码 payload 一致为准
//! （扫码单已在本机 cargo 1.85.0 上实测）。
//!
//! 安全：纯函数，输入令牌原文、输出 SVG 字符串；不写任何文件、不调网络、不进日志。
//! 二维码内容就是令牌原文，与明文显示同等敏感：只完整显示一次
//! （与 show_token_once 同一事件、同一 .token-shown 旗标），不存图文件、不进
//! installed.json、不进日志。轮换 / 吊销后旧二维码即失效。

/// 把令牌原文编成二维码 SVG 字符串（内存里，不写盘）。
/// 只接受非空字符串；空串直接报错，不生成空码（空码扫出来什么都没有，还占一次
/// 完整显示，等于白白烧掉唯一一次显示机会；Python qr_token.py 同款）。
pub fn token_qr_svg(token: &str) -> Result<String, String> {
    if token.is_empty() {
        return Err("token_qr_svg: 令牌原文必须是非空字符串".to_string());
    }
    let code = qrcode::QrCode::new(token.as_bytes())
        .map_err(|e| format!("token_qr_svg: 生成二维码失败：{e}"))?;
    Ok(code.render::<qrcode::render::svg::Color>().build())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn qr_svg_for_43_char_token() {
        // 扫码单实测值：43 字符令牌 → Version Normal(3)、SVG 6,934 字节（cargo 1.85.0）。
        let token = crate::token::generate();
        let svg = token_qr_svg(&token).unwrap();
        assert!(svg.starts_with("<?xml"));
        assert!(svg.contains("<svg"));
        assert!(svg.len() > 1000);
        // SVG 里不含令牌原文（二维码是编码后的图形，不是明文）。
        assert!(!svg.contains(&token));
    }

    #[test]
    fn empty_token_is_an_error() {
        assert!(token_qr_svg("").is_err());
    }
}
