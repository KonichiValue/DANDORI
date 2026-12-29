"""Update the registered user's app, verified engine and matching delivery files.

The UI supplies no path, URL, key, command or release identifier. Only a
signed stable release from the configured public channel is eligible.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_verified as inst
from install_verified import require, runtime, io_util
import managed_payload as payload
import sparkle

NS = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
LIMIT = 200 * 1024 * 1024


def verify(data, signature):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(sparkle.PUBLIC_KEY, validate=True))
    key.verify(base64.b64decode(signature, validate=True), data)


def offer(raw, current):
    # Sparkle signs the prefix up to its signature comment. Check the exact
    # byte length and signature before parsing even a single XML element.
    marker = b"<!-- sparkle-signatures:"
    xml, sep, trailer = raw.partition(marker)
    match = re.fullmatch(rb"\s*edSignature: ([A-Za-z0-9+/=]+)\s+length: (\d+)\s*-->\s*", trailer)
    require(sep and match and int(match[2]) == len(xml) and len(raw) <= 65536)
    verify(xml, match[1])
    channel = ET.fromstring(xml).find("channel")
    require(channel is not None and channel.findtext(NS+"bundleIdentifier") == runtime.BUNDLE)
    item, = channel.findall("item")
    build = item.findtext(NS+"version")
    version = item.findtext(NS+"shortVersionString")
    require(re.fullmatch(r"[1-9][0-9]{0,9}", build) and int(build) > int(current))
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version))
    enclosure, = item.findall("enclosure")
    url = sparkle.FEED.split("/latest/")[0] + f"/download/v{version}/DANDORI-{version}-notarized.zip"
    length = int(enclosure.get("length"))
    require(0 < length <= LIMIT and enclosure.get("url") == url)
    return version, build, url, length, enclosure.attrib[NS+"edSignature"]


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        require(dest.scheme == "https" and dest.netloc in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"})
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, limit):
    with build_opener(ProxyHandler({}), Redirect()).open(url, timeout=45) as response:
        data = response.read(limit + 1)
        require(0 < len(data) <= limit)
        return data


def files(app):
    folder = app / payload.FOLDER
    require(folder.is_dir() and folder.resolve() == folder)
    result = {}
    for path in folder.rglob("*"):
        require(not path.is_symlink())
        if not path.is_dir():
            name = path.relative_to(folder).as_posix()
            result[name] = payload.source(folder, name)
    require(payload.HELPERS.issubset(result) and "core/settings.py" in result)
    return result


def plan(root, old, new):
    # Retiring files and incompatible layouts need a deliberate migration.
    require(old.keys() <= new.keys(), "A service migration is required.")
    changes = {}
    for name, data in new.items():
        path = root / name
        require(payload.allowed(name) and path.resolve() == path and path.parent.is_dir())
        if name in old:
            require(payload.source(root, name) == old[name], "Local service edits need review.")
        else:
            require(not path.exists() and not path.is_symlink())
        if old.get(name) != data:
            changes[name] = (old.get(name), data)
    return changes


@contextmanager
def transition(root, backup, changes):
    written = []

    def restore():
        while written:
            name, mode = written.pop()
            before, after = changes[name]
            path = root / name
            require(payload.source(root, name) == after, "File changed during rollback.")
            if before is None:
                path.unlink()
            else:
                io_util.atomic_write_bytes(path, before, mode=mode)

    try:
        for name, (before, after) in changes.items():
            path = root / name
            if before is None:
                mode = 0o700 if name.endswith(".sh") else 0o600
                with path.open("xb") as out:
                    out.write(after)
                written.append((name, mode))
                path.chmod(mode)
            else:
                mode = stat.S_IMODE(path.stat().st_mode) & 0o777
                saved = backup / name
                saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                require(payload.source(root, name) == before)
                io_util.atomic_write_bytes(saved, before, mode=mode)
                io_util.atomic_write_bytes(path, after, mode=mode)
                written.append((name, mode))
        yield restore
    except BaseException:
        restore()
        raise


def report(phase):
    io_util.atomic_write_text(runtime.directory() / "upgrade-status", phase)


def idle(owner, old=None):
    identity, state = owner.status(idle=True)
    require(old is None or old == identity)
    inst.require_idle(state, native=True)
    return identity


def wait_for_close(owner, target, build):
    """Withdraw a restart offer if work resumes before the window closes."""
    phase = None
    for _ in range(180):
        try:
            identity = idle(owner)
        except inst.Stop as exc:
            current = "waiting" if str(exc) == inst.BUSY else "check-sync"
        else:
            require(identity[2] == build)
            current = "ready"
            try:
                inst.check_closed(target)
            except inst.Stop:
                pass
            else:
                return identity
        if current != phase:
            report(current)
            phase = current
        time.sleep(3)
    raise inst.Stop("The workspace is busy.")


def failure_phase():
    """Only expose fixed phase names. Command output can include private paths."""
    try:
        last = runtime._regular(runtime.directory() / "upgrade-status", 64).decode("ascii")
    except (OSError, ValueError):
        return "failed"
    return {"starting": "failed-local", "downloading": "failed-download",
            "verifying": "failed-verification", "installing": "failed-install",
            "waiting": "failed-busy", "ready": "failed-close",
            "check-sync": "failed-sync"}.get(last, "failed")


def upgrade():
    require(sys.platform == "darwin" and os.getuid() != 0)
    home = Path.home()
    target = home / "Applications/DANDORI.app"
    root = runtime.directory()
    require(target.resolve() == target and root.resolve() == root)
    owner = inst.Owner.discover(home)
    previous = inst.receipt(root)
    require(previous and runtime.selected() is not None)
    team = json.loads(previous)["team"]
    runtime.verify_app(target, team)
    info = inst.bundle(target)
    require(info["SUPublicEDKey"] == sparkle.PUBLIC_KEY and info["SUFeedURL"] == sparkle.FEED)
    old = files(target)
    plan(inst.ROOT, old, old)
    report("downloading")
    version, build, url, size, signature = offer(download(sparkle.FEED, 65536), info["CFBundleVersion"])
    require(tuple(map(int, version.split("."))) > tuple(map(int, inst.settings.version().split("."))))
    data = download(url, size)
    require(len(data) == size)
    verify(data, signature)
    report("verifying")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".dandori-download-") as tmp:
        archive = Path(tmp) / "update.zip"
        archive.write_bytes(data)
        candidate = Path(tmp) / "DANDORI.app"
        inst.command("/usr/bin/ditto", "-x", "-k", str(archive), tmp)
        requirement = runtime._requirement(team) + ' and identifier "' + runtime.BUNDLE + '"'
        runtime._check(["/usr/bin/codesign","--verify","--deep","--strict","-R="+requirement,str(candidate)])
        runtime._check(["/usr/sbin/spctl","--assess","--type","execute",str(candidate)])
        runtime._check(["/usr/bin/xcrun","stapler","validate",str(candidate)])
        new_info = inst.bundle(candidate)
        require(new_info["CFBundleVersion"] == build and new_info["CFBundleShortVersionString"] == version
                and new_info["SUPublicEDKey"] == sparkle.PUBLIC_KEY and new_info["SUFeedURL"] == sparkle.FEED)
        new = files(candidate)
        plan(inst.ROOT, old, new)
        # Run compatibility tests isolated from the live checkout before closing the window.
        verify_script = candidate / payload.FOLDER / "desktop/verify_signed.py"
        subprocess.run([sys.executable, "-B", "-E", "-s", str(verify_script), str(candidate), "--team", team],
                       cwd=verify_script.parent, check=True, timeout=240)
        report("waiting")
        old_owner = wait_for_close(owner, target, info["DandoriEngineBuild"])
        with io_util.file_lock(root / "install.lock", blocking=False):
            require(inst.check_current(target, team, build) == info and inst.receipt(root) == previous)
            backup = Path(tempfile.mkdtemp(prefix=".dandori-rollback-", dir=target.parent))
            io_util.atomic_write_bytes(backup / "active.json", previous)
            standby = backup / "DANDORI.app"
            candidate.rename(standby)
            report("installing")
            changes = plan(inst.ROOT, old, new)
            idle(owner, old_owner)
            with transition(inst.ROOT, backup / "checkout", changes) as restore:
                importlib.invalidate_caches()
                importlib.reload(inst.settings)
                require(inst.settings.version() == version and inst.Owner.discover(home) == owner)
                inst.cutover(owner, root, target, standby, team, version, old_owner, previous,
                             restore_files=restore)
    report("installed")


if __name__ == "__main__":
    os.umask(0o077)
    # launchctl may start us before the submitting process releases its lock.
    # Wait for that handoff. An already handled request must never run again.
    with io_util.file_lock(runtime.directory() / "upgrade.lock"):
        if runtime._regular(runtime.directory() / "upgrade-status", 64) != b"starting":
            sys.exit(0)
        try:
            upgrade()
        except Exception:
            report(failure_phase())
            raise
        finally:
            app = Path.home() / "Applications/DANDORI.app"
            if app.is_dir():
                subprocess.run(["/usr/bin/open", str(app)], check=False)
