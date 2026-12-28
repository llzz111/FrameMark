# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onefile 构建配置（帧级审片打点工具 v1.4.0，Win10 新版文件夹选择器）。

构建：python -m PyInstaller build.spec --noconfirm
"""
import os
from pathlib import Path

import imageio_ffmpeg
import sherpa_onnx
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH)
ffmpeg_src = Path(os.environ.get("FRAME_MARK_FFMPEG") or imageio_ffmpeg.get_ffmpeg_exe())
if not ffmpeg_src.is_file():
    raise FileNotFoundError(f"未找到 FFmpeg 可执行文件：{ffmpeg_src}")

datas = [
    (str(ROOT / "src" / "web"), "src/web"),
]
if (ROOT / "assets" / "fonts").is_dir():
    datas.append((str(ROOT / "assets" / "fonts"), "assets/fonts"))
sherpa_assets = Path(sherpa_onnx.__file__).resolve().parent / "assets"
if sherpa_assets.is_dir():
    datas.append((str(sherpa_assets), "sherpa_onnx/assets"))

binaries = [
    (str(ffmpeg_src), "."),  # 运行期从 _MEIPASS/ffmpeg.exe 定位
]

hiddenimports = (
    ["imageio_ffmpeg", "PIL.Image", "PIL.ImageDraw", "PIL.ImageFont",
     "PIL.JpegImagePlugin", "PIL.PngImagePlugin", "sherpa_onnx", "numpy"]
    + collect_submodules("openpyxl")
    + collect_submodules("sherpa_onnx")
)

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pandas", "scipy", "pytest",
              "faster_whisper", "ctranslate2", "av"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="FrameMark_v1.4.0",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "app.ico"),
)
