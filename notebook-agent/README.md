<div align="center">

# muse-win

一个装在 Windows 笔记本上的小管家：Muse 贴一次令牌，就能在内网读写这台电脑的文件、操作它的桌面。

*A small Windows tray app that lets Muse use your notebook over your home network — one .exe, one token, one log.*

[下载最新版](https://github.com/roserosie010820-pixel/muse-win/releases/latest) · [使用指南](#使用指南) · [更新日志](CHANGELOG.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-blue)](https://github.com/roserosie010820-pixel/muse-win/releases/latest)
[![Tauri](https://img.shields.io/badge/Tauri-2-orange)](https://tauri.app/)
[![last commit](https://img.shields.io/github/last-commit/roserosie010820-pixel/muse-win)](https://github.com/roserosie010820-pixel/muse-win/commits/main)

</div>

## 核心亮点

- **一个入口、一个令牌、一份日志**：文件读写和桌面操作走同一个入口、同一把令牌，所有操作记在同一份日志里，随时能翻。
- **文件和桌面都能动**：读文件、改文件、看屏幕、点鼠标、打字，Muse 在这台电脑上能做的事都走这一个口。
- **托盘 + 设置页**：连没连上、管授权、管令牌、看日志，都在托盘小窗和设置页里，不用翻命令行。
- **6 步引导带你走完**：装完跟着引导走，第一次真实任务跑通了才算连上；断了会报原因和下一步。
- **只在你家内网里跑**：不走公网，文件不出你家内网。

## 界面预览

![muse-win 工作台](assets/wb-1440-b2.png)

界面预览：工作台设计稿实拍。真实界面以安装后的版本为准。

## 下载与安装

装之前需要两样：Windows 10 / 11（x64）笔记本；Tailscale 已装、已登录（它是连通的内网，没有它 Muse 够不着这台电脑）。

1. **下载**：到 [Releases 页](https://github.com/roserosie010820-pixel/muse-win/releases/latest)下载安装包。
2. **双击**：自己装好，开机自起，托盘里能看到它。
3. **贴令牌**：安装时自动生成一个令牌，复制、粘贴，或者点「扫码」用手机扫码，贴给 Muse 就连上了。

不用装 Python，不用敲命令，不用改环境变量。

### 应当怎样选择发行版

| 文件 | 适用 | 从哪下 |
|---|---|---|
| `muse-win-X.Y.Z-windows-x64-setup.exe` | Windows 10 / 11（x64）安装包 | Releases 页 |

只有一个 Windows 安装包，不用挑；X.Y.Z 是版本号。

## 使用指南

装完跟着六步引导走，工作台里一步一步带你：

1. 先看有没有 Tailscale
2. 下载、双击、贴令牌
3. 授权文件夹（选 Muse 能读写哪些文件夹；默认有个 demo 文件夹给你试手）
4. 第一次真实任务（让 Muse 读一个 demo 文件、截一张图，工作区里看得到结果）
5. 断线了怎么办（先自检一次，确认以后断线能报出原因、给下一步）
6. 完成（走完了以后打开不再重复弹；想重看去设置页重新打开）

日常三件事：看状态（顶上连没连上）、管授权（改 Muse 能读写哪些文件夹）、看日志（谁、什么时候、做了什么、成了没成）。

不用了怎么卸：卸载会删掉程序和开机自启，日志和授权文件夹留着给你看，要删你自己点。

## 安全

- 只绑本机（127.0.0.1），不开公网口，别人从外网连不上。
- 只在你家内网（Tailscale）里跑，文件不出你家内网。
- 一个令牌管全部，令牌只存在你这台电脑上；可以换、可以作废，作废立刻失效。设置页里只显前 4 位，完整的一串只在安装时显示一次，扫码也在那一次里。
- 危险操作先问你：删文件、跑命令这类事，弹出来问一句，你点了才做；不点就不做。

## 更新

新版本出了会自己告诉你，不用每次手动重装。

- 打开软件时会检查一次有没有新版本，设置页里也可以随时手动检查。
- 有新版先问你一句，你点了才下载；装完提示你重启一次就好。
- 更新只从本仓库的 Releases 页拿，不走别的地方；安装包经过签名验签才装。

## 从源码构建

- 系统：Windows 10 / 11（x64）。
- 需要 Rust stable 工具链（Rust 1.85 或更高）。
- Rust 壳（Tauri 2）正在落地，完整构建步骤随第一个正式版本补进这一节。

## 许可证与致谢

- 本项目用 MIT 协议开源。
- 文件通道的做法参考了 [MuseLink](https://github.com/Aenvo/MuseLink)（MIT），桌面操作的做法参考了 [Windows-MCP](https://github.com/CursorTouch/Windows-MCP)（MIT），分级模型参考了 [winremote-mcp](https://github.com/dddabtc/winremote-mcp)（MIT）。
- 二维码生成用了 segno（BSD-3-Clause）和 qrcode crate（MIT / Apache-2.0 二选一）。
- 统一服务、权限管理和操作日志是我们自己新写的。
- 原文都在 [LICENSES/](LICENSES/) 里，第三方来源清单见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
