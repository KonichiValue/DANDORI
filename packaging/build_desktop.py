#!/usr/bin/env python3
"""Freeze a client-free desktop preview, using native Python on each target OS.

    python -m pip install pyinstaller==6.19.0 tzdata cryptography
    python packaging/build_desktop.py [--http-smoke]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
import check
import settings

_ASSETS = {"LICENSE", "packaging/icon-192.png", "packaging/icon-512.png", "packaging/dandori.png",
           "packaging/desktop.py", "packaging/desktop.spec"}


def stage(destination: Path) -> None:
    """Freeze only release-inventory modules and resources from an isolated tree."""
    errors = check.tracked_files_are_generic()
    if errors:
        raise SystemExit("Privacy check failed. Run core/check.py for local details.")
    copied = set()
    for name in check.distribution_files(ROOT):
        path = Path(name)
        if not (name in _ASSETS or
                (path.parent == Path("core") and path.suffix == ".py") or
                (path.parent in {Path("core") / f for f in ("prompts", "setup", "static", "scripts")}
                 and path.suffix in {".sh", ".html", ".json", ".md", ".css", ".js", ".svg"})):
            continue
        source = ROOT / path
        if (path.is_absolute() or ".." in path.parts or source.is_symlink()
                or source.resolve() != source or path.name in {"config.json", "board.json", "profile.md"}):
            raise SystemExit(f"Invalid desktop input {name!r}")
        dest = destination / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        copied.add(name)
    required = _ASSETS | {"core/settings.py", "core/serve.py", "core/credential_store.py",
                          "core/static/christmas.css", "core/desk_client.py", "core/workspace_transfer.py",
                          "core/workspace_app.py", "core/workspace_store.py", "core/native_store.py", "core/native_http.py", "core/native_runtime.py", "core/workspace_ai.py",
                          "core/static/workspace.html", "core/static/workspace.css", "core/static/workspace.js", "core/static/workspace-themes.css",
                          "core/static/kraken.css", "core/static/ukiyoe.css", "core/static/sakura.css",
                          "core/connectors.py", "core/connector_http.py", "core/connector_auth.py",
                          "core/release_updates.py"}
    if shutil.which("node"):
        for path in sorted((destination / "core" / "static").glob("*.js")):
            subprocess.run(["node", "--check", str(path)], cwd=destination, check=True)
    if required - copied:
        raise SystemExit("Missing desktop inputs " + ", ".join(sorted(required - copied)))


def make_icon(destination: Path) -> None:
    """Use packaged platform icons even when building on a clean machine."""
    mac = destination.suffix == ".icns"
    asset = ROOT / "packaging" / ("dock.icns" if mac else "dandori.ico")
    signature = b"icns" if mac else b"\x00\x00\x01\x00"
    if asset.is_symlink() or not asset.read_bytes().startswith(signature):
        raise ValueError("Invalid application icon")
    shutil.copyfile(asset, destination)


def build(out: Path, http_smoke: bool) -> None:
    if sys.platform not in ("win32", "darwin"):
        raise SystemExit("Build on a native macOS or Windows host.")
    if out.exists():
        raise SystemExit("Use a fresh output path. Existing builds are never overwritten.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".freeze-") as tmp:
        base = Path(tmp).resolve()
        stage(base)
        dest = base / "dist"
        native = sys.platform == "darwin"
        icon = base / ("DANDORI.icns" if native else "DANDORI.ico")
        make_icon(icon)
        (base / "version.txt").write_text(settings.version(), encoding="utf-8")
        # The spec lives at the staging root so all analysis paths stay relative.
        (base / "packaging" / "desktop.spec").rename(base / "desktop.spec")
        args = [sys.executable, "-I", "-m", "PyInstaller", "--noconfirm",
                "--log-level", "WARN", "desktop.spec"]
        if native:
            payload = dest / "DANDORI Preview.app"
            launcher = payload / "Contents" / "MacOS" / "DANDORI"
        else:
            payload = dest / "DANDORI"
            launcher = payload / "DANDORI.exe"
        env = dict(os.environ, PYINSTALLER_CONFIG_DIR=str(base / ".cache"))
        subprocess.run(args, cwd=base, env=env, check=True)
        subprocess.run([str(launcher), "--self-test-http" if http_smoke else "--self-test"],
                       cwd=base, check=True, timeout=60, env=dict(os.environ, PYTHONTZPATH=""))
        out.mkdir()
        shutil.move(str(payload), str(out / payload.name))
        print(f"Verified {out / payload.name} ({settings.version_label()})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "desktop")
    parser.add_argument("--http-smoke", action="store_true")
    args = parser.parse_args()
    build(args.output.resolve(), args.http_smoke)
