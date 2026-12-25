#!/usr/bin/env python3
"""Desktop host for the same local desk used by the source checkout.

No user state belongs in the executable, installer or app bundle. Every launch
including the MCP bridge and helper subprocesses resolves the same data root.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import json
import os
import plistlib
import re
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))


def data_home() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "DANDORI"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DANDORI"
    return Path.home() / ".local" / "share" / "DANDORI"


def _checkout_present(user: Path) -> bool:
    """A missing LaunchAgent is not proof that this is a fresh installation."""
    root = user / "Projects/DANDORI"
    if not root.exists() and not root.is_symlink():
        return False
    if root.is_symlink() or not root.resolve().is_relative_to(user.resolve()):
        return True
    clients = root / "clients"
    if (root / "config.json").exists() or clients.is_symlink():
        return True
    if not clients.is_dir():
        return False
    # Account selectors may be files, symlinks (including broken ones), or
    # absent on a checkout where settings discovers a configured client.
    for entry in clients.iterdir():
        if entry.name == "active" or entry.is_symlink():
            return True
        if entry.is_dir() and (
            (entry / "config.json").exists() or (entry / "state").is_symlink()
            or (entry / "state/board.json").exists() or (entry / "state/workspace.sqlite3").exists()
        ):
            return True
    return False


def managed_session(user: Path) -> tuple[Path, int] | None:
    """Recognise the existing launchd owner without importing checkout code."""
    plist = user / "Library/LaunchAgents/com.DANDORI.serve.plist"
    if not plist.exists() and not plist.is_symlink():
        if _checkout_present(user):
            raise ValueError("Restore your existing delivery desk service before opening DANDORI")
        return None
    if (plist.is_symlink() or not plist.is_file() or plist.stat().st_size > 65536
            or not plist.resolve(strict=True).is_relative_to(user.resolve())):
        raise ValueError("Invalid service definition")
    service = plistlib.loads(plist.read_bytes())
    args = service.get("ProgramArguments") if isinstance(service, dict) else None
    if (not isinstance(args, list) or len(args) != 4 or args[2] != "--port"
            or not all(isinstance(arg, str) for arg in args)
            or service.get("Label") != "com.DANDORI.serve"
            or not re.fullmatch("[0-9]{1,5}", args[3]) or not 0 < int(args[3]) <= 65535):
        raise ValueError("Unknown service configuration")
    script = Path(args[1])
    if (not script.is_absolute() or script.parts[-2:] != ("core", "serve.py")
            or script.is_symlink() or script.parent.is_symlink()
            or not script.is_file() or not script.resolve().is_relative_to(user.resolve())):
        raise ValueError("Unknown service path")
    root = script.parent.parent.resolve(strict=True)
    cwd = service.get("WorkingDirectory", str(root))
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or Path(cwd).resolve() != root:
        raise ValueError("The service uses a different checkout")
    clients = root / "clients"
    if clients.is_symlink():
        raise ValueError("Unknown workspace location")
    marker = clients / "active"
    if marker.is_symlink():
        client = marker.resolve(strict=True)
    elif marker.is_file() and marker.stat().st_size <= 128:
        slug = marker.read_text(encoding="utf-8").strip().lower()
        if not re.fullmatch("[a-z0-9][a-z0-9._-]{0,63}", slug) or (clients / slug).is_symlink():
            raise ValueError("Unknown active workspace")
        client = (clients / slug).resolve(strict=True)
    else:
        raise ValueError("Select an active workspace in the delivery desk")
    if (client.parent != clients or not client.is_relative_to(user.resolve())
            or not re.fullmatch("[a-z0-9][a-z0-9._-]{0,63}", client.name)
            or (client / "state").is_symlink() or (client / "config.json").is_symlink()
            or not (client / "config.json").is_file()):
        raise ValueError("Unknown active workspace")
    env = service.get("EnvironmentVariables", {})
    override = env.get("DANDORI_CLIENT", "") if isinstance(env, dict) else None
    if not isinstance(override, str) or override.strip().lower() not in ("", client.name):
        raise ValueError("The service selects a different workspace")
    return client / "state/serve.json", int(args[3])


def expected_build():
    """A release window must not silently open an older service."""
    if not getattr(sys, "frozen", False) or sys.platform != "darwin":
        return None
    info = plistlib.loads((Path(sys.executable).parent.parent / "Info.plist").read_bytes())
    if info.get("CFBundleIdentifier") == "app.dandori.native.engine":
        version = info.get("DandoriEngineBuild")
        if not isinstance(version, str) or not version:
            raise ValueError("Missing packaged engine version")
        return version
    return None


def check_owner(marker: Path, port: int, *, build=None) -> bool:
    """Compare the server's boot ID locally. Never send a session key to an unknown listener."""
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
        return False
    info = json.loads(marker.read_bytes())
    if not isinstance(info, dict) or info.get("port") != port:
        return False
    key = info.get("key")
    if not isinstance(key, str) or not key:
        return False
    expected = hashlib.blake2s(key.encode(), digest_size=4).hexdigest()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
    try:
        conn.request("GET", "/api/status")
        with conn.getresponse() as response:
            if response.status != 200:
                return False
            if build is not None and (response.getheader("X-Dandori-Host") != "rust" or
                                      response.getheader("X-Dandori-Build") != build):
                return False
            status = json.loads(response.read(512 * 1024))
            boot = status.get("boot") if isinstance(status, dict) else None
            return isinstance(boot, str) and boot.isascii() and hmac.compare_digest(boot, expected)
    finally:
        conn.close()


def managed_launch(user: Path, *, probe=False) -> int | None:
    """An existing service owns both the jobs and the board, even during restart."""
    try:
        session = managed_session(user)
        if session is None:
            return None
        for delay in (0, .25, .75, 1.5):
            time.sleep(delay)
            try:
                if check_owner(*session):
                    if not probe:
                        webbrowser.open(f"http://127.0.0.1:{session[1]}/")
                    return 0
            except (OSError, ValueError, http.client.HTTPException):
                continue
    except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException):
        pass
    if not probe:
        import subprocess
        subprocess.run(["/usr/bin/osascript", "-e",
            'display alert "DANDORI could not reach your existing desk" message '
            '"Open your delivery desk and try again. Your saved work is untouched."'], check=False)
    return 1


def worker(argv: list[str]) -> int:
    """Dispatch a fixed list of bundled helpers. Never eval an arbitrary path."""
    import apply
    import audit
    import check
    import make_doc
    import calendar_sync
    import compact
    import digest
    import guard
    import mcp_server
    import notify
    import scout
    import tick

    actions = {"apply": apply.main, "audit": audit.main, "check": check.main,
               "make_doc": lambda: make_doc.main(sys.argv[1:]),
               "tick": tick.main, "notify": notify.main, "digest": digest.main,
               "calendar_sync": calendar_sync.main, "guard": guard.main,
               "compact": compact.main, "scout": scout.main, "mcp": mcp_server.main}
    if argv[0] == "--mcp":
        name, args = "mcp", argv[1:]
    elif argv[0] == "--worker" and len(argv) > 1:
        name, args = argv[1], argv[2:]
    elif argv[0].endswith(".py") and Path(argv[0]).is_absolute():
        # Existing subprocesses pass their own absolute __file__ or a sibling.
        name, args = Path(argv[0]).stem, argv[1:]
    else:
        return 2
    if name not in actions:
        return 2
    sys.argv = [name + ".py", *args]
    return actions[name]() or 0


def self_test(*, http: bool = False) -> int:
    """Offline installation smoke. Only an isolated, temporary workspace is used."""
    from zoneinfo import ZoneInfo
    import board
    import render_setup
    import serve
    import settings

    assert settings.CLIENT_DIR.is_relative_to(sys._dandori_home)
    assert not settings.CONFIG.exists()
    assert ZoneInfo("Asia/Tokyo").key == "Asia/Tokyo"
    assert 'data-view="setup"' in render_setup.render(cfg={}, states=[])
    board.save(board.load())
    assert board.load()["tickets"] == []
    if getattr(sys, "frozen", False):
        patch = settings.TMP_DIR / "patch.json"
        patch.parent.mkdir(exist_ok=True, parents=True)
        patch.write_text('{"board": {}}', encoding="utf-8")
        original = sys.argv
        try:
            assert worker(["--worker", "apply", str(patch), "--dry"]) == 0
            assert worker(["--worker", "check", "--quiet"]) == 0
        finally:
            sys.argv = original
            patch.unlink(missing_ok=True)
    html = serve.rebuild()
    assert html and "DANDORI" in html
    assert (settings.PACKAGING / "icon-192.png").read_bytes().startswith(b"\x89PNG")
    import workspace_app
    from workspace_store import Store

    assert workspace_app.command({"action": "state"})["items"] == []
    workspace_app.command({"action": "add", "title": "Review 演習"})
    assert workspace_app.command({"action": "state"})["items"][0]["title"] == "Review 演習"
    if getattr(sys, "frozen", False):
        import workspace_transfer
        path = Path(sys._dandori_home) / "move.dandori"
        target = Path(sys._dandori_home) / "restored"
        key = workspace_transfer.export_file(settings.STATE_DIR, path)
        workspace_transfer.restore_file(target, path, key)
        assert Store(target / "state").detail(1)["title"] == "Review 演習"
    if http:
        import http.client
        import threading

        with serve.local_server(0) as server:
            task = threading.Thread(target=server.serve_forever, daemon=True)
            task.start()
            try:
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=8)) as conn:
                    conn.request("GET", "/")
                    page = conn.getresponse()
                    page.read()
                    assert page.status in (200, 302, 303)
                    for name in ("workspace", "workspace.css", "workspace.js", "icon-192.png"):
                        conn.request("GET", "/" + name)
                        asset = conn.getresponse()
                        data = asset.read()
                        assert asset.status == 200 and len(data) > 256
                        if name == "workspace":
                            assert serve.KEY.encode() in data
                    conn.request("POST", "/api/workspace", '{"action":"state"}', {"X-Desk-Key": serve.KEY})
                    result = conn.getresponse()
                    state = json.loads(result.read())
                    assert result.status == 200 and state["desktop"] and len(state["items"]) == 1
                    conn.request("POST", "/api/desktop/quit", "{}")
                    reply = conn.getresponse()
                    reply.read()
                    assert reply.status == 403
                    conn.request("POST", "/api/desktop/quit", "{}", {"X-Desk-Key": serve.KEY})
                    reply = conn.getresponse()
                    reply.read()
                    assert reply.status == 202
                    task.join(5)
                    assert not task.is_alive()
            finally:
                server.shutdown()
                task.join()
    print("Desktop smoke passed", flush=True)
    return 0


def announce(port: int, mode: str) -> None:
    """Readiness on the parent pipe. No paths, session keys or account data."""
    print(f"DANDORI/1 {mode} {port}", flush=True)
    sys.stdout = open(os.devnull, "w")


def native_service(*, fixture=False) -> int:
    if fixture:
        # A test window cannot select a client or run the background scheduler.
        import threading
        with tempfile.TemporaryDirectory(prefix="dandori-lab-") as tmp:
            os.environ.pop("DANDORI_CLIENT", None)
            sys._dandori_home = Path(tmp)
            import serve
            import workspace_app
            workspace_app.command({"action": "add", "title": "Review the sample agenda"})
            with serve.local_server(0, native=True) as server:
                announce(server.server_port, "fixture")
                def parent():
                    # No Python BufferedReader lock while Settings quits the
                    # server. The host pipe can outlive this interpreter.
                    os.read(sys.stdin.fileno(), 1)
                    server.shutdown()
                threading.Thread(target=parent, daemon=True).start()
                server.serve_forever()
            workspace_app.shutdown()
            return 0
    if sys.platform == "darwin":
        user = Path.home()
        try:
            session = managed_session(user)
        except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException):
            return 1
        if session:
            for delay in (0, .25, .75, 1.5):
                time.sleep(delay)
                try:
                    if check_owner(*session, build=expected_build()):
                        announce(session[1], "managed")
                        return 0
                except (OSError, ValueError, http.client.HTTPException):
                    continue
            return 1
    sys._dandori_home = data_home()
    return open_desk(sys._dandori_home, native=True)


def open_desk(home: Path, *, native=False) -> int:
    import io_util
    import serve
    import settings

    io_util.ensure_private_dir(home)
    marker = home / "running.json"

    def show(port: int, mode: str):
        if native:
            announce(port, mode)
        else:
            webbrowser.open(f"http://127.0.0.1:{port}/")

    def ready(port: int):
        io_util.atomic_write_text(marker, json.dumps({"port": port}))
        show(port, "owner")

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(io_util.file_lock(home / "desktop.lock", blocking=False))
        except BlockingIOError:
            # A second launch reopens the existing owner, never another worker.
            for _ in range(30):
                try:
                    port = json.loads(marker.read_text(encoding="utf-8"))["port"]
                    if (type(port) is int and 0 < port < 65536
                            and check_owner(settings.STATE_DIR / "serve.json", port,
                                            build=expected_build() if native else None)):
                        show(port, "existing")
                        return 0
                except (OSError, KeyError, ValueError, TypeError, http.client.HTTPException):
                    pass
                time.sleep(.1)
            return 1
        marker.unlink(missing_ok=True)
        stack.callback(marker.unlink, missing_ok=True)
        if native:
            import workspace_app
            # Drain storage before releasing the standalone updater barrier.
            stack.callback(workspace_app.shutdown)
        return serve.main(desktop_ready=ready)


def main() -> int:
    for stream in ("stdin", "stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "r" if stream == "stdin" else "w"))
    argv = [a for a in sys.argv[1:] if not a.startswith("-psn_")]
    if argv in (["--native-service"], ["--native-fixture"]):
        if getattr(sys, "frozen", False):
            sys._dandori_store = Path(sys.executable).with_name(
                "dandori-store.exe" if os.name == "nt" else "dandori-store")
            import credential_store
            try:
                credential_store.activate_bundled()
            except OSError:
                print("The native credential service could not start.", file=sys.stderr)
                return 2
        try:
            return native_service(fixture=argv == ["--native-fixture"])
        finally:
            if "workspace_app" in sys.modules:
                sys.modules["workspace_app"].shutdown()
    if argv in (["--self-test"], ["--self-test-http"]):
        with tempfile.TemporaryDirectory(prefix="dandori-smoke-") as tmp:
            sys._dandori_home = Path(tmp)
            os.environ.pop("DANDORI_CLIENT", None)
            return self_test(http=argv == ["--self-test-http"])
    if sys.platform == "darwin" and (not argv or argv == ["--check-owner"]):
        status = managed_launch(Path.home(), probe=bool(argv))
        if status is not None:
            return status
        if argv:
            return 2
    sys._dandori_home = data_home()
    if argv and argv[0] in ("--transfer", "--native-transfer"):
        import workspace_transfer
        managed = None
        if getattr(sys, "frozen", False):
            worker_path = Path(sys.executable).with_name("dandori-store.exe" if os.name == "nt" else "dandori-store")
            if argv[0] == "--native-transfer" or (sys.platform == "win32" and worker_path.exists()):
                if worker_path.is_symlink() or not worker_path.is_file():
                    print("Missing native transfer engine.", file=sys.stderr)
                    return 2
                sys._dandori_store = worker_path
                if sys.platform == "darwin":
                    try:
                        owner = managed_session(Path.home())
                    except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException):
                        print("Verify your managed delivery desk before transferring.", file=sys.stderr)
                        return 2
                    if owner:
                        managed = owner[0].parent
        return workspace_transfer.main(argv[1:], managed_state=managed)
    return worker(argv) if argv else open_desk(sys._dandori_home)


if __name__ == "__main__":
    raise SystemExit(main())
