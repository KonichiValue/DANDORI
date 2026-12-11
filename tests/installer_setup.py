#!/usr/bin/env python3
"""Verify installer, setup validation, launchd safety, and `/setup` security.

Runs without mutating the active workspace or `~/.claude/`. Prints `FAIL: ...`
lines for check.py and exits 1 on any failure.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import launchd  # noqa: E402
import serve  # noqa: E402
import settings  # noqa: E402
import setup  # noqa: E402
import setup_page  # noqa: E402


def check_gid_parsing() -> list[str]:
    bad: list[str] = []
    cases = (
        ("https://app.asana.com/0/1201234567890123/list", "1201234567890123"),
        (
            "https://app.asana.com/1/1200000000000001/project/1209999999999999/list/1208888888888888",
            "1209999999999999",
        ),
        ("1205555555555555", "1205555555555555"),
        ("not-a-gid", "not-a-gid"),
    )
    for raw, want in cases:
        got = setup.gid_from(raw)
        if got != want:
            bad.append(f"gid_from({raw!r}) returned {got!r}, expected {want!r}")
    return bad


def check_gateway_validation() -> list[str]:
    bad: list[str] = []
    rejected = (
        "https://example.com/secret",
        'op://Employee/Key\\" && id',
        "op://Employee/Key;id",
        "op://Employee/$(whoami)/credential",
        "op://Employee/`id`/credential",
        "op://Employee/Key' && id",
        "op://Employee/Key\nid",
        "op://Employee/Key|cat",
    )
    for ref in rejected:
        code, _ = setup_page.connect_gateway({"op_ref": ref})
        if code != 400:
            bad.append(f"connect_gateway accepted unsafe op_ref {ref!r} with HTTP {code}")

    with tempfile.TemporaryDirectory(prefix="dandori-test-home-") as tmp:
        cdir = Path(tmp) / ".claude"
        cdir.mkdir()
        for helper, want in (
            ("op read 'op://Employee/LiteLLM API Key/credential'", "op://Employee/LiteLLM API Key/credential"),
            ('op read "op://Vault/My Key/password"', "op://Vault/My Key/password"),
        ):
            (cdir / "settings.json").write_text(json.dumps({"apiKeyHelper": helper}), encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=Path(tmp)):
                got = setup_page.default_op_ref()
            if got != want:
                bad.append(f"default_op_ref() for {helper!r} returned {got!r}, expected {want!r}")
    return bad


def check_save_validation_and_perms() -> list[str]:
    bad: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-setup-test-") as tmp:
        base = Path(tmp)
        cfg_path = base / "config.json"
        prof_path = base / "profile.md"

        def _fake_save(cfg: dict) -> None:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            t = cfg_path.with_suffix(".json.tmp")
            t.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            setup._chmod_private(t)
            t.replace(cfg_path)

        with (
            mock.patch.object(setup, "CONFIG", cfg_path),
            mock.patch.object(setup, "PROFILE", prof_path),
            mock.patch.object(setup, "save", side_effect=_fake_save),
            mock.patch.object(setup_page, "ours", return_value=False),
        ):
            base_form = {
                "owner.name": "Alex Example",
                "owner.email": "alex.example@kraken.tech",
                "client.name": "Example Energy",
                "client.short": "EE",
                "client.language": "en",
                "client.support_url": "https://support.example.invalid/accounts/<account>",
                "timezone": "Europe/London",
                "models.region": "eu",
                "meeting.name": "EE Standup",
                "meeting.time_local": "10:30",
                "meeting.minutes": "30",
                "meeting.days": ["Mon", "Wed"],
                "desk.name": "DANDORI",
                "desk.command": "ee",
                "desk.port": "8787",
                "desk.auto_sweep_minutes": "15",
                "desk.morning_sweep": "08:15",
                "asana.projects": [
                    {
                        "url": "https://app.asana.com/1/1200000000000001/project/1209999999999999/list/1208888888888888",
                        "name": "EE Billing",
                    }
                ],
                "meeting.also": [],
                "database.on": False,
                "prioritization.on": False,
            }

            # Invalid inputs must be rejected with HTTP 400 and leave config unwritten.
            bad_cases = (
                ({"desk.port": "80"}, "desk.port"),
                ({"desk.port": "99999"}, "desk.port"),
                ({"meeting.minutes": "0"}, "meeting.minutes"),
                ({"client.short": "active"}, "client.short"),
                ({"client.short": "../etc"}, "client.short"),
                ({"client.support_url": "javascript:alert(1)"}, "client.support_url"),
                ({"prioritization.on": True, "prioritization.who": "Sam", "prioritization.anchor": "2026-10-01", "prioritization.every_days": "0"}, "prioritization.every_days"),
            )
            for override, expected_field in bad_cases:
                code, reply = setup_page.save_answers({**base_form, **override})
                if code != 400 or expected_field not in (reply.get("errors") or {}):
                    bad.append(f"save_answers accepted invalid {override!r}: code={code} reply={reply!r}")
            if cfg_path.exists():
                bad.append("save_answers wrote config.json despite validation errors")

            # Valid save must succeed, store v1 project GID, and enforce 0600 permissions.
            code, reply = setup_page.save_answers(base_form)
            if code != 200 or not reply.get("saved"):
                bad.append(f"save_answers failed on valid form: code={code} reply={reply!r}")
            else:
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                gids = [p["gid"] for p in (saved.get("asana") or {}).get("projects") or []]
                if gids != ["1209999999999999"]:
                    bad.append(f"save_answers extracted wrong v1 project GID: {gids!r}")
                for fpath in (cfg_path, prof_path):
                    if not fpath.exists():
                        bad.append(f"{fpath.name} was not created by save_answers")
                    else:
                        mode = stat.S_IMODE(fpath.stat().st_mode)
                        if mode & 0o077:
                            bad.append(f"{fpath.name} has overly open permissions {oct(mode)}, expected 0o600")
    return bad


def check_launchd_safety() -> list[str]:
    bad: list[str] = []
    with mock.patch("subprocess.run", side_effect=FileNotFoundError("launchctl")):
        if launchd.loaded() != set():
            bad.append("launchd.loaded() did not return empty set when launchctl is missing")
        if launchd._launchctl("list") is not False:
            bad.append("launchd._launchctl() did not return False when launchctl is missing")

    tricky_root = Path("/tmp/owner's desk/DANDORI")
    with mock.patch.object(launchd, "ROOT", tricky_root):
        for job in launchd.JOBS:
            plist = launchd.build(job)
            if plist.get("Label") != launchd.label(job):
                bad.append(f"launchd.build({job!r}) produced wrong Label: {plist.get('Label')!r}")
        brief_cmd = launchd.build("brief")["ProgramArguments"][2]
        if "owner's desk" in brief_cmd and "'\"'\"'" not in brief_cmd:
            bad.append(f"launchd.build('brief') did not safely shell-quote apostrophe: {brief_cmd!r}")
    return bad


def check_setup_http_security() -> list[str]:
    bad: list[str] = []
    server = serve.local_server(0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method: str, path: str, headers: dict, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    try:
        h = {"Host": f"127.0.0.1:{port}"}
        st, hdrs, _ = call("GET", "/setup", h)
        if st != 200:
            bad.append(f"GET /setup returned {st}, expected 200")
        hdrs_low = {k.lower(): v for k, v in hdrs.items()}
        if hdrs_low.get("x-content-type-options") != "nosniff":
            bad.append("GET /setup missing X-Content-Type-Options: nosniff")
        if hdrs_low.get("x-frame-options") != "DENY":
            bad.append("GET /setup missing X-Frame-Options: DENY")

        # Substring trick must not pass keyed()
        st, _, _ = call("GET", f"/api/setup/state?other={serve.KEY}", h)
        if st != 403:
            bad.append(f"GET /api/setup/state accepted non-k param substring with HTTP {st}")

        st, _, _ = call("GET", f"/api/setup/state?k={serve.KEY}", h)
        if st != 200:
            bad.append(f"GET /api/setup/state with valid key returned {st}, expected 200")

        st, _, _ = call(
            "POST",
            f"/api/setup/save?k={serve.KEY}",
            {**h, "Origin": "http://evil.example", "Content-Type": "application/json"},
            b"{}",
        )
        if st != 403:
            bad.append(f"POST /api/setup/save with foreign Origin returned {st}, expected 403")
    finally:
        server.shutdown()
        server.server_close()
    return bad


def check_shell_scripts() -> list[str]:
    bad: list[str] = []
    zsh = shutil.which("zsh")
    scripts = (
        "bootstrap.sh",
        "install.sh",
        "bin/DANDORI",
        "core/scripts/setup-mcp.sh",
        "core/scripts/run_post.sh",
        "packaging/package_mac.sh",
    )
    if zsh:
        for rel in scripts:
            done = subprocess.run([zsh, "-n", str(ROOT / rel)], capture_output=True, text=True)
            if done.returncode != 0:
                bad.append(f"{rel} failed zsh -n: {done.stderr.strip()}")

    install_txt = (ROOT / "install.sh").read_text(encoding="utf-8")
    if 'Path("$DIR")' in install_txt or "<<PY\n" in install_txt:
        bad.append("install.sh interpolates shell variables into an unquoted Python heredoc")
    if 'do shell script "\\"$DIR/' in install_txt:
        bad.append("install.sh interpolates raw $DIR directly into osacompile AppleScript")

    pkg_txt = (ROOT / "packaging" / "package_mac.sh").read_text(encoding="utf-8")
    if "su -l \"$USER_NAME\" -c \"mkdir -p '$USER_HOME" in pkg_txt:
        bad.append("packaging/package_mac.sh interpolates USER_HOME directly into su -c shell command")
    return bad


def check_backup_and_js_security() -> list[str]:
    bad: list[str] = []
    # Verify .bak permissions on profile overwrite
    with tempfile.TemporaryDirectory(prefix="dandori-bak-test-") as tmp:
        prof = Path(tmp) / "profile.md"
        prof.write_text("# Old profile\n", encoding="utf-8")
        os.chmod(prof, 0o644)
        with mock.patch.object(setup, "PROFILE", prof):
            code, reply = setup_page.save_profile({"text": "# Updated profile\n"})
            if code != 200 or not reply.get("saved"):
                bad.append(f"save_profile failed: code={code} reply={reply!r}")
            else:
                for p in (prof, prof.with_suffix(".md.bak")):
                    if not p.exists():
                        bad.append(f"save_profile missing {p.name}")
                    elif stat.S_IMODE(p.stat().st_mode) & 0o077:
                        bad.append(f"{p.name} has open permissions {oct(stat.S_IMODE(p.stat().st_mode))}")

    # Verify setup.js avoids DOM XSS in chips and validates external URLs
    setup_js = (ROOT / "core" / "static" / "setup.js").read_text(encoding="utf-8")
    if "chips.innerHTML" in setup_js:
        bad.append("core/static/setup.js still assigns chips.innerHTML")
    if "/^https?:\\/\\//i" not in setup_js:
        bad.append("core/static/setup.js missing http(s) URL scheme validation")

    # Verify settings.activate_client updates __main__ when serve.py is run as a script
    import types
    fake_main = types.ModuleType("__main__")
    fake_main.__file__ = str(CORE / "serve.py")
    fake_main.BOARD = Path("/tmp/old/board.json")
    fake_main.ASKS = Path("/tmp/old/asks.json")
    fake_main.LOCK = Path("/tmp/old/refresh.lock")
    with tempfile.TemporaryDirectory(prefix="dandori-act-test-") as tmp:
        clients_dir = Path(tmp) / "clients"
        clients_dir.mkdir()
        orig_main = sys.modules.get("__main__")
        orig_state = (
            settings.CLIENTS, settings.CLIENT_DIR,
            settings.CONFIG, settings.PROFILE, settings.STATE_DIR,
            settings.OUTPUT_DIR, settings.DOCS_DIR, settings.LOGS_DIR,
            settings.TMP_DIR, settings.CLIENT_SCRIPTS_DIR, settings.PLUGIN_FILE,
        )
        try:
            sys.modules["__main__"] = fake_main
            settings.CLIENTS = clients_dir
            settings.activate_client("demo")
            want_board = clients_dir / "demo" / "state" / "board.json"
            if fake_main.BOARD != want_board:
                bad.append(f"activate_client did not update __main__.BOARD: got {fake_main.BOARD}, expected {want_board}")
        finally:
            if orig_main is not None:
                sys.modules["__main__"] = orig_main
            (
                settings.CLIENTS, settings.CLIENT_DIR,
                settings.CONFIG, settings.PROFILE, settings.STATE_DIR,
                settings.OUTPUT_DIR, settings.DOCS_DIR, settings.LOGS_DIR,
                settings.TMP_DIR, settings.CLIENT_SCRIPTS_DIR, settings.PLUGIN_FILE,
            ) = orig_state
    return bad


def main() -> int:
    problems = (
        check_gid_parsing()
        + check_gateway_validation()
        + check_save_validation_and_perms()
        + check_launchd_safety()
        + check_setup_http_security()
        + check_shell_scripts()
        + check_backup_and_js_security()
    )
    for p in problems:
        print(f"FAIL: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
