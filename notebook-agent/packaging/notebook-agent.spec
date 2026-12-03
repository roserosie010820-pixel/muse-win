# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec —— notebook-agent.exe（B1-12 安装包）。

  pyinstaller packaging/notebook-agent.spec --noconfirm \
      --distpath dist --workpath build

形态（B1-12 定稿）：单个 .exe 自安装（onefile + --collect-all，
B1-0 结论唯一通路；plain onefile 已证失败——见 B1-spike-结论）。
console=True：B1-12 保留控制台，启动报错可见 stderr（托盘小窗
的接线口见 main.py report_startup_error）；B1-14 托盘落地后
再定是否改 windowed。
本包只含 Python 骨架（主进程 + stub 子进程走 launcher 的
--stub-child 旗标，供 smoke 用）；桌面子进程出货形态是
windows-mcp.exe（C1 spike 路线另行打包，--child-exe 接入，B2）。
"""
import os

from PyInstaller.utils.hooks import collect_all

SPECPATH = os.path.dirname(os.path.abspath(SPEC))
PKG_ROOT = os.path.dirname(SPECPATH)  # notebook-agent/ 根目录

tmp_ret = collect_all("notebook_agent")
segno_ret = collect_all("segno")  # 扫码：二维码生成（segno 1.6.6，BSD-3-Clause）；

a = Analysis(
    [os.path.join(SPECPATH, "launcher.py")],
    pathex=[PKG_ROOT],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
a.binaries += tmp_ret[0]
a.datas += tmp_ret[1]
a.hiddenimports += tmp_ret[2]
a.binaries += segno_ret[0]
a.datas += segno_ret[1]
a.hiddenimports += segno_ret[2]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="notebook-agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
