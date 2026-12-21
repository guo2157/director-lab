# -*- mode: python ; coding: utf-8 -*-
"""DirectorLabUpdater 独立单文件 exe 打包配置。

构建入口：scripts/build_windows.ps1（会在主程序之后自动构建）
产物：dist_desktop/DirectorLabUpdater.exe
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

BACKEND = Path(SPECPATH).resolve()
UPDATER_ENTRY = BACKEND / "updater" / "directorlab_updater.py"

a = Analysis(
    [str(UPDATER_ENTRY)],
    pathex=[str(BACKEND), str(BACKEND / "updater")],
    binaries=[],
    datas=[],
    hiddenimports=collect_submodules("updater"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pytest", "sqlalchemy", "fastapi"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DirectorLabUpdater",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
