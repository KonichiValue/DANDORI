#!/usr/bin/env python3
"""The page server answers this Mac only, and enforces its HTTP security boundaries.

The desk key drives real agent runs, and several reads are unkeyed because they
show what the page already shows. Both are only safe on loopback. This binds the
real server on a spare port (socket pairs if binding is denied) and verifies:
- Loopback-only binding (`127.0.0.1`) with no `--lan` / `0.0.0.0` / `phone` regression.
- DNS rebinding protection (`Host` header) and CSRF protection (`Origin`, `Referer`,
  `Sec-Fetch-Site: cross-site`).
- Exact constant-time key verification via `X-Desk-Key` header or exact `?k=<KEY>`
  query param (rejecting substring bypasses).
- Bounded, non-negative `Content-Length` enforcement on POST endpoints.
- Strict `/doc/` confinement to `DOCS_DIR` (never serving `state/serve.json` or
  `config.json`, rejecting symlinks, and sandboxing `.html` with CSP).
- Defensive HTTP response headers (`X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`, `Cache-Control`, no CORS wildcard).

Prints `FAIL: ...` lines for check.py and exits 1 on any.
"""

from __future__ import annotations

import gzip
import http.client
import io
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import desk_client  # noqa: E402
import notify  # noqa: E402
import serve  # noqa: E402
import settings  # noqa: E402
from local_http import with_local_server  # noqa: E402


def no_way_wider() -> list[str]:
    bad = []
    serve_src = (CORE / "serve.py").read_text(encoding="utf-8")
    if "0.0.0.0" in serve_src:
        bad.append("core/serve.py mentions 0.0.0.0 again")
    if 'print(f"http://127.0.0.1:{args.port}/?k={KEY}"' in serve_src:
        bad.append("core/serve.py prints KEY to stdout/serve.log again")
    usage = subprocess.run(
        [sys.executable, str(CORE / "serve.py"), "--help"],
        capture_output=True, text=True, check=False, cwd=ROOT,
    ).stdout
    if "--lan" in usage:
        bad.append("core/serve.py takes --lan again")
    cli = (ROOT / "bin" / "DANDORI").read_text(encoding="utf-8")
    if "phone)" in cli or "--lan" in cli:
        bad.append("bin/DANDORI has a phone or --lan path again")
    setup = (CORE / "static" / "setup.js").read_text(encoding="utf-8")
    if "X-Desk-Key" not in setup or "encodeURIComponent(KEY)" in setup:
        bad.append("setup must send its desk key in a header")
    if "?k=" in cli or 'os.environ["KEY"]' in cli or 'url##*k=' in cli:
        bad.append("CLI exposes a desk key through URLs or environment variables")
    return bad


def local_client_and_keepalive() -> list[str]:
    """Exercise the actual client and server independently without starting any jobs."""
    bad = []
    port = 41234
    with tempfile.TemporaryDirectory() as td, mock.patch.object(settings, "STATE_DIR", Path(td)), \
            mock.patch.object(settings, "port", return_value=port), \
            mock.patch.object(http.client, "HTTPConnection") as connection:
        session = Path(td) / "serve.json"
        session.write_text(json.dumps({"key": "temporary", "port": port}))
        conn = connection.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"state":"idle"}'
        for route, payload in (("status", None), ("scout?force=1", {}), ("ask", {"ref": "board"})):
            desk_client.desk_request(route, payload)
            method, path, body, headers = conn.request.call_args.args
            if (connection.call_args.args != ("127.0.0.1", port) or path != "/api/" + route
                    or headers.get("X-Desk-Key") != "temporary"
                    or method != ("GET" if payload is None else "POST")
                    or (json.loads(body) if body else None) != payload):
                bad.append(f"unexpected local request for {route}")
        session.write_text(json.dumps({"key": "rotated", "port": port}))
        desk_client.desk_request("status")
        if conn.request.call_args.args[3]["X-Desk-Key"] != "rotated":
            bad.append("client missed a changed session key")
        response.status = 409
        with mock.patch.object(notify, "_sweep_busy", return_value=False), \
                mock.patch.object(notify.subprocess, "Popen") as spawn, \
                mock.patch.object(notify, "send_notification") as alert:
            if notify._trigger_desk_job("prep", "test") or spawn.called or alert.called:
                bad.append("a refused scheduled job must not dispatch again or announce success")

    # One ordinary HTTP/1.1 connection, first a legacy {} POST, then a health read.
    server = mock.Mock(server_address=("127.0.0.1", port))
    wire = mock.Mock()
    wire.makefile.return_value = io.BytesIO((
        f"POST /api/check HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"X-Desk-Key: {serve.KEY}\r\nContent-Length: 2\r\n\r\n{{}}"
        f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    ).encode("ascii"))
    with mock.patch.object(serve.serve_agent, "request_check") as check:
        serve.Handler(wire, ("127.0.0.1", 10000), server)
        data = b"".join(call.args[0] for call in wire.sendall.call_args_list)
        if check.call_count != 1 or b"HTTP/1.1 202 " not in data or b"HTTP/1.1 200 " not in data:
            bad.append("second request after a command POST failed")
    return bad


def _raw_http_status(desk, raw_request: bytes) -> int:
    conn = desk.connect()
    try:
        conn.send(raw_request)
        with http.client.HTTPResponse(conn.sock) as resp:
            resp.begin()
            resp.read()
            return resp.status
    finally:
        conn.close()


@with_local_server
def refuses_foreign_host_and_enforces_http_hardening(desk) -> list[str]:
    port = desk.port

    def call(
        method: str,
        path: str,
        headers: dict,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = desk.connect(timeout=5)
        try:
            payload = (b"" if method == "POST" else None) if body is None else body
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, resp.read()
        finally:
            conn.close()

    bad: list[str] = []
    own_host = f"127.0.0.1:{port}"
    orig_docs = settings.DOCS_DIR
    orig_client = settings.CLIENT_DIR
    orig_prefs = serve.render.PREFS

    try:
        # 1. Host / DNS rebinding + /health + security headers.
        status, _, _ = call("GET", "/health", {"Host": f"evil.example:{port}"})
        if status != 421:
            bad.append(f"GET /health with a foreign Host returned {status}, not 421")

        status, hdrs, body = call("GET", "/health", {"Host": own_host})
        if status != 200:
            bad.append(f"GET /health on 127.0.0.1 returned {status}, not 200")
        if serve.KEY.encode() in body or b'"key"' in body:
            bad.append("GET /health hands out the desk key again")
        if hdrs.get("x-content-type-options") != "nosniff":
            bad.append("missing X-Content-Type-Options: nosniff header")
        if hdrs.get("x-frame-options") != "DENY":
            bad.append("missing X-Frame-Options: DENY header")
        if hdrs.get("referrer-policy") != "no-referrer":
            bad.append("missing Referrer-Policy: no-referrer header")
        if hdrs.get("cross-origin-resource-policy") != "same-origin":
            bad.append("missing same-origin resource policy")
        if "frame-ancestors 'none'" not in hdrs.get("content-security-policy", ""):
            bad.append("missing content security policy")
        if "access-control-allow-origin" in hdrs:
            bad.append("unexpected Access-Control-Allow-Origin header set")

        # 2. Foreign Host / Origin / Referer / Sec-Fetch-Site checks.
        status, _, _ = call("POST", f"/api/refresh?k={serve.KEY}",
                            {"Host": f"evil.example:{port}"})
        if status != 421:
            bad.append(f"POST with a foreign Host returned {status}, not 421")

        status, _, _ = call("POST", f"/api/refresh?k={serve.KEY}",
                            {"Host": own_host, "Origin": "http://evil.example"})
        if status != 403:
            bad.append(f"POST with a foreign Origin returned {status}, not 403")

        status, _, _ = call("POST", f"/api/refresh?k={serve.KEY}",
                            {"Host": own_host, "Referer": "http://evil.example/page"})
        if status != 403:
            bad.append(f"POST with a foreign Referer returned {status}, not 403")

        status, _, _ = call("POST", f"/api/refresh?k={serve.KEY}",
                            {"Host": own_host, "Sec-Fetch-Site": "cross-site"})
        if status != 403:
            bad.append(f"POST with Sec-Fetch-Site: cross-site returned {status}, not 403")

        status, _, _ = call("GET", "/api/status",
                            {"Host": own_host, "Sec-Fetch-Site": "cross-site"})
        if status != 403:
            bad.append(f"GET /api/status with Sec-Fetch-Site: cross-site returned {status}, not 403")

        # 3. Exact key verification (X-Desk-Key and ?k=, rejecting substring tricks).
        with tempfile.TemporaryDirectory(prefix="dandori-local-test-") as td:
            td_path = Path(td)
            serve.render.PREFS = td_path / "prefs.json"

            status, _, _ = call(
                "POST", f"/api/prefs?other={serve.KEY}",
                {"Host": own_host, "Content-Type": "application/json"},
                body=b"{}",
            )
            if status != 403:
                bad.append(f"POST with key in wrong query param returned {status}, not 403")

            status, _, _ = call(
                "POST", f"/api/prefs?k={serve.KEY}extra",
                {"Host": own_host, "Content-Type": "application/json"},
                body=b"{}",
            )
            if status != 403:
                bad.append(f"POST with key substring bypass returned {status}, not 403")

            status, _, _ = call(
                "POST", "/api/prefs",
                {"Host": own_host, "X-Desk-Key": serve.KEY, "Content-Type": "application/json"},
                body=b"{}",
            )
            if status != 200:
                bad.append(f"POST /api/prefs with X-Desk-Key header returned {status}, not 200")

            status, _, _ = call(
                "POST", f"/api/prefs?k={serve.KEY}",
                {"Host": own_host, "Content-Type": "application/json"},
                body=b"{}",
            )
            if status != 200:
                bad.append(f"POST /api/prefs with ?k= fallback returned {status}, not 200")
            for query in ("k=%C3%A9", f"k={serve.KEY}&k=duplicate"):
                status, _, _ = call("POST", "/api/prefs?" + query, {"Host": own_host}, b"{}")
                if status != 403:
                    bad.append("malformed or ambiguous legacy key should be refused")

            # Unkeyed db=1 on /api/context must be rejected.
            status, _, _ = call("GET", "/api/context?ref=board&db=1", {"Host": own_host})
            if status != 403:
                bad.append(f"unkeyed GET /api/context?db=1 returned {status}, not 403")

            # 4. Content-Length bounds (negative, non-integer, oversized).
            neg_req = (
                f"POST /api/prefs HTTP/1.1\r\n"
                f"Host: {own_host}\r\n"
                f"X-Desk-Key: {serve.KEY}\r\n"
                f"Content-Length: -1\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            status = _raw_http_status(desk, neg_req)
            if status != 400:
                bad.append(f"POST with negative Content-Length returned {status}, not 400")

            bad_len_req = (
                f"POST /api/prefs HTTP/1.1\r\n"
                f"Host: {own_host}\r\n"
                f"X-Desk-Key: {serve.KEY}\r\n"
                f"Content-Length: nope\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            status = _raw_http_status(desk, bad_len_req)
            if status != 400:
                bad.append(f"POST with non-numeric Content-Length returned {status}, not 400")

            huge_req = (
                f"POST /api/prefs HTTP/1.1\r\n"
                f"Host: {own_host}\r\n"
                f"X-Desk-Key: {serve.KEY}\r\n"
                f"Content-Length: {serve.MAX_JSON_BODY + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            status = _raw_http_status(desk, huge_req)
            if status != 413:
                bad.append(f"POST with oversized Content-Length returned {status}, not 413")

            # 5. /doc/ lockdown: never leak state/serve.json, config.json, symlinks,
            #    and always sandbox .html with CSP.
            client_dir = td_path / "client"
            docs_dir = client_dir / "docs"
            state_dir = client_dir / "state"
            docs_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            (state_dir / "serve.json").write_text('{"key": "SECRET"}\n', encoding="utf-8")
            (client_dir / "config.json").write_text('{"secret": true}\n', encoding="utf-8")
            # The HTTP contract compares bytes. Avoid platform newline conversion.
            (docs_dir / "safe.txt").write_bytes(b"hello doc\n")
            (docs_dir / "safe.html").write_text("<h1>doc</h1>\n", encoding="utf-8")
            outside = td_path / "outside.txt"
            outside.write_text("secret outside\n", encoding="utf-8")
            (docs_dir / "link.txt").symlink_to(outside)

            settings.CLIENT_DIR = client_dir
            settings.DOCS_DIR = docs_dir

            for blocked in (
                "/doc/state/serve.json",
                "/doc/config.json",
                "/doc/../config.json",
                "/doc/link.txt",
            ):
                status, _, _ = call("GET", blocked, {"Host": own_host})
                if status != 404:
                    bad.append(f"GET {blocked} returned {status}, expected 404")

            status, hdrs, body = call("GET", "/doc/safe.txt", {"Host": own_host})
            if status != 200 or body != b"hello doc\n":
                bad.append(f"GET /doc/safe.txt failed: status={status}")

            status, hdrs, _ = call("GET", "/doc/safe.html", {"Host": own_host})
            csp = hdrs.get("content-security-policy", "")
            if status != 200 or "sandbox" not in csp or "default-src 'none'" not in csp:
                bad.append(f"GET /doc/safe.html missing sandbox CSP (status={status}, csp={csp!r})")
    finally:
        settings.DOCS_DIR = orig_docs
        settings.CLIENT_DIR = orig_client
        serve.render.PREFS = orig_prefs
    return bad


@with_local_server
def cached_render_and_in_process_tick_hold(desk) -> list[str]:
    """Verify stamp-keyed HTML+gzip cache, board/prefs invalidation, /api/status,
    and in-process /api/tick + undo parity without spawning subprocesses."""
    bad: list[str] = []
    port = desk.port
    own_host = f"127.0.0.1:{port}"

    def call(
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        conn = desk.connect(timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    import board as B
    import io_util
    import notify
    import render
    import render_desk
    import setup_page

    sample_board = {
        "checked_at": "2026-12-11T09:00:00+09:00",
        "next_id": 2,
        "tickets": [
            {
                "id": "t1",
                "ref": "T-101",
                "title_en": "Cache Benchmark Ticket",
                "where_it_stands": "Open",
                "items": [
                    {
                        "id": 1,
                        "title": "Send draft to Alex",
                        "state": "todo",
                        "urgency": "today",
                        "done_when": "Draft posted",
                        "steps": ["Check numbers", "Post Draft 1"],
                        "draft": {
                            "target": "Slack #client",
                            "reply_from": "Alex",
                            "expects_reply": True,
                            "body_en": "Hi Alex, please confirm.",
                        },
                    }
                ],
                "events": [],
            }
        ],
    }

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        state_dir = tmp / "state"
        out_dir = tmp / "output"
        state_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        board_path = state_dir / "board.json"
        lock_path = state_dir / "board.lock"
        asks_path = state_dir / "asks.json"
        prefs_path = state_dir / "prefs.json"
        cfg_path = tmp / "config.json"
        io_util.atomic_write_text(board_path, json.dumps(sample_board), mode=0o600)
        io_util.atomic_write_text(cfg_path, json.dumps({"client": {"short": "TST"}}), mode=0o600)

        render_calls = 0
        orig_render = render_desk.render

        def counting_render(data, **kwargs):
            nonlocal render_calls
            render_calls += 1
            return orig_render(data, **kwargs)

        def no_subprocess(*args, **kwargs):
            raise AssertionError(f"in-process tick unexpectedly called subprocess.run({args!r})")

        with (
            mock.patch.object(settings, "STATE_DIR", state_dir),
            mock.patch.object(settings, "OUTPUT_DIR", out_dir),
            mock.patch.object(settings, "CONFIG", cfg_path),
            mock.patch.object(setup_page.setup, "CONFIG", cfg_path),
            mock.patch.object(B, "BOARD", board_path),
            mock.patch.object(B, "LOCKFILE", lock_path),
            mock.patch.object(serve, "BOARD", board_path),
            mock.patch.object(serve, "ASKS", asks_path),
            mock.patch.object(render, "PREFS", prefs_path),
            mock.patch.object(render_desk, "render", side_effect=counting_render),
            mock.patch.object(notify, "sync_reminders_bg", lambda: None),
        ):
            serve.invalidate_render_cache()
            render.invalidate_prefs_cache()
            settings.invalidate_prefs_cache()

            try:
                # 1. Cold GET /desk with gzip
                st, hdrs, gz_body = call(
                    "GET", "/desk", {"Host": own_host, "Accept-Encoding": "gzip"}
                )
                if st != 200:
                    bad.append(f"cold GET /desk returned {st}")
                    return bad
                if hdrs.get("content-encoding") != "gzip":
                    bad.append(f"cold GET /desk missing gzip header: {hdrs.get('content-encoding')!r}")
                raw_html = gzip.decompress(gz_body).decode("utf-8")
                if serve.KEY not in raw_html or "Cache Benchmark Ticket" not in raw_html:
                    bad.append("cold GET /desk missing substituted key or ticket title")
                if render_calls != 1:
                    bad.append(f"cold GET /desk expected 1 render call, got {render_calls}")
                html_file = out_dir / "desk.html"
                md_file = out_dir / "desk.md"
                if not html_file.exists() or not md_file.exists():
                    bad.append("cold GET /desk did not write output/desk.html and output/desk.md")
                first_mtime = html_file.stat().st_mtime_ns

                # 2. Cached GET /desk (gzip + identity) - zero re-render and zero disk write
                time.sleep(0.01)
                st2, hdrs2, gz_body2 = call(
                    "GET", "/desk", {"Host": own_host, "Accept-Encoding": "gzip"}
                )
                if st2 != 200 or hdrs2.get("content-encoding") != "gzip" or gz_body2 != gz_body:
                    bad.append("cached GET /desk (gzip) did not return identical precompressed bytes")
                st3, hdrs3, plain_body = call(
                    "GET", "/desk", {"Host": own_host, "Accept-Encoding": "identity"}
                )
                if st3 != 200 or hdrs3.get("content-encoding") or plain_body.decode("utf-8") != raw_html:
                    bad.append("cached GET /desk (identity) did not match uncompressed HTML")
                if render_calls != 1:
                    bad.append(f"cached GET /desk re-rendered unexpectedly ({render_calls} calls)")
                if html_file.stat().st_mtime_ns != first_mtime:
                    bad.append("cached GET /desk rewrote output/desk.html unnecessarily")

                before_parts = serve.board_changes({})["parts"]
                known = {name: pair[0] for name, pair in before_parts.items()}
                if serve.board_changes(known)["parts"]:
                    bad.append("unchanged board sent duplicate sections")
                away = serve.board_changes({**known, "_weekOffset": 1})
                if set(away["parts"]) != {"week"} or 'data-offset="1"' not in away["parts"]["week"][1]:
                    bad.append("live update did not draw the selected week")
                elif serve.board_changes({**known, "_weekOffset": 1, "week": away["parts"]["week"][0]})["parts"]:
                    bad.append("unchanged selected week was retransmitted")
                if serve.board_changes(known)["parts"]:
                    bad.append("one tab's week changed another tab's snapshot")
                status, _, reply = call("POST", "/api/changes",
                    {"Host": own_host, "X-Desk-Key": serve.KEY}, json.dumps(known).encode())
                if status != 200 or json.loads(reply)["parts"]:
                    bad.append("incremental endpoint did not accept the current board")

                # 3. Board change invalidates cache
                updated = json.loads(board_path.read_text(encoding="utf-8"))
                updated["tickets"][0]["title_en"] = "Updated Ticket Title"
                time.sleep(0.01)
                io_util.atomic_write_text(board_path, json.dumps(updated), mode=0o600)
                st4, _, gz_body4 = call(
                    "GET", "/desk", {"Host": own_host, "Accept-Encoding": "gzip"}
                )
                if st4 != 200 or "Updated Ticket Title" not in gzip.decompress(gz_body4).decode("utf-8"):
                    bad.append("GET /desk after board change did not invalidate cache")
                if render_calls != 2:
                    bad.append(f"board change expected 2 render calls, got {render_calls}")

                changes = serve.board_changes(known)
                if "Updated Ticket Title" not in str(changes["parts"]) or "week" in changes["parts"]:
                    bad.append("ticket rename did not send just affected sections")
                with mock.patch.object(render, "stamps", return_value=("newer", "newer")):
                    with mock.patch.object(serve, "_rebuild_unlocked"):
                        if not serve.board_changes(known).get("retry"):
                            bad.append("concurrent save incorrectly acknowledged")

                # 4. Prefs change via POST /api/prefs invalidates cache
                time.sleep(0.01)
                pst, _, _ = call(
                    "POST",
                    "/api/prefs",
                    {
                        "Host": own_host,
                        "X-Desk-Key": serve.KEY,
                        "Content-Type": "application/json",
                    },
                    json.dumps({"desk-theme": "dark"}).encode(),
                )
                if pst != 200:
                    bad.append(f"POST /api/prefs returned {pst}")
                st5, _, _ = call("GET", "/desk", {"Host": own_host, "Accept-Encoding": "gzip"})
                if st5 != 200 or render_calls != 3:
                    bad.append(f"prefs change expected 3 render calls, got {render_calls}")

                # 5. /api/status returns single-pass stamps matching render.stamps()
                sst, _, sbody = call("GET", "/api/status", {"Host": own_host})
                if sst != 200:
                    bad.append(f"GET /api/status returned {sst}")
                else:
                    spayload = json.loads(sbody.decode("utf-8"))
                    exp_full, exp_board = render.stamps()
                    if spayload.get("stamp") != exp_full or spayload.get("board") != exp_board:
                        bad.append("/api/status stamps diverged from render.stamps()")

                # 6. In-process POST /api/tick (step, done, undo, posted) with subprocess blocked
                with mock.patch.object(subprocess, "run", side_effect=no_subprocess):
                    # Step 1 done
                    tst, _, tbody = call(
                        "POST",
                        "/api/tick",
                        {
                            "Host": own_host,
                            "X-Desk-Key": serve.KEY,
                            "Content-Type": "application/json",
                        },
                        json.dumps({"n": "1", "verb": "step", "step": "1"}).encode(),
                    )
                    if tst != 200:
                        bad.append(f"in-process tick step failed: {tst} {tbody!r}")
                    else:
                        b_after = B.load(board_path, track_base=False)
                        if "Check numbers" not in (b_after["tickets"][0]["items"][0].get("steps_done") or {}):
                            bad.append("in-process tick step did not record steps_done")

                    # Done with note
                    tst, _, tbody = call(
                        "POST",
                        "/api/tick",
                        {
                            "Host": own_host,
                            "X-Desk-Key": serve.KEY,
                            "Content-Type": "application/json",
                        },
                        json.dumps({"n": "1", "verb": "done", "note": "all sorted"}).encode(),
                    )
                    if tst != 200:
                        bad.append(f"in-process tick done failed: {tst} {tbody!r}")
                    else:
                        done_res = json.loads(tbody.decode("utf-8"))
                        before_snap = done_res.get("before")
                        b_done = B.load(board_path, track_base=False)
                        item_done = b_done["tickets"][0]["items"][0]
                        if item_done.get("state") != "done" or item_done.get("state_note") != "all sorted":
                            bad.append(f"in-process tick done state mismatch: {item_done}")

                        # Undo restores exact before state and appends undo history
                        ust, _, ubody = call(
                            "POST",
                            "/api/tick",
                            {
                                "Host": own_host,
                                "X-Desk-Key": serve.KEY,
                                "Content-Type": "application/json",
                            },
                            json.dumps({"n": "1", "verb": "undo", "before": before_snap}).encode(),
                        )
                        if ust != 200:
                            bad.append(f"in-process undo failed: {ust} {ubody!r}")
                        else:
                            b_undone = B.load(board_path, track_base=False)
                            item_undone = b_undone["tickets"][0]["items"][0]
                            if item_undone.get("state") != "todo":
                                bad.append(f"in-process undo did not restore state=todo: {item_undone}")
                            hist = item_undone.get("history") or []
                            if not hist or hist[-1].get("note") != "undone from the page":
                                bad.append(f"in-process undo missing history entry: {hist}")

                    # Posted draft 1 -> waiting on Alex
                    pst2, _, pbody2 = call(
                        "POST",
                        "/api/tick",
                        {
                            "Host": own_host,
                            "X-Desk-Key": serve.KEY,
                            "Content-Type": "application/json",
                        },
                        json.dumps({"n": "1", "verb": "posted", "draft": "1"}).encode(),
                    )
                    if pst2 != 200:
                        bad.append(f"in-process tick posted failed: {pst2} {pbody2!r}")
                    else:
                        pres = json.loads(pbody2.decode("utf-8"))
                        b_posted = B.load(board_path, track_base=False)
                        item_posted = b_posted["tickets"][0]["items"][0]
                        if item_posted.get("state") != "waiting" or (item_posted.get("waits_on") or {}).get("who") != "Alex":
                            bad.append(f"in-process tick posted did not move to waiting on Alex: {item_posted}")
                        if "Alex" not in pres.get("said", ""):
                            bad.append(f"in-process tick posted toast unexpected: {pres}")
            finally:
                serve.invalidate_render_cache()
                render.invalidate_prefs_cache()
                settings.invalidate_prefs_cache()
                # Release the native worker before TemporaryDirectory tries
                # to remove its SQLite files. Windows locks open databases.
                serve.workspace_app.shutdown()
    return bad


def main() -> int:
    problems = (
        no_way_wider()
        + local_client_and_keepalive()
        + refuses_foreign_host_and_enforces_http_hardening()
        + cached_render_and_in_process_tick_hold()
    )
    for p in problems:
        print(f"FAIL: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
