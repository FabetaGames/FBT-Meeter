# -*- mode: python ; coding: utf-8 -*-
# Receita do PyInstaller: pyinstaller --noconfirm fbtmeeter.spec
from PyInstaller.utils.hooks import collect_all

datas = [("fbtmeeter/web", "fbtmeeter/web"), ("assets/fbtmeeter.ico", "assets"), ("assets/fbtmeeter.png", "assets")]
binaries = []
hiddenimports = ["scipy.signal", "pystray._win32", "PIL.Image", "PIL.ImageDraw"]
# sounddevice traz as DLLs do PortAudio (com e sem ASIO) em _sounddevice_data
for pkg in ("sounddevice", "_sounddevice_data", "soundfile", "_soundfile_data", "proctap", "pycaw", "comtypes", "psutil"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

a = Analysis(
    ["fbtmeeter_app.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "pandas", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FBTMeeter",
    console=False,          # sem janela de console
    icon="assets/fbtmeeter.ico",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="FBTMeeter")
