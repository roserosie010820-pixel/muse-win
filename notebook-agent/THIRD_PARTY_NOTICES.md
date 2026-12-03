# THIRD_PARTY_NOTICES

本项目融合的上游共六家：四家 MIT（MuseLink、Windows-MCP、winremote-mcp、muse-file-bridge 协议引用）、
一家 BSD-3-Clause（segno，扫码单新增）、一家 MIT OR Apache-2.0（qrcode crate，
扫码单新增，Rust 壳用）。改完留来源（方案 §⑦⑤ / §⑫）。
LICENSE 原文见出货安装包内的 `LICENSES/`：MuseLink、Windows-MCP、winremote-mcp 三家 MIT 原文
+ segno BSD-3 + qrcode crate MIT/Apache 已随 B2-11 组装在位；muse-file-bridge 只沿用协议、
未抄代码，原文未在磁盘上定位到，按 license 核查口径只列来源条目、不硬装原文。
本文件是 B1-9 骨架里的来源登记。

## MuseLink — MIT © 2026 Aenvo

- 上游：https://github.com/Aenvo/MuseLink
- 复用（pin 版 v0.3.3，提交 a1064b9）：文件通道（roots / list / read /
  write / mkdir / search）、令牌机制（token.rs）、审计条目格式与
  轮转机制（audit.rs）、按目录 ACL + path_guard、本地 API 监听
  （127.0.0.1:18790）。
- 本骨架中 `notebook_agent/token.py`、`path_guard.py`、`audit.py`
  是上述模块的 Python 移植（行为一字相同）；出货 Rust 壳直接复用原文。
- 原文：`LICENSES/MuseLink-LICENSE.txt`。

## Windows-MCP — MIT © 2025 JEOMON GEORGE

- 上游：https://github.com/CursorTouch/Windows-MCP
- 复用（pin 提交 10c2564）：桌面操作子进程（21 个 @mcp.tool，
  见 `stub_child.py` 的工具名清单）、UIA 树 + dxcam 截图、
  serve 命令行形态（--host/--port/--auth-key/--ip-allowlist/
  --stateless-http）。
- 打包方式：PyInstaller onefile + --collect-all（C1 spike 全绿定稿）。
- 原文：`LICENSES/Windows-MCP-LICENSE.txt`。

## winremote-mcp — MIT © 2025 winremote contributors

- 上游：https://github.com/dddabtc/winremote-mcp
- 用处（B2-11 新增）：三级分级模型来源（`src/winremote/tiers.py`，v0.4.24，HEAD a3a18df，
  tier1 20 / tier2 10 / tier3 15；B1-4 对照表）。本项目 `notebook_agent/entry.py` 的三级分级表
  与审批门以此为参照重写，不抄 tiers.py 原文。
- 原文：`LICENSES/winremote-mcp-LICENSE.txt`。

## muse-file-bridge v0.3 — MIT © 2026 TTNAN

- 文件通道的协议层：`/agent/v1/roots`、`/list`、`/read`、`/write`、
  `/mkdir`、`/search`（见 `notebook_agent/entry.py` 文件线路由）。
- 仅在融合继续沿用该协议时列入；不沿用则不列入融合仓库（方案 §⑫）。

## segno 1.6.6 — BSD-3-Clause © 2016-2025 Lars Heuer

- 上游：https://github.com/heuer/segno
- 用处（扫码单新增）：Python 骨架的二维码生成（`notebook_agent/qr_token.py`，
  `token_qr_svg()` 纯函数，micro=False、error='m' 写死，内存出 SVG）。
  出货 Rust 壳不用 segno，改用 qrcode crate（见下条）。
- 原文：`LICENSES/segno-LICENSE.txt`。

## qrcode crate 0.15.0 — MIT OR Apache-2.0 © 2016 kennytm

- 上游：https://github.com/kennytm/qrcode-rust
- 用处（扫码单新增）：Rust 壳的二维码生成（移植待办，见实现交回 §B2）：
  依赖写法 `qrcode = { version = "=0.15.0", default-features = false,
  features = ["std", "svg"] }`，渲染 `code.render::<svg::Color>().build()`；
  已本地验证编译通过（cargo 1.85.0，43 字符令牌 → Version Normal(3)、SVG 6,934 字节，
  依赖只有 qrcode 一家，不拉 image crate）。
  注意：判断结论里写的 `render::<svg::Svg>()` 是错的，svg.rs 里只有 `svg::Color`。
- 原文：`LICENSES/qrcode-rust-LICENSE-MIT.txt` 与 `LICENSES/qrcode-rust-LICENSE-APACHE.txt`。

## 不沾

RustDesk（AGPL）、TightVNC / UltraVNC（GPL）、Parsec（闭源）
一律不沾（方案 §⑦⑤）；finesse `examples/lib/` 下 4 个 GSAP 文件
是 GreenSock 禁区，本项目不用、不抄。
