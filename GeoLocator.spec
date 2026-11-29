# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：onedir（启动快、便于替换资源），单窗口、带 assets 与 OCR 模型。"""
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [("assets", "assets")]
binaries = []
hiddenimports = [
    "PIL._tkinter_finder",
    "app",
    "app.ui",
    "app.pipeline",
    "app.revsearch",
    "app.ocr",
    "app.ocrvision",
    "app.geoctx",
    "app.geomap",
    "app.coords",
    "app.verify",
    "app.tables",
    "app.imaging",
    "app.llm",
    "app.config",
    "app.dnd",
]

# OCR：模型文件必须一起打包，否则运行时报找不到 det/rec/cls onnx
for pkg in ("rapidocr_onnxruntime", "onnxruntime"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        hiddenimports += collect_submodules(pkg)

# playwright：node driver 必须带上
try:
    d, b, h = collect_all("playwright")
    datas += d
    binaries += b
    hiddenimports += h
except Exception:
    hiddenimports += collect_submodules("playwright")

a = Analysis(
    ["run.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["matplotlib", "pandas", "scipy", "PyQt5", "PySide6", "torch", "torchvision", "tensorflow"],
    noarchive=False,
)
pyz = PYZ(a.pure)

# OCR 不需要视频解码，剔掉 opencv 的 ffmpeg/x265 等大 DLL，省 50MB+
_DROP = ("opencv_videoio_ffmpeg", "libx265", "libopenh264", "opencv_videoio_ffmpeg500")
a.binaries = [b for b in a.binaries if not any(k in b[0].lower() for k in _DROP)]

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GeoLocator",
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
    icon="assets/geolocator.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="GeoLocator",
)
