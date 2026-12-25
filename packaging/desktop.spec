"""Frozen host and immutable resources from packaging/build_desktop.py's private stage."""
from pathlib import Path
import importlib
import sysconfig
from PyInstaller.compat import is_darwin, is_win
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

version = Path("version.txt").read_text(encoding="utf-8")
icon = "DANDORI.icns" if is_darwin else "DANDORI.ico"
resources = [(str(p), str(p)) for p in Path("core").iterdir() if p.is_dir() and p.name != "__pycache__"]
resources += [(str(p), "packaging") for p in Path("packaging").glob("*.png")]
resources += [("LICENSE", ".")]
resources += collect_data_files("tzdata")
# CPython's build-time settings contain absolute paths from the build Mac.
# Keep only runtime ABI descriptors in the frozen app. The desktop does
# not compile extensions or need local compiler flags and SDK paths.
excludes = []
if is_darwin:
    module = sysconfig._get_sysconfigdata_name()
    excludes.append(module)
    original = importlib.import_module(module).build_time_vars
    settings = {k: original[k] for k in ("ABIFLAGS", "SOABI", "EXT_SUFFIX", "MULTIARCH",
                "Py_DEBUG", "Py_GIL_DISABLED", "SIZEOF_VOID_P", "VERSION", "py_version_short",
                "MACOSX_DEPLOYMENT_TARGET", "WITH_PYMALLOC", "Py_ENABLE_SHARED") if k in original}
    stub = Path(module + ".py").absolute()
    stub.write_text("build_time_vars = " + repr(settings) + "\n",encoding="utf-8")
a = Analysis(["packaging/desktop.py"], pathex=["core"], datas=resources, excludes=excludes, hiddenimports=collect_submodules("tzdata"), optimize=0)
if is_darwin:
    a.pure.append((module,str(stub),"PYMODULE"))
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], name="DANDORI", exclude_binaries=True, icon=icon,
          console=is_win, hide_console="hide-early" if is_win else None, upx=False)
bundle = COLLECT(exe, a.binaries, a.datas, name="DANDORI", upx=False)
if is_darwin:
    app = BUNDLE(bundle, name="DANDORI Preview.app", icon=icon, bundle_identifier="app.dandori.desktop.preview",
                 version=version, info_plist={"CFBundleVersion": version, "LSUIElement": True,
                 "CFBundleName": "DANDORI Preview", "CFBundleDisplayName": "DANDORI Preview"})
