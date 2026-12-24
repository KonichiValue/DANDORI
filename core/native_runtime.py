"""Pin the verified native worker for an existing macOS delivery checkout.

The checkout still owns the service, plugin and scheduled jobs. Activation
only stages the next worker. It never restarts jobs, copies a client into an
application, or writes to the board.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

import credential_store
import io_util
import settings

BUNDLE = "app.dandori.native"
WORKER = Path("Contents/Helpers/DANDORI Engine.app/Contents/MacOS/dandori-store")
VAULT = WORKER.parents[1] / "Frameworks/libdandori_vault.dylib"
PROTOCOL = 1
ADAPTERS = ("native_store.py", "native_http.py", "workspace_app.py", "connector_auth.py",
            "connector_http.py", "calendar_sync.py", "serve_ai.py", "credential_store.py")
ASSETS = ("workspace.html", "workspace.css", "workspace.js", "workspace-themes.css",
          "ticket.css", "ticket.js", "kraken.css", "sakura.css", "ukiyoe.css", "christmas.css")


def directory():
    checkout = hashlib.sha256(os.fsencode(settings.REPO.resolve())).hexdigest()
    return Path.home() / "Library/Application Support/DANDORI/engines" / checkout


def _regular(path, limit):
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError("Invalid native engine file")
    return path.read_bytes()


def _check(command):
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=30, env={"PATH": "/usr/bin:/bin"})


def _requirement(team):
    if not isinstance(team, str) or not re.fullmatch("[0-9A-Z]{10}", team):
        raise ValueError("Expected an Apple Developer team ID")
    return f'anchor apple generic and certificate leaf[subject.OU] = "{team}"'


def verify_app(app, team):
    """Check identity and notarization before the installed worker can run."""
    app = Path(app).absolute()
    worker = app / WORKER
    if (app.suffix != ".app" or app.is_symlink()
            or any((app / part).resolve(strict=True) != app.resolve() / part for part in (WORKER, VAULT))):
        raise ValueError("Expected a complete native application")
    requirement = _requirement(team)
    info = plistlib.loads(_regular(app / "Contents/Info.plist", 1024 * 1024))
    if (info.get("DandoriLocalTest") or info.get("CFBundleIdentifier") != BUNDLE or info.get("DandoriProtocol") != PROTOCOL
            or info.get("CFBundleShortVersionString") != settings.version()):
        raise ValueError("This application does not match the delivery service")
    _check(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)])
    _check(["/usr/bin/codesign", "--verify", "--strict",
            "-R=" + requirement + f' and identifier "{BUNDLE}"', str(app)])
    _check(["/usr/sbin/spctl", "--assess", "--type", "execute", str(app)])
    _check(["/usr/bin/xcrun", "stapler", "validate", str(app)])
    for part in (WORKER, VAULT):
        _check(["/usr/bin/codesign", "--verify", "--strict", "-R=" + requirement, str(app / part)])
    verify_description(worker, info.get("DandoriEngineBuild"))
    return worker, info["DandoriEngineBuild"]


def _verify_worker(path, receipt):
    data = _regular(path, 128 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != receipt["sha256"]:
        raise ValueError("Native worker changed")
    _check(["/usr/bin/codesign", "--verify", "--strict",
            "-R=" + _requirement(receipt["team"]), str(path)])
    verify_description(path, receipt.get("build"))


def _verify_vault(path, receipt):
    data = _regular(path, 16 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != receipt["vault"]:
        raise ValueError("Native credential service changed")
    _check(["/usr/bin/codesign", "--verify", "--strict",
            "-R=" + _requirement(receipt["team"]), str(path)])


def verify_description(path, build):
    if not isinstance(build, str) or not re.fullmatch(
            re.escape(settings.version()) + r"(?:-(?:alpha|beta|rc)\.[0-9]+)?", build):
        raise ValueError("Unknown native build")
    output = subprocess.check_output([str(path), "--describe"], env={}, timeout=5,
                                     stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    description = json.loads(output)
    assets = hashlib.sha256()
    for name in ASSETS:
        assets.update((settings.STATIC / name).read_bytes())
    host = hashlib.sha256()
    for name in ADAPTERS:
        host.update(hashlib.sha256((Path(__file__).parent / name).read_bytes()).digest())
    if (not isinstance(description, dict) or description.get("build") != build
            or description.get("host") != host.hexdigest()
            or description.get("version") != settings.version() or description.get("protocol") != PROTOCOL
            or description.get("assets") != assets.hexdigest()):
        raise ValueError("Native engine, service code or workspace assets differ")


_UNCONDITIONAL = object()


def stage(app, team, *, expected_previous=_UNCONDITIONAL):
    """When switching an existing app, refuse changes made during verification."""
    worker, build = verify_app(app, team)
    data = _regular(worker, 128 * 1024 * 1024)
    vault_data = _regular(Path(app) / VAULT, 16 * 1024 * 1024)
    receipt = {"sha256": hashlib.sha256(data).hexdigest(), "team": team,
               "vault": hashlib.sha256(vault_data).hexdigest(), "build": build}
    root = directory()
    if root.is_symlink():
        raise ValueError("Unexpected engine directory")
    io_util.ensure_private_dir(root)
    with io_util.file_lock(root / "activation.lock"):
        if expected_previous is not _UNCONDITIONAL:
            marker = root / "active.json"
            previous = _regular(marker, 1024) if marker.exists() or marker.is_symlink() else None
            if previous != expected_previous:
                raise ValueError("Native engine registration changed during verification")
        # A running service can continue spawning its original helper during
        # an update. Only the next service start sees the new receipt.
        candidate = root / receipt["sha256"]
        if not candidate.exists():
            io_util.atomic_write_bytes(candidate, data, mode=0o500)
        vault = root / (receipt["vault"] + ".dylib")
        if not vault.exists():
            io_util.atomic_write_bytes(vault, vault_data, mode=0o500)
        _verify_worker(candidate, receipt)
        _verify_vault(vault, receipt)
        # Reject an incompatible library before replacing a working registration.
        credential_store._library(vault)
        encoded = json.dumps(receipt).encode()
        io_util.atomic_write_bytes(root / "active.json", encoded)
        return encoded


def selected(*, load_vault=False):
    root = directory()
    marker = root / "active.json"
    if not marker.exists() and not marker.is_symlink():
        return None
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError("Untrusted native engine directory")
    receipt = json.loads(_regular(marker, 1024))
    if (not isinstance(receipt, dict)
            or any(not isinstance(receipt.get(k), str) or not re.fullmatch("[a-f0-9]{64}", receipt[k])
                   for k in ("sha256", "vault"))):
        raise ValueError("Invalid native engine registration")
    worker = root / receipt["sha256"]
    vault = root / (receipt["vault"] + ".dylib")
    _verify_worker(worker, receipt)
    _verify_vault(vault, receipt)
    if load_vault:
        credential_store._NATIVE = credential_store._library(vault)
    return worker


def activate():
    if sys.platform != "darwin" or getattr(sys, "frozen", False):
        return False
    path = selected(load_vault=True)
    if path is None:
        return False
    sys._dandori_store = path
    return True


def main():
    if sys.platform != "darwin":
        raise SystemExit("The managed delivery service runs on macOS.")
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--stage", type=Path, metavar="SIGNED_APP")
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--disable", action="store_true")
    parser.add_argument("--team")
    args = parser.parse_args()
    if args.stage:
        stage(args.stage, args.team)
    elif args.disable:
        root = directory()
        if root.is_symlink():
            raise ValueError("Unexpected engine directory")
        if root.is_dir():
            with io_util.file_lock(root / "activation.lock"):
                (root / "active.json").unlink(missing_ok=True)
    print("Next service start will use", "the verified Rust worker" if selected() else "the source backend")


if __name__ == "__main__":
    main()
