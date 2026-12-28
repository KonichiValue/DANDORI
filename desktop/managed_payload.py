"""The exact public service files shipped inside a signed Mac release."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

FOLDER = Path("Contents/Resources/Managed")
HELPERS = {
    "desktop/" + name for name in (
        "install_verified.py", "verify_signed.py", "verify_managed.py", "check_owner.py",
        "package.py", "tauri.conf.json", "sparkle.py", "managed_update.py", "managed_payload.py",
    )
} | {"packaging/desktop.py", "packaging/icon-192.png", "packaging/icon-512.png"}


def allowed(name):
    return name in HELPERS or bool(re.fullmatch(
        r"core/(?:[a-zA-Z_0-9]+\.py|(?:static|prompts|setup|scripts)/[a-zA-Z0-9_-]+(?:\.example)?\.(?:js|html|css|md|json|sh))",
        name))


def inventory(root):
    names = subprocess.check_output(["git", "ls-files", "-z", "--", "core"], cwd=root,
                                    text=True).rstrip("\0").split("\0")
    if "core/serve.py" not in names or not all(map(allowed, names)):
        raise ValueError("Review service files before packaging")
    return sorted(set(names) | HELPERS)


def source(root, name):
    path = root / name
    if not allowed(name) or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Unexpected service file")
    return path.read_bytes()


def embed(root, app):
    for name in inventory(root):
        path = app / FOLDER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source(root, name))
