"""路径守卫 —— pin 版 MuseLink path_guard.rs (v0.3.3) 的规则移植。

来源：~/g0-muselink-v033/muse-connector/src-tauri/src/core/path_guard.rs
（B1-7 差异表 §3.5：HEAD 相对 pin 只把 Windows 专属检查包进
#[cfg(windows)]，Windows 上的判定面、错误串、`..` 深度逻辑、
组件预检顺序与 pin 版完全一致。）

规则（对请求里的相对路径逐项校验，顺序与 pin 版一致）：
  1. 必须是相对路径：不接受绝对路径（前导 `/` 或 `\\`）与盘符（`X:`）。
  2. 组件不得含 `:`（ADS 流，如 `file.txt:secret`）。
  3. 组件尾部不得有点或空格（`foo.` / `foo `）。
  4. 组件不得是保留设备名（CON / PRN / AUX / NUL / COM1-9 / LPT1-9）。
  5. `..` 不得逃出授权根（深度计数，逃出即拒）。

错误串与 pin 版一字相同：
  - "path must be relative"（绝对路径 / 盘符）
  - "invalid path"（ADS / 尾点空格 / 保留设备名 / 空路径）
  - "path escapes root"（`..` 逃出）

注意：本文件在 Linux 沙箱上同样执行全部 Windows 规则——校验的是
请求路径本身，与运行平台无关；出货的 Windows 主进程里直接复用
pin 版 path_guard.rs 原文。
"""
from __future__ import annotations

import os

RESERVED_DEVICE_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


class PathGuardError(ValueError):
    """路径被守卫拒绝；message 即 pin 版的错误串。"""


def _split_components(rel: str) -> list[str]:
    return [c for c in rel.replace("\\", "/").split("/") if c not in ("", ".")]


def validate_relative(rel: str) -> list[str]:
    """校验相对路径，返回规范化后的组件列表；不合规则抛 PathGuardError。"""
    if rel == "":
        # 空路径 = 根目录本身，合法（list 根时用）。
        return []
    # 1. 绝对路径 / 盘符
    if rel.startswith(("/", "\\")):
        raise PathGuardError("path must be relative")
    if len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha():
        raise PathGuardError("path must be relative")
    if rel.startswith("\\\\"):
        raise PathGuardError("path must be relative")

    components: list[str] = []
    depth = 0
    for raw in rel.replace("\\", "/").split("/"):
        if raw in ("", "."):
            continue
        if raw == "..":
            depth -= 1
            if depth < 0:
                raise PathGuardError("path escapes root")
            if components:
                components.pop()
            continue
        # 2. ADS（组件含冒号）
        if ":" in raw:
            raise PathGuardError("invalid path")
        # 3. 尾点 / 尾空格
        if raw.endswith((".", " ")):
            raise PathGuardError("invalid path")
        # 4. 保留设备名（不区分大小写，去掉扩展名后比对）
        stem = raw.split(".")[0].upper()
        if stem in RESERVED_DEVICE_NAMES:
            raise PathGuardError("invalid path")
        components.append(raw)
        depth += 1
    return components


def resolve_within(root_abs: str, rel: str) -> str:
    """校验 rel 并拼出根内的绝对路径；再做一次前缀复核（纵深防御）。"""
    components = validate_relative(rel)
    target = os.path.join(root_abs, *components) if components else root_abs
    target = os.path.normpath(target)
    root = os.path.normpath(root_abs)
    if target != root and not target.startswith(root + os.sep):
        raise PathGuardError("path escapes root")
    return target
