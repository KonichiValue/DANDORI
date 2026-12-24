"""Prove a packaged window attaches to the existing service, preserving its files.

Run in a new process. No launchctl calls, real accounts or production state.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
from contextlib import ExitStack

ROOT = Path(__file__).resolve().parents[1]


def check(home, helper):
    project = home / "Projects/DANDORI"
    client = project / "clients/sample"
    state = client / "state"
    state.mkdir(parents=True)
    (project / "clients/active").write_text("sample")
    (client / "config.json").write_text("{}")
    board = state / "board.json"
    shutil.copyfile(ROOT / "core/setup/sample-board.json", board)
    before = board.read_bytes()
    script = project / "core/serve.py"
    script.parent.mkdir()
    shutil.copyfile(ROOT / "core/serve.py", script)

    os.environ.clear()
    os.environ.update(HOME=str(home), DANDORI_PORT="0", DANDORI_NO_REMIND="1",
                      PATH="/usr/bin:/bin", TMPDIR=str(home))
    sys.path.insert(0, str(ROOT / "core"))
    sys._dandori_home = project
    import settings
    del sys._dandori_home
    assert settings.STATE_DIR == state
    import native_runtime
    import serve
    import workspace_app
    assert not serve.DESKTOP_MODE
    worker = helper.with_name("dandori-store")
    server = []
    create = serve.local_server
    ready = threading.Event()

    def local_server(port, **options):
        assert options["native"]
        instance = create(port, **options)
        server.append(instance)
        return instance

    def run():
        try:
            serve.main()
        finally:
            ready.set()

    # Signature and asset checks run independently in verify_runtime.py.
    # Simulate an already registered, tested worker in this synthetic service.
    with ExitStack() as stack:
        stack.enter_context(patch.object(native_runtime, "selected", return_value=worker))
        stack.enter_context(patch.object(sys, "argv", [str(script), "--port", "0"]))
        stack.enter_context(patch.object(serve, "local_server", local_server))
        stack.enter_context(patch.object(serve, "ASK_WORKERS", 0))
        for target, name in ((serve, "watch_grants"), (serve, "calendar_loop"),
                             (serve, "scout_loop"), (workspace_app, "run")):
            stack.enter_context(patch.object(target, name, return_value=None))
        original = serve.DeskWatch.__enter__

        def start_watch(watch):
            result = original(watch)
            ready.set()
            return result

        stack.enter_context(patch.object(serve.DeskWatch, "__enter__", start_watch))
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert ready.wait(10) and thread.is_alive()
            port = server[0].server_port
            assert port > 1024
            service = dict(Label="com.DANDORI.serve", WorkingDirectory=str(project), KeepAlive=True,
                           ProgramArguments=[sys.executable, str(script), "--port", str(port)])
            plist = home / "Library/LaunchAgents/com.DANDORI.serve.plist"
            plist.parent.mkdir(parents=True, exist_ok=True)
            plist.write_bytes(plistlib.dumps(service))
            sys.path.insert(0, str(ROOT / "packaging"))
            import desktop
            session = desktop.managed_session(home)
            assert desktop.check_owner(*session)
            assert not desktop.check_owner(*session, build="outdated-worker")
            # Probe the real listener through the installer. Simulate only
            # launchd and process ownership, never signal a running service.
            import install_verified as installer
            def ownership(*args):
                if args[:2] == ("/bin/launchctl", "print"):
                    return f"pid = 100\n{script}\n"
                if args[0] == "/usr/sbin/lsof":
                    return "101"
                if args[0] == "/bin/ps":
                    return "100"
                raise AssertionError("Unexpected system command")
            with (patch.object(installer, "ROOT", project),
                  patch.object(settings, "port", return_value=port),
                  patch.object(installer, "command", side_effect=ownership)):
                owner = installer.Owner.discover(home)
                identity, status = owner.status(idle=True, workspace=True)
                assert status["can_restart"] and identity[2]
                _, public = owner.status(expected=identity[2])
                assert "can_restart" not in public

            for selector in ("file", "symlink"):
                if selector == "symlink":
                    (project / "clients/active").unlink()
                    (project / "clients/active").symlink_to("sample")
                result = subprocess.check_output([str(helper), "--native-service"], cwd=home,
                                                 timeout=12, stdin=subprocess.DEVNULL)
                assert result.strip() == f"DANDORI/1 managed {port}".encode()
            assert not list(home.rglob("running.json"))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/api/workspace", '{"action":"state"}', {"X-Desk-Key": serve.KEY})
                response = conn.getresponse()
                assert response.getheader("X-Dandori-Host") == "rust"
                view = json.loads(response.read())
                assert view["storage"] == "rust" and view["legacy"] and not view["desktop"]
                assert view["items"] and list(home.rglob("workspace.sqlite3")) == [state / "workspace.sqlite3"]
                assert board.read_bytes() == before
            finally:
                conn.close()
        finally:
            if server:
                server[0].shutdown()
            thread.join(8)
            workspace_app.shutdown()
            assert not thread.is_alive()


if __name__ == "__main__":
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory).resolve(), Path(sys.argv[1]).resolve(strict=True))
        print("Managed owner preserved both active selectors, single database, original board and scheduler ownership")
