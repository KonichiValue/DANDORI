"""Check the bundled service in a private profile, including a restart."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time


def check(engine: Path):
    with tempfile.TemporaryDirectory(prefix="dandori-owner-") as tmp:
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "LANG", "LC_ALL"}}
        env.update(HOME=tmp, USERPROFILE=tmp, LOCALAPPDATA=tmp, APPDATA=tmp,
                   TMP=tmp, TEMP=tmp, TMPDIR=tmp, DANDORI_PORT="0", DANDORI_NO_REMIND="1")
        args = [str(engine.resolve()), "--native-service"]
        for turn in range(2):
            with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, cwd=tmp, env=env) as proc:
                timer = threading.Timer(45, proc.kill)
                timer.start()
                try:
                    ready = re.fullmatch(rb"DANDORI/1 owner ([0-9]+)\r?\n", proc.stdout.readline(100))
                    if not ready:
                        raise RuntimeError("Expected an isolated owner")
                    port = int(ready[1])
                    # Establish isolation before issuing any request.
                    markers = list(Path(tmp).rglob("running.json"))
                    if len(markers) != 1 or json.loads(markers[0].read_bytes())["port"] != port:
                        raise RuntimeError("The service did not use the disposable profile")
                    second = subprocess.run(args, env=env, cwd=tmp, capture_output=True, timeout=15)
                    if second.returncode or second.stdout.strip() != f"DANDORI/1 existing {port}".encode():
                        raise RuntimeError("Second launch did not attach to the original worker")
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
                    try:
                        conn.request("GET", "/")
                        home = conn.getresponse()
                        home.read()
                        if home.getheader("X-Dandori-Host") != "rust":
                            raise RuntimeError("Desktop did not start the native HTTP host")
                        if home.status != 302 or home.getheader("Location") != "/workspace":
                            raise RuntimeError("Unexpected native landing page")
                        conn.request("GET", "/workspace")
                        page = conn.getresponse().read()
                        if b'id="split"' not in page:
                            raise RuntimeError("Missing Today split view")
                        key = re.search(rb'name="desk-key" content="([^"]+)"', page)[1].decode()
                        headers = {"X-Desk-Key": key, "Content-Type": "application/json"}

                        def post(action, path="/api/workspace", expected=200, **data):
                            conn.request("POST", path, json.dumps(dict(action=action, **data)), headers)
                            response = conn.getresponse()
                            if response.status != expected:
                                raise RuntimeError(f"{action} returned {response.status}")
                            return json.loads(response.read())

                        state = post("state")
                        if state["storage"] != "rust":
                            raise RuntimeError("Unexpected storage engine")
                        if state["legacy"] or state["sources"] or len(state["items"]) != turn:
                            raise RuntimeError("Unexpected profile")
                        if not turn:
                            path = "/api/workspace/watch"
                            post("watch", path, 400, after=-1)
                            wait = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                            try:
                                wait.request("POST", path, json.dumps({"after":state["seq"]}), headers)
                                time.sleep(.08)
                                started = time.monotonic()
                                post("add", title="確認 · offline persistence")
                                wake = wait.getresponse()
                                if wake.status != 200 or json.loads(wake.read()) != {"changed": True}:
                                    raise RuntimeError("The Rust commit did not wake the workspace")
                                current = post("state", after=state["seq"])
                                if current["items"][0]["title"] != "確認 · offline persistence":
                                    raise RuntimeError("Committed item not found")
                                print(f"Write to verified snapshot {(time.monotonic()-started)*1000:.1f} ms")
                            finally:
                                wait.close()
                        elif state["items"][0]["title"] != "確認 · offline persistence":
                            raise RuntimeError("Restart lost the saved task")
                        if turn:
                            # No config or grants exist here. Replace the board
                            # exactly as an external writer would. Both listeners
                            # must see the same commit even if one subscribes late.
                            state_dir = markers[0].parent / "clients/default/state"
                            if not (state_dir / "workspace.sqlite3").is_file():
                                raise RuntimeError("Workspace escaped the disposable home")
                            conn.request("GET", "/api/status", headers=headers)
                            status = json.loads(conn.getresponse().read())
                            path = "/api/desk/watch"
                            post("watch", path, 400, after=-1)
                            sample = Path(__file__).resolve().parents[1]/"core/setup/sample-board.json"
                            scratch = state_dir / "sample.tmp"
                            scratch.write_bytes(sample.read_bytes())
                            wait = http.client.HTTPConnection("127.0.0.1", port, timeout=9)
                            try:
                                wait.request("POST", path, json.dumps({"after": status["desk_cursor"]}), headers)
                                started = time.monotonic()
                                scratch.replace(state_dir / "board.json")
                                reply = wait.getresponse()
                                if reply.status != 200 or not json.loads(reply.read())["changed"]:
                                    raise RuntimeError("Missed an external write")
                                late = post("watch", "/api/workspace/watch", after=state["seq"],
                                            delivery=state["deliveryCursor"])
                                current = post("state", after=state["seq"])
                                if not late["changed"] or not any(i["source"]=="desk" for i in current["items"]):
                                    raise RuntimeError("Missed a delivery projection")
                                print(f"External write to verified Today {(time.monotonic()-started)*1000:.1f} ms")
                                index = post("delivery")
                                if not index["revision"] or index["revision"] != current["deliveryRevision"]:
                                    raise RuntimeError("Delivery index out of date")
                                ref = "TARIFF-BACKDATE"
                                detail = post("delivery", ref=ref, revision=index["revision"])
                                if not detail["ticket"]["prep"]["script"]:
                                    raise RuntimeError("Missing meeting script")
                                week = post("delivery", room="week", revision=index["revision"])
                                if len(week["days"]) != 5 or week["revision"] != index["revision"]:
                                    raise RuntimeError("Missing or stale workweek")
                                post("delivery", expected=409, ref=ref, revision="old")
                                # Exercise real Rust writes and single-use Undo on the sample only.
                                args = dict(n="7", verb="waiting", who="QA", compact=True,
                                            deliveryRevision=index["revision"])
                                move = post("tick", "/api/tick", **args)
                                post("tick", "/api/tick", expected=409, **args)
                                changed = post("state", after=current["seq"])
                                if not any(str(i["job"])=="7" and i["status"]=="waiting"
                                           for i in changed.get("items",[])):
                                    raise RuntimeError("The guarded move was not visible in Today")
                                undo = dict(n="7", verb="undo", compact=True, before=move["before"])
                                post("tick", "/api/tick", **undo)
                                post("tick", "/api/tick", expected=409, **undo)
                                restored = post("state", after=changed["seq"])
                                if not any(str(i["job"])=="7" and i["status"]=="todo"
                                           for i in restored.get("items",[])):
                                    raise RuntimeError("Undo lost a job")
                                if len(list((state_dir/"history").glob("board-*.json"))) < 2:
                                    raise RuntimeError("The two recovery copies were not preserved")
                                parts = post("changes", "/api/changes")
                                if not parts.get("parts"):
                                    raise RuntimeError("Missing desk snapshot")
                                revisions = {k: v[0] for k,v in parts["parts"].items()}
                                if post("changes", "/api/changes", **revisions).get("parts") != {}:
                                    raise RuntimeError("Replayed an unchanged delivery section")
                            finally:
                                wait.close()
                        post("quit", "/api/desktop/quit", 202)
                    finally:
                        conn.close()
                    if proc.wait(timeout=10) or markers[0].exists():
                        raise RuntimeError("Worker did not release its marker on exit")
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        proc.kill()
    print("Passed two cold starts, two attachments, saved data recovery and graceful shutdown")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
