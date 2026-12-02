#!/usr/bin/env python3
"""The Cursor app, under whatever name it ships as now.

SpaceX's AI unit renamed Cursor to Grok Build Desktop on 30 Nov 2026. An
update can rename the bundle, its Application Support folder and its URL
scheme, so nothing here hard-codes them. The app is found by its known names,
then by its bundle id, and everything else is read from the app's own
`product.json` and `Info.plist`. Before and after the rename, the
"Work on this" button's `cursor` target opens whichever one is installed, and
the page says that app's name.
"""

from __future__ import annotations

import json
import plistlib
import subprocess
import time
from pathlib import Path

BUNDLE_ID = "com.todesktop.230313mzl4w4u92"  # Cursor's, kept across updates
NAMES = ("Grok Build.app", "Grok Build Desktop.app", "Cursor.app")

_found: "tuple[float, str]" = (0.0, "")
_info: "dict[str, tuple[float, dict]]" = {}


def find() -> str:
    """The installed app's path, or ""."""
    global _found
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in NAMES:
            if (base / name).exists():
                return str(base / name)
    if time.time() - _found[0] < 300:
        return _found[1]
    path = ""
    try:
        out = subprocess.run(
            ["mdfind", f"kMDItemCFBundleIdentifier == '{BUNDLE_ID}'"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3, check=False,
        ).stdout
        path = next((ln for ln in out.splitlines() if ln.endswith(".app")), "")
    except (OSError, subprocess.SubprocessError):
        pass
    _found = (time.time(), path)
    return path


def info(app: str = "") -> dict:
    """Name, data folder, URL scheme and executable of the app at `app`."""
    app = app or find()
    hit = _info.get(app)
    if hit and time.time() - hit[0] < 30:  # a page draws dozens of buttons
        return dict(hit[1])
    out = {"app": app, "name": "Cursor", "short": "Cursor", "scheme": "cursor", "exe": "Cursor"}
    if not app:
        return out
    try:
        prod = json.loads((Path(app) / "Contents/Resources/app/product.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prod = {}
    try:
        plist = plistlib.loads((Path(app) / "Contents/Info.plist").read_bytes())
    except (OSError, ValueError):
        plist = {}
    # The first renamed build (3.32.24) changed only `nameDisplay`: the bundle,
    # its data folder and the menus still say Cursor, the windows say Grok Build.
    name = str(prod.get("nameDisplay") or prod.get("nameLong") or plist.get("CFBundleName") or Path(app).stem)
    out.update(
        name=name.removesuffix(" Desktop").strip() or "Cursor",
        short=str(prod.get("userDataFolderName") or prod.get("nameShort") or plist.get("CFBundleName") or "Cursor"),
        scheme=str(prod.get("urlProtocol") or "cursor"),
        exe=str(plist.get("CFBundleExecutable") or "Cursor"),
    )
    _info[app] = (time.time(), dict(out))
    return out


def label() -> str:
    """What the page calls the app: "Cursor", or "Grok Build" once renamed."""
    return info()["name"]


def data_dir(app: str = "") -> Path:
    """Its `~/Library/Application Support/<name>` folder."""
    return Path.home() / "Library/Application Support" / info(app)["short"]


if __name__ == "__main__":
    print(json.dumps(info(), indent=1))
