#!/usr/bin/env python3
"""Build the client-free payload used by all macOS distribution formats."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
import check

REQUIRED = {"core/native_http.py", "core/native_runtime.py", "core/native_store.py", "core/desk_watch.py", "core/desk_client.py", "tests/local_http.py", "core/static/christmas.css",
            "core/static/workspace.html", "core/static/workspace.js", "core/static/workspace.css",
            "core/static/ticket.js", "core/static/ticket.css", "core/delivery_view.py",
            "core/settings.py", "core/serve.py", "install.sh", "bin/DANDORI",
            "packaging/launch_dandori.sh", "packaging/stage_runtime.py", "packaging/dandori.png"}
GENERATED = ("packaging/icon.png", "packaging/icon.icns")


def stage(root: Path, destination: Path, version: str) -> None:
    """Use exactly the inventory scanned by the release privacy check."""
    names = set(check.distribution_files(root))
    missing = REQUIRED - names
    if missing:
        raise ValueError("Missing tracked runtime files: " + ", ".join(sorted(missing)))
    files = []
    for name in sorted(names):
        path = Path(name)
        if path.parts[0] == "clients" and name != "clients/README.md":
            raise ValueError("A client workspace is tracked. Remove it from the index before packaging.")
        if (path.is_absolute() or ".." in path.parts or "\n" in name or "\r" in name
                or path.name in {"config.json", "board.json", "asks.json", "profile.md", "settings.local.json"}
                or {"state", "logs", "output", "tmp", "__pycache__"}.intersection(path.parts)):
            raise ValueError(f"Unexpected private or invalid path: {name!r}")
        if path.parts[0] in {".github", ".gitignore", "clients", "cortex.yaml", "desktop"}:
            continue
        src = root / path
        if src.is_symlink():
            if name not in {"CLAUDE.md", "GEMINI.md"} or os.readlink(src) != "AGENTS.md":
                raise ValueError(f"Unexpected symlink: {name}")
        if src.parent.resolve() != root.resolve() / path.parent or not src.is_file():
            raise ValueError(f"Missing or indirect build input: {name}")
        files.append(name)

    destination.mkdir(parents=True, exist_ok=False)
    digest = hashlib.sha256()
    for name in files + [f for f in GENERATED if (root / f).is_file() and f not in names]:
        src = root / name
        if name in GENERATED and src.is_symlink():
            raise ValueError(f"Unexpected icon symlink: {name}")
        dest = destination / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dest)
        digest.update(os.fsencode(name) + b"\0")
        digest.update(hashlib.sha256(src.read_bytes()).digest())
    (destination / "core/.bundle-files").write_text("\n".join(files) + "\n", encoding="utf-8")
    (destination / "core/.bundle-version").write_text(version + "\n", encoding="utf-8")
    (destination / "core/.bundle-revision").write_text(digest.hexdigest() + "\n", encoding="ascii")


if __name__ == "__main__":
    stage(ROOT, Path(sys.argv[1]), sys.argv[2])
