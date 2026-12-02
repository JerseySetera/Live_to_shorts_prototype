# PyInstaller build for the Live Clip Studio desktop app.
# Run through packaging/build.ps1 (it also adds FFmpeg and builds the installer).
# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

datas = [
    (os.path.join(ROOT, "app", "templates"), os.path.join("app", "templates")),
    (os.path.join(ROOT, "app", "static"), os.path.join("app", "static")),
]
datas += collect_data_files("faster_whisper")  # silero VAD model (speech detection)

binaries = collect_dynamic_libs("ctranslate2") + collect_dynamic_libs("onnxruntime")

hiddenimports = (
    collect_submodules("uvicorn")
    + collect_submodules("app")
    + ["faster_whisper", "ctranslate2", "onnxruntime", "psutil", "multipart", "python_multipart"]
)

# Large libraries installed on the build PC that the app never uses.
excludes = [
    "torch", "torchvision", "torchaudio", "whisper", "tensorflow", "keras", "jax",
    "matplotlib", "pandas", "scipy", "sklearn", "IPython", "jupyter", "notebook",
    "tkinter", "PyQt5", "PyQt6", "PySide6", "pytest", "sympy", "numba", "llvmlite",
    "cv2", "transformers", "gradio",
]

a = Analysis(
    [os.path.join(ROOT, "desktop.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiveClipStudio",
    console=True,  # the window that says "close me to quit"
    icon=os.path.join(SPECPATH, "app.ico"),
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="LiveClipStudio")
