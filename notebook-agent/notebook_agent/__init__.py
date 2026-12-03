"""notebook-agent — .exe 融合项目 B1-9 统一服务架构（沙箱参考骨架）。

出货形态是 Tauri/Rust 壳（复用 pin 版 MuseLink v0.3.3 的 token.rs /
audit.rs / service.rs 原文）；本包是同一架构的 Python 参考实现，
供沙箱验证入口路由、令牌校验、子进程监管，接口与出货形态 1:1。
"""
