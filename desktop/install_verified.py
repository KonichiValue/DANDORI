"""Install a signed native Mac release for an existing managed delivery desk.

Only the app and its private engine registration change. Existing checkout,
profile, client state and LaunchAgents stay in place. A rollback restores the
previous app and selected worker. It cannot reconstruct older checkout code.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[: 0] = [str(HERE), str(ROOT / "packaging"), str(ROOT / "core")]
import desktop as launcher
import io_util
import native_runtime as runtime
import package
import settings
import verify_signed

CLASSIC = "com.octoenergy.dandori"
LABEL = "com.DANDORI.serve"
BUSY = "Wait for open edits, sign-in and background checks to finish."
STALE = "The registered desk changed or is stale. Recheck the original desk first."


class Stop(RuntimeError):
    pass


def require(condition, message=STALE):
    if not condition:
        raise Stop(message)


def command(*args, allow_empty=False):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
                            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
    if result.returncode:
        if allow_empty and result.returncode == 1 and not result.stdout and not result.stderr:
            return ""
        raise Stop("A required macOS verification or service command failed.")
    return result.stdout.decode("utf-8", errors="replace")


def bundle(app):
    require(not app.is_symlink() and app.is_dir(), "Expected the original DANDORI app.")
    info = plistlib.loads(runtime._regular(app / "Contents/Info.plist", 1024*1024))
    require(isinstance(info, dict))
    # The signed AppleScript launcher predates the compiled Mac launcher.
    allowed = ("DANDORI", "applet") if info.get("CFBundleIdentifier") == CLASSIC else ("DANDORI",)
    require(info.get("CFBundleExecutable") in allowed, "Unrecognized DANDORI executable.")
    return info


def check_closed(app):
    exe = app / "Contents/MacOS" / bundle(app)["CFBundleExecutable"]
    require(exe.is_file() and not exe.is_symlink() and exe.resolve() == app.resolve() / "Contents/MacOS" / exe.name)
    # Look up the actual file. A process-name filter would miss a running applet.
    require(not command("/usr/sbin/lsof", "-t", str(exe), allow_empty=True),
            "Close the DANDORI app window before upgrading. Leave the registered service running.")


def check_current(app, team, build):
    info = bundle(app)
    require(info.get("CFBundleIdentifier") in (CLASSIC, runtime.BUNDLE))
    if info["CFBundleIdentifier"] == runtime.BUNDLE:
        previous = info.get("CFBundleVersion")
        require(isinstance(previous, str) and previous.isdigit() and int(previous) < int(build),
                "Installing the same or an older native build is not supported.")
    requirement = runtime._requirement(team) + f' and identifier "{info["CFBundleIdentifier"]}"'
    try:
        runtime._check(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)])
        runtime._check(["/usr/bin/codesign", "--verify", "--strict", "-R=" + requirement, str(app)])
    except subprocess.CalledProcessError as exc:
        raise Stop("The installed app did not pass the signature and team checks. It was left in place.") from exc
    check_closed(app)
    return info


def check_release(app, team):
    info = bundle(app)
    build = info.get("DandoriEngineBuild")
    expected = json.loads((HERE / "tauri.conf.json").read_bytes())["version"]
    require(build == expected == settings.version() == info.get("CFBundleShortVersionString")
            and isinstance(build, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", build)
            and info.get("CFBundleVersion") == package.MAC_BUILD,
            "Only the final release matching this checkout and build can be installed.")
    verify_signed.verify(app, team)
    return build


def require_idle(state, *, native=False, fresh=True):
    require(isinstance(state, dict) and state.get("desktop") is not True)
    if native:
        require(state.get("can_restart") is True, BUSY)
    require(state.get("state") in ("idle", "done") and state.get("live") == {}
            and state.get("asks") == {}, BUSY)
    for name in ("calendar", "scout", "repair", "db", "health"):
        part = state.get(name, {})
        require(isinstance(part, dict) and part.get("state") not in
                ("running", "signing_in", "pending", "queued", "starting", "connecting"), BUSY)
    if fresh:
        checked = state.get("checked_epoch")
        interval = state.get("auto_mins")
        require(type(checked) is int and type(interval) is int and interval >= 0)
        age = time.time() - checked
        interval = interval or 40
        require(state.get("sync_tone") == "ok" and state.get("calendar_late") is False
                and -60 <= age < 60*(interval + 5),
                "The last sync or calendar check is stale. Check sync in the existing desk and retry.")


@dataclass(frozen=True)
class Owner:
    home: Path
    marker: Path
    port: int
    plist_hash: str
    label: str

    @classmethod
    def discover(cls, home):
        owner = launcher.managed_session(home)
        require(owner is not None, "A managed delivery desk is required for this installer.")
        marker, port = owner
        path = home / "Library/LaunchAgents" / (LABEL + ".plist")
        raw = runtime._regular(path, 65536)
        config = plistlib.loads(raw)
        require(config["ProgramArguments"][1] == str(ROOT / "core/serve.py")
                and config.get("KeepAlive") is True and marker.parent == settings.STATE_DIR
                and port == settings.port() and marker.parent.resolve() == marker.parent
                # Compare directory entries so the canonical name does not
                # match its lowercase alias on case-insensitive APFS.
                and [p.name for p in path.parent.iterdir()
                     if p.name.casefold() == path.name.casefold()] == [path.name],
                "Only the active checkout with one managed delivery service can be upgraded.")
        return cls(home, marker, port, hashlib.sha256(raw).hexdigest(), f"gui/{os.getuid()}/{LABEL}")

    def pid(self):
        require(self == Owner.discover(self.home))
        result = command("/bin/launchctl", "print", self.label)
        found = re.search(r"(?m)^\s*pid = (\d+)\s*$", result)
        require(found and str(ROOT / "core/serve.py") in result)
        return int(found[1])

    def status(self, *, idle=False, expected=None, workspace=False):
        pid = self.pid()
        listeners = command("/usr/sbin/lsof", "-nP", "-t", "-a", f"-iTCP@127.0.0.1:{self.port}", "-sTCP:LISTEN").split()
        require(len(listeners) == 1 and listeners[0].isdigit())
        if listeners[0] != str(pid):
            # A native listener is a direct child of the launchd owner.
            parent = command("/bin/ps", "-p", listeners[0], "-o", "ppid=").strip()
            require(parent == str(pid))
        marker = json.loads(runtime._regular(self.marker, 4096))
        require(isinstance(marker, dict) and marker.get("port") == self.port and isinstance(marker.get("key"), str) and marker["key"])
        boot = hashlib.blake2s(marker["key"].encode(), digest_size=4).hexdigest()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            def fetch(route, headers):
                conn.request("GET", route, headers=headers)
                with conn.getresponse() as res:
                    require(res.status == 200)
                    raw = res.read(2*1024*1024 + 1)
                    require(len(raw) <= 2*1024*1024)
                    return raw, res.getheader("X-Dandori-Build"), res.getheader("X-Dandori-Host")
            raw, build, host = fetch("/api/status", {})
            state = json.loads(raw)
            require(isinstance(state, dict) and isinstance(state.get("boot"), str)
                    and state["boot"].isascii() and hmac.compare_digest(state["boot"], boot))
            require((host == "rust" and build) or (host is None and build is None))
            if expected is not None:
                require(build == expected)
            if idle and build:
                # Never send a session key after a reconnect to an unknown listener.
                require(conn.sock is not None)
                conn.auto_open = False
                raw, current, host = fetch("/api/status?install=1", {"X-Desk-Key": marker["key"]})
                state = json.loads(raw)
                require(current == build and host == "rust" and isinstance(state, dict) and state.get("boot") == boot)
            if workspace:
                raw, current, host = fetch("/workspace", {})
                require(current == build and host == "rust" and b'id="split"' in raw)
            require(pid == self.pid())
            return (pid, boot, build), state
        finally:
            conn.close()

    def restart(self, pid):
        require(self.pid() == pid)
        # Only signal the known launchd label. KeepAlive brings up the next
        # owner. Never bootstrap another scheduler or force-kill a process.
        command("/bin/launchctl", "kill", "SIGTERM", self.label)

    def wait(self, old, expected):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                current, _ = self.status(expected=expected, workspace=bool(expected))
                if current[2] == expected and current[0] != old[0] and current[1] != old[1]:
                    return
            except (OSError, ValueError, Stop, http.client.HTTPException, subprocess.SubprocessError):
                pass
            time.sleep(.45)
        raise Stop("The registered service did not confirm the expected build.")


@contextmanager
def idle_locks(state):
    # Hold existing writer locks only. Never create or truncate client files.
    with ExitStack() as stack:
        for name in ("board.lock", "refresh.lock"):
            path = state / name
            if not path.exists() and not path.is_symlink():
                continue
            require(path.is_file() and not path.is_symlink(), BUSY)
            fd = os.open(path, os.O_RDONLY|os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            try:
                io_util.lock_fd(fd, blocking=False)
            except BlockingIOError:
                raise Stop(BUSY) from None
            require(os.path.samestat(os.fstat(fd), path.stat()), BUSY)
            if name == "refresh.lock":
                raw = os.read(fd, 256).strip()
                if raw:
                    pid = raw.split()[0]
                    require(pid.isdigit() and int(pid) > 0, BUSY)
                    try:
                        os.kill(int(pid), 0)
                    except ProcessLookupError:
                        pass
                    else:
                        raise Stop(BUSY)
        yield


def swap(a, b):
    # Both bundles are on the destination volume. Atomic exchange never
    # leaves the installed path empty, even if a process crashes mid-switch.
    libc = ctypes.CDLL(None, use_errno=True)
    exchange = libc.renamex_np
    exchange.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    exchange.restype = ctypes.c_int
    if exchange(os.fsencode(a), os.fsencode(b), 2) != 0:  # RENAME_SWAP
        raise OSError(ctypes.get_errno(), "Could not exchange application bundles.")


def receipt(root):
    marker = root / "active.json"
    if not marker.exists() and not marker.is_symlink():
        return None
    return runtime._regular(marker, 1024)


def restore_receipt(root, previous, staged):
    with io_util.file_lock(root / "activation.lock", blocking=False):
        require(receipt(root) == staged, "Registration changed during rollback. Check the backup.")
        if previous is None:
            (root / "active.json").unlink(missing_ok=True)
        else:
            io_util.atomic_write_bytes(root / "active.json", previous)


def install(app, team):
    require(sys.platform == "darwin" and os.getuid() != 0, "Run as the signed-in Mac user.")
    home = Path.home()
    target = home / "Applications/DANDORI.app"
    require(target.parent.resolve() == target.parent and target.parent.is_dir()
            and app.suffix == ".app" and not app.is_symlink()
            and not target.is_relative_to(app.resolve())
            and not app.resolve().is_relative_to(target))
    require(bundle(app).get("CFBundleIdentifier") == runtime.BUNDLE,
            "Choose a signed native DANDORI release.")
    owner = Owner.discover(home)
    prior_info = check_current(target, team, package.MAC_BUILD)
    root = runtime.directory()
    require(not root.is_symlink() and root.resolve() == root)
    io_util.ensure_private_dir(root)
    with io_util.file_lock(root / "install.lock", blocking=False):
        backup = Path(tempfile.mkdtemp(prefix=".dandori-rollback-", dir=target.parent))
        candidate = backup / "DANDORI.app"
        try:
            command("/usr/bin/ditto", "--rsrc", "--extattr", str(app.absolute()), str(candidate))
            build = check_release(candidate, team)
            previous = receipt(root)
            if previous is not None:
                require(runtime.selected() is not None)
                io_util.atomic_write_bytes(backup / "active.json", previous)
            else:
                io_util.atomic_write_text(backup / "source", "No prior native registration.\n")
            old, state = owner.status(idle=True)
            require_idle(state, native=bool(old[2]))
            require(old[2] == (json.loads(previous)["build"] if previous else None))
            require(prior_info == bundle(target))
            if prior_info["CFBundleIdentifier"] == runtime.BUNDLE:
                require(old[2] == prior_info.get("DandoriEngineBuild"))
        except BaseException:
            shutil.rmtree(backup, ignore_errors=True)
            raise
        cutover(owner, root, target, candidate, team, build, old, previous)
        return backup


def cutover(owner, root, target, candidate, team, build, old, previous, *, restore_files=None):
    armed = exchanged = False
    try:
        require(receipt(root) == previous)
        staged = runtime.stage(candidate, team, expected_previous=previous)
        armed = True
        require(staged and json.loads(staged)["build"] == build)
        current, state = owner.status(idle=True)
        require(current == old)
        require_idle(state, native=bool(old[2]))
        check_closed(target)
        with idle_locks(owner.marker.parent), io_util.file_lock(root / "activation.lock", blocking=False):
            current, state = owner.status()
            require(current == old)
            require_idle(state)
            require(receipt(root) == staged)
            swap(target, candidate)
            exchanged = True
            owner.restart(old[0])
            owner.wait(old, build)
    except BaseException as failure:
        try:
            if armed:
                restore_receipt(root, previous, staged)
        finally:
            if restore_files:
                restore_files()
            if exchanged:
                swap(target, candidate)
        if exchanged:
            # A failed launch can already be cycling under KeepAlive. The
            # original registration is in place for its next retry.
            try:
                current, state = owner.status(idle=True)
            except (OSError, ValueError, Stop, http.client.HTTPException, subprocess.SubprocessError):
                owner.wait(old, old[2])
            else:
                if current[2] != old[2]:
                    try:
                        require_idle(state, native=bool(current[2]), fresh=False)
                    except Stop:
                        raise Stop("Restored the previous app and worker selection. "
                                   "The running service is busy. Restart it once idle.") from None
                    with idle_locks(owner.marker.parent):
                        owner.restart(current[0])
                        owner.wait(current, old[2])
            raise Stop("Upgrade failed. Restored the previous app and worker selection.") from failure
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--team", required=True)
    args = parser.parse_args()
    try:
        backup = install(args.app, args.team)
    except (Stop, OSError, ValueError, KeyError, TypeError, OverflowError, http.client.HTTPException,
            subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        parser.error(str(exc) if isinstance(exc, Stop) else
                     "Verification or installation failed. Check the original app and registration.")
    print(f"Managed startup verified. Previous app and engine selection saved in {backup}.")


if __name__ == "__main__":
    main()
