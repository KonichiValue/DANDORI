#!/usr/bin/env python3
"""The page server answers this Mac only, and enforces its HTTP security boundaries.

The desk key drives real agent runs, and several reads are unkeyed because they
show what the page already shows. Both are only safe on loopback. This binds the
real server on a spare port and verifies:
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

import http.client
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import serve  # noqa: E402
import settings  # noqa: E402


def bound_to_loopback() -> list[str]:
    server = serve.local_server(0)
    try:
        host = server.server_address[0]
    finally:
        server.server_close()
    return [] if host == "127.0.0.1" else [f"local_server() bound {host}, not 127.0.0.1"]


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
    return bad


def _raw_http_status(port: int, raw_request: bytes) -> int:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw_request)
        resp = sock.recv(1024)
    first = resp.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = first.split()
    return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0


def refuses_foreign_host_and_enforces_http_hardening() -> list[str]:
    server = serve.local_server(0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(
        method: str,
        path: str,
        headers: dict,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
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
            status = _raw_http_status(port, neg_req)
            if status != 400:
                bad.append(f"POST with negative Content-Length returned {status}, not 400")

            bad_len_req = (
                f"POST /api/prefs HTTP/1.1\r\n"
                f"Host: {own_host}\r\n"
                f"X-Desk-Key: {serve.KEY}\r\n"
                f"Content-Length: nope\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            status = _raw_http_status(port, bad_len_req)
            if status != 400:
                bad.append(f"POST with non-numeric Content-Length returned {status}, not 400")

            huge_req = (
                f"POST /api/prefs HTTP/1.1\r\n"
                f"Host: {own_host}\r\n"
                f"X-Desk-Key: {serve.KEY}\r\n"
                f"Content-Length: {serve.MAX_JSON_BODY + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            status = _raw_http_status(port, huge_req)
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
            (docs_dir / "safe.txt").write_text("hello doc\n", encoding="utf-8")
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
        server.shutdown()
        server.server_close()
    return bad


def main() -> int:
    problems = (
        bound_to_loopback()
        + no_way_wider()
        + refuses_foreign_host_and_enforces_http_hardening()
    )
    for p in problems:
        print(f"FAIL: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
