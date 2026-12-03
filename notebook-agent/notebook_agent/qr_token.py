"""令牌二维码 —— 令牌原文 → 内存 SVG 字符串（离线生成，只显示一次）。

来源：segno 1.6.6（heuer/segno，BSD-3-Clause，Copyright (c) 2016-2025
Lars Heuer；LICENSE 全文见出货安装包内的 LICENSES/segno-LICENSE.txt，
sha256 de6c85fccf5d52902aa13dfe2dc6d2a2a106fc3419ed438f3460f0d4b76a6935）。
Rust 壳对应实现用 kennytm/qrcode crate 0.15.0（MIT OR Apache-2.0，
Copyright (c) 2016 kennytm；`render::<svg::Color>()`，不用 `image` crate），
接口与本模块 1:1（令牌原文 → 内存 SVG 字符串）。

写死的参数（判断 §三实测行为，不许改了不声张）：
  - error='m'：纠错级 M；segno 的 boost_error 默认 True，会把 M 抬到
    Q（同版本，43 字符令牌实测 Version 4、41x41 模块），断言只看
    解码 payload，不拿纠错级当 bug。
  - micro=False：不用 Micro QR（默认 make() 可能选 Micro，43 字符
    令牌必须出标准码）。

安全（需求记录红线，一条都不能破）：
  - 纯函数：输入令牌原文、输出 SVG 字符串；不写任何文件、不调网络、
    不进日志。模块内无网络调用（测试用 ast 断言 import 只许 segno）。
  - 二维码内容就是令牌原文，与明文显示同等敏感：只在安装时完整
    显示一次（与 show_token_once 同一事件、同一 .token-shown 旗标，
    见 installer.py），不存图文件、不进 installed.json、不进日志。
  - 令牌轮换 / 吊销后旧二维码即失效：旧码解码出旧令牌串，调入口
    一律 401；设置页在轮换 / 吊销时立即清掉已显二维码（见 main.py
    TokenDisplay）。

本文件是沙箱参考骨架的 Python 版；正式的 Rust 实现在出货主进程里
用 qrcode crate 按同一接口移植，不经过本文件。
"""
from __future__ import annotations

import segno

# 写死的参数（见模块 docstring；改了须同步改单测断言并报组长）。
QR_ERROR = "m"
QR_MICRO = False
QR_SCALE = 4


def token_qr_svg(token: str) -> str:
    """把令牌原文编成二维码 SVG 字符串（内存里，不写盘）。

    只接受非空字符串；空串 / 非字符串直接 ValueError，不生成
    空码（空码扫出来什么都没有，还占一次完整显示，等于白白烧掉
    唯一一次显示机会）。
    """
    if not isinstance(token, str) or not token:
        raise ValueError("token_qr_svg: 令牌原文必须是非空字符串")
    qr = segno.make(token, error=QR_ERROR, micro=QR_MICRO)
    return qr.svg_inline(scale=QR_SCALE)
