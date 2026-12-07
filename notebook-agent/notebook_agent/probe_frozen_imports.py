"""冻结 exe 内逐项 import 探针（B2-6）。

补丁副本：正式位置是 ``notebook_agent/probe_frozen_imports.py``
（新增文件），由 ``packaging/launcher.py`` 的 ``--probe-frozen-imports``
旗标调用。本文件放在 ~/workspace/notes/ 下当补丁说明，
不要直接放进 notebook-agent/ 树——改树须组长定（见 B2-6 方案文档）。

用法（冻结 exe / 未冻结解释器都行）：
  notebook-agent.exe --probe-frozen-imports
  python -m notebook_agent.probe_frozen_imports

只做 5 次 import 并逐项打印，不启动服务、不读写文件、不碰网络、
不碰令牌、不碰配置。exit 0 当且仅当 5 项全 PASS。

探针项（B1-0 O-1 第②项的 4 项 + B2-6 追加第 5 项）：
  comtypes / dxcam / pywin32 / Levenshtein / windows_mcp

输出格式（每项一行，stdout；最后一行汇总）：
  PASS comtypes 1.4.14
  FAIL dxcam ModuleNotFoundError: No module named 'dxcam'
  probe: 4 passed, 1 failed

pywin32 的判定：import 名是 win32api（包名 pywin32 没有同名模块）。
  主判据 win32api 能 import；detail 里另列 win32job / pythoncom
  各自的结果（supervisor.py L13 的 JobObject 要 win32job）。
windows_mcp 的判定：先试 import windows_mcp；失败时再查发行版元数据
  importlib.metadata.version("windows-mcp")。只查到发行版、import 不成
  记 DIST-ONLY，不算 PASS（exit 码仍按 FAIL 计），因为 B2-6 要的是
  “冻结 exe 内能 import”，不是“发行版在包里”。
"""
from __future__ import annotations

import importlib
import importlib.metadata
import sys

# (显示名, import 名)。pywin32 与 windows_mcp 有特殊判定，见 _probe_one。
ITEMS: list[tuple[str, str]] = [
    ("comtypes", "comtypes"),
    ("dxcam", "dxcam"),
    ("pywin32", "win32api"),
    ("Levenshtein", "Levenshtein"),
    ("windows_mcp", "windows_mcp"),
]


def _version(mod) -> str:
    return str(getattr(mod, "__version__", "") or "?").strip() or "?"


def _try_import(name: str) -> tuple[bool, str]:
    try:
        mod = importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 —— 探针要的就是把错原样打出来
        return False, f"{type(exc).__name__}: {exc}"
    return True, _version(mod)


def _probe_one(display: str, import_name: str) -> tuple[bool, str]:
    if display == "pywin32":
        ok, detail = _try_import("win32api")
        extra = []
        for sub in ("win32job", "pythoncom"):
            sub_ok, _ = _try_import(sub)
            extra.append(f"{sub}={'ok' if sub_ok else 'no'}")
        return ok, f"{detail} ({', '.join(extra)})"
    if display == "windows_mcp":
        ok, detail = _try_import("windows_mcp")
        if ok:
            return True, detail
        try:
            dist_version = importlib.metadata.version("windows-mcp")
        except importlib.metadata.PackageNotFoundError:
            dist_version = None
        if dist_version is not None:
            return False, (f"{detail} [DIST-ONLY windows-mcp {dist_version}: "
                           "发行版在包里，但 import windows_mcp 不成]")
        return False, detail
    return _try_import(import_name)


def probe() -> tuple[list[tuple[str, bool, str]], int, int]:
    """逐项 import，返回 (结果行, 通过数, 失败数)。无任何副作用。"""
    rows: list[tuple[str, bool, str]] = []
    for display, import_name in ITEMS:
        ok, detail = _probe_one(display, import_name)
        rows.append((display, ok, detail))
    passed = sum(1 for _, ok, _ in rows if ok)
    return rows, passed, len(rows) - passed


def main(argv: list[str] | None = None) -> int:
    print("B2-6 frozen import probe")
    rows, passed, failed = probe()
    for display, ok, detail in rows:
        print(f"{'PASS' if ok else 'FAIL'} {display} {detail}")
    print(f"probe: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
