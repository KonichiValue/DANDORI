"""Integration checks for the Rust listener. No real profile or provider."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch


def main(home):
    sys._dandori_home = home
    binary = Path(sys.argv[1])
    sys._dandori_store = (binary.with_suffix(".exe") if os.name == "nt" else binary).resolve(strict=True)
    os.environ.pop("DANDORI_CLIENT", None)
    os.environ.update(HOME=str(home), USERPROFILE=str(home))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
    import settings
    assert settings.STATE_DIR.resolve().is_relative_to(home.resolve())
    import serve
    import workspace_app
    serve.DESKTOP_MODE = True
    workspace_app.init()
    if sys.argv[2:] == ["--delivery"]:
        return delivery(serve, workspace_app)
    with serve.local_server(0, native=True) as server, ThreadPoolExecutor(max_workers=8) as pool:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, method="GET", headers=None, body=None):
            client = http.client.HTTPConnection(*server.server_address, timeout=6)
            try:
                client.request(method, path, body=body, headers=headers or {})
                res = client.getresponse()
                data = res.read()
                assert res.getheader("X-Dandori-Host") == "rust", path
                assert res.getheader("Access-Control-Allow-Origin") is None
                return res.status, data
            finally:
                client.close()

        key = {"X-Desk-Key": serve.KEY}
        assert request("/")[0] == 302
        for path in ("/workspace", "/workspace.css", "/workspace.js", "/ticket.js",
                     "/workspace-themes.css", "/ticket.css", "/health"):
            status, data = request(path)
            assert status == 200 and data, (path, status)
        for theme in ("kraken", "ukiyoe", "sakura", "christmas"):
            status, art = request(f"/workspace-art/{theme}.css")
            assert status == 200 and art.startswith(b":root{")
        for bad_header in ({"Host": "external.invalid"}, {"Origin": "https://external.invalid"},
                           {"Sec-Fetch-Site": "cross-site"}, {"Referer": "https://external.invalid/"}):
            assert request("/workspace", headers=bad_header)[0] in (421, 403)
        for bad_header in ({}, {"X-Desk-Key": "wrong"}, dict(key, Origin="https://external.invalid")):
            assert request("/api/desktop/quit", "POST", bad_header, b"{}")[0] == 403
        assert request("/api/workspace?k=" + serve.KEY, "POST", {}, b"{}")[0] == 403
        assert request("/api/workspace", "POST", dict(key, **{"Content-Length": "30000000"}), b"")[0] == 413

        def api(action="state", **fields):
            status, data = request("/api/workspace", "POST", key, json.dumps(dict(action=action, **fields)))
            assert status == 200, (action, status)
            return json.loads(data)

        assert "can_restart" not in json.loads(request("/api/status?install=1")[1])
        def idle():
            return json.loads(request("/api/status?install=1",headers=key)[1])["can_restart"]
        assert idle()
        with serve.release_updates.operation():
            assert not idle()
        assert idle()
        state = api()
        assert state["storage"] == "rust" and not state["items"]
        wait = pool.submit(request, "/api/workspace/watch", "POST", key,
                           json.dumps(dict(action="watch", after=state["seq"], timeout=4)))
        api("add", title="請求内容の確認")
        assert json.loads(wait.result(timeout=6)[1])["changed"]
        for reply in pool.map(lambda _: api(), range(40)):
            assert reply["items"][0]["title"] == "請求内容の確認"

        # Lose the listener after a successful commit, before the response.
        # The replacement must not replay the post or deliver the old response.
        committed = threading.Event()
        release = threading.Event()
        original = workspace_app.command

        def delay(*args, **kwargs):
            result = original(*args, **kwargs)
            committed.set()
            release.wait(5)
            return result

        child = server._child
        with patch.object(workspace_app, "command", delay):
            interrupted = pool.submit(api, "add", title="保存済み")
            assert committed.wait(4)
            child.kill()
            child.wait(timeout=5)
        try:
            deadline = time.monotonic() + 5
            while server._child is child and time.monotonic() < deadline:
                time.sleep(.025)
            assert server._child is not child
            try:
                interrupted.result(timeout=5)
            except (http.client.RemoteDisconnected, ConnectionError):
                pass
            else:
                raise AssertionError("Lost response incorrectly acknowledged")
        finally:
            release.set()
        assert sorted(row["title"] for row in api()["items"]) == sorted(["請求内容の確認", "保存済み"])
        assert request("/api/desktop/quit", "POST", key, b"{}")[0] == 202
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert serve.release_updates.draining()
        with serve.release_updates.operation() as allowed:
            assert not allowed, "Quit must remain final for this process"
    workspace_app.shutdown()
    print("Native HTTP passed assets, isolation, concurrent commands, lost reply, recovery and quit")

    # Quit drains the host for the rest of its process lifetime. Use an
    # actual fresh host for the second launch, with its own disposable home.
    subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                    str(sys._dandori_store), "--delivery"], timeout=90, check=True)


def delivery(serve, workspace_app):
    assert not serve.release_updates.draining()
    # Run the original delivery contract against the same native binary.
    # These tests use their own temporary boards and never consult a provider.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    import local_only
    try:
        native = partial(serve.local_server, native=True)
        with patch.object(serve, "local_server", native):
            for test in (local_only.refuses_foreign_host_and_enforces_http_hardening,
                         local_only.cached_render_and_in_process_tick_hold):
                errors = test()
                assert not errors, errors
    finally:
        workspace_app.shutdown()
    print("Original delivery HTTP, cache, job edits, Undo and posted draft checks passed")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        main(Path(tmp).resolve())
