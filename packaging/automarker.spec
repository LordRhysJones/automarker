# Build with:  packaging\build.ps1
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = os.path.dirname(SPECPATH)

datas = collect_data_files("librosa") + collect_data_files("torchaudio")
for name in ("librosa", "numba", "scipy", "scikit-learn", "soundfile", "lazy_loader"):
    datas += copy_metadata(name)

a = Analysis(
    [os.path.join(SPECPATH, "launch.py")],
    pathex=[ROOT],
    datas=datas,
    hiddenimports=collect_submodules("automarker") + collect_submodules("librosa") + ["sklearn.utils._typedefs"],
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "tests", "PySide6.QtQml", "PySide6.QtQuick",
              "PySide6.QtWebEngineCore", "PySide6.Qt3DCore", "PySide6.QtMultimedia", "tensorboard"],
)
pyz = PYZ(a.pure)
common = dict(exclude_binaries=True, icon=os.path.join(SPECPATH, "automarker.ico"), upx=False)
gui = EXE(pyz, a.scripts, name="AutoMarker", console=False, **common)
cli = EXE(pyz, a.scripts, name="automarker-cli", console=True, **common)
coll = COLLECT(gui, cli, a.binaries, a.datas, name="AutoMarker", upx=False)
