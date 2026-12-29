"""Native update services only. No update URL, trust key or executable comes from the UI."""
from __future__ import annotations

import base64
import ctypes
from contextlib import contextmanager
from pathlib import Path
import plistlib
import re
import sys
import threading
import time
from urllib.parse import urlsplit

STANDALONE_ID = "app.dandori.desktop.preview"

_guard = threading.RLock()
_editors = set()
_editor_versions = {}
_bridge = None
_entered = 0
_draining = False
_failure = False


@contextmanager
def operation():
    """Count in-flight work. Never start a mutation while an installer is taking over."""
    global _entered
    with _guard:
        allowed = not _draining
        if allowed:
            _entered += 1
    try:
        yield allowed
    finally:
        if allowed:
            with _guard:
                _entered -= 1


def editor(tab, dirty, version=None):
    if not isinstance(tab, str) or not re.fullmatch(r"[a-zA-Z0-9-]{12,64}", tab) or type(dirty) is not bool:
        raise ValueError("Invalid editor state")
    if version is not None and (type(version) is not int or version < 1):
        raise ValueError("Invalid editor revision")
    with _guard:
        if tab in _editor_versions and (version is None or version <= _editor_versions[tab]):
            return
        if dirty:
            if _draining:
                raise ValueError("DANDORI is restarting. Reopen the app before editing.")
            _editors.add(tab)
        else:
            _editors.discard(tab)
        if version is not None:
            _editor_versions[tab] = version


def _authorizing():
    """An OAuth callback outlives the request that opened the browser."""
    import connector_auth
    now = time.monotonic()
    for key, grant in list(connector_auth._pending.items()):
        # The native helper allows 15 more seconds for an exchange started
        # just before expiry. Do not let a stale listener prevent quit forever.
        if now < grant.deadline + 15:
            return True
        lock = connector_auth._locks.get(key)
        if lock is not None:
            if not lock.acquire(blocking=False):
                return True  # An exchange may still be committing to the OS vault.
            lock.release()
    return False


def can_stop():
    """Also consulted by explicit Quit. Fail closed during uncertain status."""
    import settings
    import serve
    import serve_agent
    import workspace_app
    try:
        with _guard:
            if (_entered or _editors or serve_agent.procs or serve_agent.asks_running
                    or not serve.ask_queue.empty() or serve.job["state"] in {"running", "signing_in"}
                    or serve.lock_held() or serve.cal["state"] == "running"
                    or serve.scout_state["state"] == "running" or workspace_app._inflight
                    or _authorizing()):
                return False
            if (settings.STATE_DIR / "workspace.sqlite3").is_file():
                if workspace_app.store().has_active_checks(int(time.time())):
                    return False
            return True
    except Exception:
        return False


def draining():
    return _draining


def begin_shutdown():
    """Reserve termination and block new writes in the same critical section."""
    global _draining
    with _guard:
        if _draining or can_stop():
            _draining = True
            return True
    return False


def _stop():
    return int(begin_shutdown())


def _msix():
    if sys.platform != "win32":
        return False
    try:
        size = ctypes.c_uint32()
        # ERROR_INSUFFICIENT_BUFFER indicates Windows has assigned this package an identity.
        return ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(size), None) == 122
    except (OSError, AttributeError):
        return False


def status():
    import settings
    info = {"version": settings.version_label(), "mode": "manual"}
    if _bridge:
        flags = _bridge.dandoriStatus()
        info.update(mode="sparkle", automatic=bool(flags & 4), ready=bool(flags & 1), waiting=bool(flags & 8))
    elif _failure:
        info.update(mode="unavailable")
    elif _msix():
        info.update(mode="windows")
    return info


def managed(action):
    """Only the registered native service may start its fixed, independent updater."""
    import os
    import subprocess
    import native_runtime
    import settings
    import io_util
    if sys.platform != "darwin" or getattr(sys, "frozen", False) or not getattr(sys, "_dandori_store", None):
        raise ValueError("Managed updates require the registered Mac service.")
    root = native_runtime.directory()
    record = root / "upgrade-status"
    try:
        phase = ""
        if record.exists() and time.time() - record.stat().st_mtime < 1200:
            phase = native_runtime._regular(record, 64).decode("ascii")
        if action == "managedStatus":
            return {"phase": phase, "idle": phase == "ready" and can_stop()}
        if not can_stop():
            raise ValueError("Save edits and finish running checks before installing.")
        script = settings.REPO / "desktop/managed_update.py"
        if script.resolve(strict=True) != script or root.resolve(strict=True) != root:
            raise ValueError("Check the managed installation.")
        # The installer must survive the restart of the service that requested it.
        # Never forward client settings, credentials or a path from the request.
        with io_util.file_lock(root / "upgrade.lock", blocking=False):
            # A second window can acquire the lock before launchd starts the helper.
            if (record.exists() and time.time() - record.stat().st_mtime < 45
                    and native_runtime._regular(record, 64) == b"starting"):
                raise ValueError("The updater is already starting.")
            io_util.atomic_write_text(record, "starting")
            subprocess.run(["/bin/launchctl", "submit", "-l", "app.dandori.upgrade." + str(os.getpid()),
                            "--", sys.executable, "-I", "-B", str(script)], timeout=10, check=True,
                           stdin=subprocess.DEVNULL, capture_output=True,
                           env={"HOME":str(Path.home()), "PATH":"/usr/bin:/bin:/usr/sbin:/sbin"})
        return {"phase":"starting"}
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Unable to start the managed updater. Check for another installation.") from exc


def command(body):
    action = body.get("action")
    if action in ("managedStart", "managedStatus") and set(body) == {"action"}:
        return managed(action)
    if action == "editor":
        editor(body.get("tab"), body.get("dirty"), body.get("version"))
        return {"ok": True}
    if action == "status":
        return status()
    if not _bridge:
        raise ValueError("No signed update channel is configured for this build.")
    if action == "check" and status()["ready"]:
        _bridge.dandoriAction(1)
    elif action == "automatic" and type(body.get("enabled")) is bool:
        _bridge.dandoriAction(2 if body["enabled"] else 3)
    else:
        raise ValueError("Wait for the current update check to finish.")
    return {"ok": True}


def configuration(feed, key):
    """One channel policy for both packaging and startup."""
    if not isinstance(feed, str) or not feed.startswith("https://") or not isinstance(key, str):
        raise ValueError("Invalid update feed or key.")
    url = urlsplit(feed)
    if (not url.hostname or url.port == 0 or url.netloc.endswith(":")
            or url.username is not None or "?" in feed or "#" in feed
            or not url.path.endswith(".xml") or any(not c.isprintable() or c.isspace() or c == "\\" for c in feed)):
        raise ValueError("Supply a permanent HTTPS appcast URL with no credentials or query.")
    if len(base64.b64decode(key, validate=True)) != 32:
        raise ValueError("Supply the public Sparkle signing key.")
    return dict(SUFeedURL=feed, SUPublicEDKey=key, SUEnableAutomaticChecks=True,
                SUScheduledCheckInterval=21600, SUAutomaticallyUpdate=False,
                SUAllowsAutomaticUpdates=False, SUSendsSystemProfile=False,
                SURequireSignedFeed=True, SUVerifyUpdateBeforeExtraction=True,
                SURequireFeedBundleIdentifier=True, SUAllowsKeyRotationBeforeExtraction=False)


def _load():
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    contents = Path(sys.executable).resolve().parents[1]
    with (contents / "Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if not isinstance(info, dict):
        raise ValueError("Invalid desktop bundle information.")
    if "SUFeedURL" not in info:
        return None
    # The standalone preview updater cannot replace a Tauri parent or a
    # managed checkout. Never let an embedded engine update itself in place.
    channel = configuration(info["SUFeedURL"], info.get("SUPublicEDKey"))
    if (info.get("CFBundleIdentifier") != STANDALONE_ID or getattr(sys, "_dandori_store", None)
            or any(info.get(k) is not v for k, v in channel.items() if isinstance(v, bool))):
        raise ValueError("Check the update signing configuration.")
    native = ctypes.CDLL(str(contents / "Frameworks" / "DandoriUpdates.dylib"))
    native.dandoriAction.argtypes = [ctypes.c_int]
    native.dandoriAction.restype = None
    native.dandoriStatus.restype = ctypes.c_int
    return native


def run_host(server):
    """Keep AppKit on the main thread and the local service on its own thread."""
    global _bridge, _failure
    try:
        _bridge = _load()
    except (OSError, ValueError, plistlib.InvalidFileException):
        _failure = True
    if not _bridge:
        server.serve_forever()
        return
    gate = ctypes.CFUNCTYPE(ctypes.c_int)(_stop)
    _bridge.dandoriRun.argtypes = [type(gate)]
    _bridge.dandoriRun.restype = ctypes.c_int

    def run():
        try:
            server.serve_forever()
        finally:
            if _bridge:
                _bridge.dandoriAction(4)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    if _bridge.dandoriRun(gate):
        _failure = True
        _bridge = None
    elif thread.is_alive():
        server.shutdown()
    thread.join()

