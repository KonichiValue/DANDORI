#!/usr/bin/env python3
"""Security boundary, safe-I/O, concurrency, and core bug-fix invariant tests.

Covers Track 1 and Track 3 invariants so regressions fail `./core/check.py`:
- `io_util`: `0o600`/`0o700` atomic writes, concurrent thread safety, `flock`
  exclusivity, Python 3.9 `parse_iso` (`Z` suffix + timezone normalization),
  and `CachedJson` invalidation.
- Saved-file read confinement in `compact.py`, `scout.py`, and `calendar_sync.py`.
- Path traversal confinement in `quick_edit._resolve_local_doc`,
  `plugins.find_script`, and `settings._safe_client_dir`.
- Shell and AppleScript quoting in `agent.py`, `launchd.py`, `notify.py`,
  `remind.py`, and `bin/DANDORI`.
- Universal secret scanning in `check.py`.
- Track 3 concurrency & bug fixes: 8-thread `board.save()` + readers without
  `_BASES` eviction, non-numeric item IDs, `people.load()` atomic snapshot swap,
  `audit.check_stale_prose()` / `check_duplicate_targets()`, `quick_edit._apply_tick`
  `"sent"` mode, `mcp_server` JSON-RPC error guards + `keep.keep("mcp")`,
  `agent.tools_ready()` deadline + single `mcp_states()` call in `blockers()`,
  and `digest` scale-retry precompute hoisting.

Prints `FAIL: ...` lines for check.py and exits 1 on any failure.
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import agent  # noqa: E402
import audit  # noqa: E402
import board as B  # noqa: E402
import calendar_sync  # noqa: E402
import check  # noqa: E402
import compact  # noqa: E402
import digest  # noqa: E402
import doctor  # noqa: E402
import io_util  # noqa: E402
import keep  # noqa: E402
import launchd  # noqa: E402
import mcp_server  # noqa: E402
import notify  # noqa: E402
import people  # noqa: E402
import plugins  # noqa: E402
import quick_edit  # noqa: E402
import remind  # noqa: E402
import scout  # noqa: E402
import settings  # noqa: E402
import targets  # noqa: E402
import tick  # noqa: E402


def _check_io_util() -> list[str]:
    bad: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-io-test-") as td:
        base = Path(td)
        target = base / "secret.json"
        io_util.atomic_write_text(target, '{"ok": true}\n', mode=0o600)
        mode = stat.S_IMODE(target.stat().st_mode)
        if mode != 0o600:
            bad.append(f"atomic_write_text set mode {oct(mode)}, expected 0o600")
        leftovers = list(base.glob(".*.tmp"))
        if leftovers:
            bad.append(f"atomic_write_text left temp files behind: {leftovers}")

        script = base / "launch.command"
        io_util.atomic_write_text(script, "#!/bin/zsh\n", mode=0o700)
        if stat.S_IMODE(script.stat().st_mode) != 0o700:
            bad.append("atomic_write_text did not apply custom 0o700 mode")

        # Concurrent multi-threaded writes to the same target must not collide on .tmp.
        errors: list[str] = []

        def worker(idx: int) -> None:
            for j in range(15):
                try:
                    io_util.atomic_write_text(target, json.dumps({"w": idx, "j": j}), mode=0o600)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"worker {idx}: {exc}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            bad.append(f"concurrent atomic_write_text failed: {errors[0]}")
        try:
            json.loads(target.read_text(encoding="utf-8"))
        except ValueError as exc:
            bad.append(f"concurrent atomic_write_text produced corrupt JSON: {exc}")

        # flock exclusivity across open file descriptions.
        lock_path = base / "test.lock"
        with io_util.file_lock(lock_path, blocking=False, metadata="1234\n"):
            blocked = False
            try:
                with io_util.file_lock(lock_path, blocking=False):
                    pass
            except BlockingIOError:
                blocked = True
            if not blocked:
                bad.append("file_lock(blocking=False) did not reject concurrent lock holder")

        # CachedJson returns cached value and refreshes on update.
        cj_path = base / "cached.json"
        cj = io_util.CachedJson(cj_path)
        if cj.load({"empty": True}) != {"empty": True}:
            bad.append("CachedJson did not return default for missing file")
        io_util.atomic_write_text(cj_path, '{"v": 1}\n', mode=0o600)
        if cj.load({}) != {"v": 1}:
            bad.append("CachedJson failed initial read")
        time.sleep(0.01)
        io_util.atomic_write_text(cj_path, '{"v": 22}\n', mode=0o600)
        if cj.load({}) != {"v": 22}:
            bad.append("CachedJson failed to invalidate on update")

    # parse_iso Python 3.9 compatibility.
    dt_z = io_util.parse_iso("2026-12-11T09:30:00Z", default_tz=timezone.utc)
    if dt_z is None or dt_z.hour != 9 or dt_z.tzinfo != timezone.utc:
        bad.append(f"parse_iso failed on trailing Z timestamp: {dt_z!r}")
    dt_space = io_util.parse_iso("2026-12-11 14:05:00", default_tz=timezone.utc)
    if dt_space is None or dt_space.hour != 14 or dt_space.tzinfo != timezone.utc:
        bad.append(f"parse_iso failed on space-separated naive timestamp: {dt_space!r}")
    if io_util.parse_iso("not-a-date") is not None:
        bad.append("parse_iso accepted invalid date string")

    return bad


def _check_saved_file_boundaries() -> list[str]:
    bad: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-saved-test-") as td:
        base = Path(td)
        secret_file = base / "secret.json"
        secret_file.write_text('{"items": [{"id": "LEAKED", "summary": "TOP_SECRET"}]}', encoding="utf-8")

        orig_tmp = settings.TMP_DIR
        try:
            test_tmp = base / "tmp"
            test_tmp.mkdir()
            settings.TMP_DIR = test_tmp

            # Reject symlink inside TMP_DIR pointing outside TMP_DIR.
            sym = test_tmp / "escape.json"
            sym.symlink_to(secret_file)
            if compact._allowed_saved_path(str(sym)) is not None:
                bad.append("compact._allowed_saved_path allowed symlink escaping TMP_DIR")

            # Reject ~/.claude/projects path outside tool-results/.
            outside_tr = Path.home() / ".claude" / "projects" / "demo" / "memory" / "notes.txt"
            if compact._allowed_saved_path(str(outside_tr)) is not None:
                bad.append("compact._allowed_saved_path allowed ~/.claude/projects outside tool-results")

            # Allow regular file in TMP_DIR and ~/.claude/projects/.../tool-results/.
            ok_tmp = test_tmp / "ok.json"
            ok_tmp.write_text('{"ok": 1}', encoding="utf-8")
            if compact.read_saved_file(str(ok_tmp)) != '{"ok": 1}':
                bad.append("compact.read_saved_file rejected valid file inside TMP_DIR")
            tr_path = Path.home() / ".claude" / "projects" / "demo" / "tool-results" / "out.txt"
            if compact._allowed_saved_path(str(tr_path)) is None:
                bad.append("compact._allowed_saved_path rejected valid tool-results path")

            # scout._parse_stream must NOT read untrusted saved-to path outside allowlist.
            stream = "\n".join([
                json.dumps({
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "content": [{"type": "tool_use", "id": "tu1", "name": "mcp__slack__search", "input": {"q": "x"}}],
                    },
                }),
                json.dumps({
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": f"Output saved to {secret_file}"}],
                    },
                }),
            ])
            paired, _ = scout._parse_stream(stream, [])
            if any("TOP_SECRET" in txt for _, txt in paired):
                bad.append("scout._parse_stream read untrusted file outside saved-file allowlist")

            # calendar_sync.results must NOT read untrusted saved-to path outside allowlist.
            cal_stream = json.dumps({
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": f"saved to {secret_file}"}],
                },
            })
            if calendar_sync.results(cal_stream):
                bad.append("calendar_sync.results read untrusted file outside saved-file allowlist")
        finally:
            settings.TMP_DIR = orig_tmp
    return bad


def _check_path_traversal_guards() -> list[str]:
    bad: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-path-test-") as td:
        base = Path(td)
        client_dir = base / "client"
        docs_dir = client_dir / "docs"
        scripts_dir = client_dir / "scripts"
        state_dir = client_dir / "state"
        tmp_dir = client_dir / "tmp"
        for d in (docs_dir, scripts_dir, state_dir, tmp_dir):
            d.mkdir(parents=True)

        good_img = docs_dir / "shot.png"
        good_img.write_bytes(b"PNG")
        secret_cfg = client_dir / "config.json"
        secret_cfg.write_text("{}", encoding="utf-8")
        secret_key = state_dir / "serve.json"
        secret_key.write_text('{"key": "x"}', encoding="utf-8")
        outside = base / "outside.png"
        outside.write_bytes(b"OUT")
        (docs_dir / "link.png").symlink_to(outside)

        good_script = scripts_dir / "hello.py"
        good_script.write_text("print('hi')\n", encoding="utf-8")
        evil_script = base / "evil.py"
        evil_script.write_text("print('evil')\n", encoding="utf-8")
        (scripts_dir / "sym.py").symlink_to(evil_script)

        orig_docs = settings.DOCS_DIR
        orig_scripts = settings.CLIENT_SCRIPTS_DIR
        orig_tmp = settings.TMP_DIR
        try:
            settings.DOCS_DIR = docs_dir
            settings.CLIENT_SCRIPTS_DIR = scripts_dir
            settings.TMP_DIR = tmp_dir

            if quick_edit._resolve_local_doc("shot.png") != good_img.resolve():
                bad.append("quick_edit._resolve_local_doc rejected valid file inside DOCS_DIR")
            for blocked in (
                str(outside),
                "../config.json",
                "../state/serve.json",
                "README.md",
                "link.png",
            ):
                if quick_edit._resolve_local_doc(blocked) is not None:
                    bad.append(f"quick_edit._resolve_local_doc allowed traversal/outside path: {blocked}")

            if plugins.find_script("hello") != good_script.resolve():
                bad.append("plugins.find_script rejected valid client script")
            for blocked in ("../../evil.py", "../evil.py", str(evil_script), "sym.py", "sym"):
                if plugins.find_script(blocked) is not None:
                    bad.append(f"plugins.find_script allowed traversal/symlink: {blocked}")
        finally:
            settings.DOCS_DIR = orig_docs
            settings.CLIENT_SCRIPTS_DIR = orig_scripts
            settings.TMP_DIR = orig_tmp

    # settings._safe_client_dir validation.
    for blocked in ("../core", "a/b", "..", ".", "bad slug!"):
        if settings._safe_client_dir(blocked) is not None:
            bad.append(f"settings._safe_client_dir allowed invalid slug: {blocked!r}")
    if settings._safe_client_dir("ee") is None:
        bad.append("settings._safe_client_dir rejected valid slug 'ee'")
    return bad


def _check_quoting_and_secrets() -> list[str]:
    bad: list[str] = []
    # AppleScript quoting must normalize CR/LF/control chars and escape quotes/backslashes.
    nq = notify._quote('hello\r\n"world"\\\x00')
    if "\n" in nq or "\r" in nq or "\x00" in nq or '\\"world\\"' not in nq:
        bad.append(f"notify._quote failed to sanitize control chars/quotes: {nq!r}")
    rq = remind.quote('hello\r\n"world"\\\x07')
    if "\n" in rq or "\r" in rq or "\x07" in rq or '\\"world\\"' not in rq:
        bad.append(f"remind.quote failed to sanitize control chars/quotes: {rq!r}")

    # bin/DANDORI must not pass secret env vars via `env "${agent_env[@]}"` argv.
    cli = (ROOT / "bin" / "DANDORI").read_text(encoding="utf-8")
    if 'env "${agent_env[@]}"' in cli:
        bad.append("bin/DANDORI passes secrets on env argv again")

    # launchd brief command and agent hook commands must quote paths safely.
    orig_root = launchd.ROOT
    try:
        launchd.ROOT = Path("/tmp/owner's desk")
        brief_plist = launchd.build("brief")
    finally:
        launchd.ROOT = orig_root
    brief_cmd = brief_plist["ProgramArguments"][-1]
    if "sync >>" not in brief_cmd or "'\"'\"'" not in brief_cmd:
        bad.append(f"launchd brief command did not shlex-quote apostrophe path: {brief_cmd!r}")
    hook_conf = agent.Claude().settings("refresh")
    pre_cmd = hook_conf["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    post_cmd = hook_conf["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    if "guard.py" not in pre_cmd or "compact.py" not in post_cmd:
        bad.append("agent.Claude.settings missing guard.py/compact.py hook commands")

    # check.py universal secret patterns catch common token formats.
    samples = {
        "Anthropic API key": "sk" + "-ant-" + "A" * 24,
        "Slack token": "xox" + "b-" + "1234567890-abcdef123456",
        "GitHub token": "ghp" + "_" + "A" * 36,
        "AWS access key ID": "AKIA" + "1234567890ABCDEF",
        "PEM private key": "-----BEGIN RSA " + "PRIVATE KEY-----",
    }
    pats = dict(check.SECRET_PATTERNS)
    for label, sample in samples.items():
        pat = pats.get(label)
        if pat is None or not pat.search(sample):
            bad.append(f"check.SECRET_PATTERNS missed synthetic {label}")

    return bad


def _check_board_concurrency() -> list[str]:
    bad: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-board-conc-") as td:
        base = Path(td)
        board_path = base / "board.json"
        lock_path = base / "board.lock"
        initial = {
            "version": 1,
            "checked_at": "2026-12-11T09:00:00+09:00",
            "next_id": 100,
            "tickets": [
                {
                    "id": "1001",
                    "ref": "CONC-1",
                    "title_en": "Concurrency ticket",
                    "items": [
                        {
                            "id": 1,
                            "title": "Existing item",
                            "state": "todo",
                            "urgency": "today",
                            "done_when": "Done",
                        }
                    ],
                    "events": [],
                }
            ],
        }
        io_util.atomic_write_text(board_path, json.dumps(initial), mode=0o600)

        errors: list[str] = []
        stop_readers = threading.Event()
        barrier = threading.Barrier(8)

        with mock.patch.object(B, "BOARD", board_path), mock.patch.object(B, "LOCKFILE", lock_path):
            def reader() -> None:
                while not stop_readers.is_set():
                    try:
                        # Hammer track_base=False so readers never evict writer bases.
                        B.load(track_base=False)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"reader: {exc}")
                        break

            def writer(idx: int) -> None:
                try:
                    data = B.load()
                    # Wait so all 8 writers share the same base snapshot while
                    # readers perform >64 read-only loads concurrently.
                    barrier.wait(timeout=5.0)
                    time.sleep(0.01 * (idx % 3))
                    data["tickets"][0]["items"].append({
                        "id": B.next_id(data),
                        "title": f"Thread {idx} item",
                        "state": "todo",
                        "urgency": "this-week",
                        "done_when": "Done",
                    })
                    data["tickets"][0]["events"].append({
                        "on": "2026-12-11",
                        "at": f"10:0{idx}",
                        "who": f"W{idx}",
                        "what": f"Event {idx}",
                        "where": "Slack",
                    })
                    B.save(data)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"writer {idx}: {exc}")

            readers = [threading.Thread(target=reader) for _ in range(3)]
            writers = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
            for r in readers:
                r.start()
            for w in writers:
                w.start()
            for w in writers:
                w.join()
            stop_readers.set()
            for r in readers:
                r.join()

        if errors:
            bad.append(f"concurrent board.save/load failed: {errors[0]}")
        else:
            final = B.load(board_path, track_base=False)
            titles = {it.get("title") for it in final["tickets"][0]["items"]}
            missing = [f"Thread {i} item" for i in range(8) if f"Thread {i} item" not in titles]
            if missing:
                bad.append(f"concurrent 3-way merge lost items: {missing}")
            events = {e.get("what") for e in final["tickets"][0]["events"]}
            missing_ev = [f"Event {i}" for i in range(8) if f"Event {i}" not in events]
            if missing_ev:
                bad.append(f"concurrent 3-way merge lost events: {missing_ev}")

    # Non-numeric item IDs must not crash next_id() or tick.show().
    weird = {
        "tickets": [
            {
                "ref": "WEIRD-1",
                "title_en": "Weird IDs",
                "items": [
                    {"id": "abc", "title": "Non-numeric", "state": "todo", "urgency": "today"},
                    {"id": 7, "title": "Numeric", "state": "todo", "urgency": "today"},
                ],
            }
        ]
    }
    try:
        nid = B.next_id(weird)
        if nid != 8:
            bad.append(f"board.next_id with non-numeric id returned {nid}, expected 8")
    except Exception as exc:  # noqa: BLE001
        bad.append(f"board.next_id crashed on non-numeric id: {exc}")

    buf = io.StringIO()
    try:
        with mock.patch("sys.stdout", buf):
            tick.show(weird)
    except Exception as exc:  # noqa: BLE001
        bad.append(f"tick.show crashed on non-numeric id: {exc}")

    return bad


def _check_people_concurrency() -> list[str]:
    bad: list[str] = []
    sample_b = {
        "tickets": [
            {
                "ref": "P-1",
                "events": [
                    {"on": "2026-12-11", "at": "09:00", "who": "Alice Smith, Kraken CE", "what": "Reviewed"},
                    {"on": "2026-12-11", "at": "09:05", "who": "Kenji Sato, EE", "what": "Confirmed"},
                ],
                "items": [
                    {
                        "id": 1,
                        "state": "waiting",
                        "waits_on": {"who": "Alice Smith, Kraken CE", "what": "PR", "chase_on": "2026-12-12"},
                    }
                ],
            }
        ]
    }
    errors: list[str] = []
    stop = threading.Event()
    people.load(sample_b)

    def reloader() -> None:
        for _ in range(30):
            try:
                people.load(sample_b)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"load: {exc}")
                break

    def finder() -> None:
        while not stop.is_set():
            try:
                if people.find("Alice") is None:
                    errors.append("people.find('Alice') saw empty/partial DIRECTORY mid-reload")
                    break
            except Exception as exc:  # noqa: BLE001
                errors.append(f"find: {exc}")
                break

    t_find = [threading.Thread(target=finder) for _ in range(3)]
    t_load = [threading.Thread(target=reloader) for _ in range(2)]
    for t in t_find + t_load:
        t.start()
    for t in t_load:
        t.join()
    stop.set()
    for t in t_find:
        t.join()

    if errors:
        bad.append(f"people concurrent load/find failed: {errors[0]}")
    return bad


def _check_audit_and_iso_fixes() -> list[str]:
    bad: list[str] = []
    # parse_iso('...Z') through targets and scout helpers.
    if targets.parse_iso("2026-12-11T00:30:00Z") is None:
        bad.append("targets.parse_iso failed on trailing Z timestamp")
    if scout._parse_iso("2026-12-11T00:30:00Z") is None:
        bad.append("scout._parse_iso failed on trailing Z timestamp")

    # audit.check_stale_prose: unsent draft 1 is valid; sent draft 1 or nonexistent draft 2 is flagged.
    b_ok = {
        "tickets": [
            {
                "ref": "T-1",
                "where_it_stands": "Ready to post draft 1.",
                "items": [
                    {
                        "id": 1,
                        "title": "Post reply",
                        "state": "todo",
                        "urgency": "today",
                        "steps": ["Send draft 1"],
                        "drafts": [{"target": "Slack #eng", "body_en": "Hi"}],
                    }
                ],
            }
        ]
    }
    rep_ok = audit.Report()
    audit.check_stale_prose(b_ok, rep_ok)
    if rep_ok.total:
        bad.append(f"audit.check_stale_prose false-positived on valid unsent draft 1: {rep_ok.groups}")

    b_stale = {
        "tickets": [
            {
                "ref": "T-2",
                "where_it_stands": "Ready to post draft 2.",
                "items": [
                    {
                        "id": 2,
                        "title": "Follow up",
                        "state": "todo",
                        "urgency": "today",
                        "drafts": [{"target": "Slack #eng", "body_en": "Hi", "sent": True}],
                    }
                ],
            },
            {
                "ref": "T-2b",
                "where_it_stands": "Ready to send draft 1.",
                "items": [
                    {
                        "id": 3,
                        "title": "Already sent",
                        "state": "todo",
                        "urgency": "today",
                        "drafts": [{"target": "Slack #eng", "body_en": "Hi", "sent": True}],
                    }
                ],
            },
        ]
    }
    rep_stale = audit.Report()
    audit.check_stale_prose(b_stale, rep_stale)
    if rep_stale.total < 2:
        bad.append(f"audit.check_stale_prose missed stale draft references: {rep_stale.groups}")

    # audit.check_duplicate_targets checks ALL unsent drafts on an item and skips sent drafts.
    b_dup = {
        "tickets": [
            {
                "ref": "T-3",
                "items": [
                    {
                        "id": 10,
                        "state": "todo",
                        "urgency": "today",
                        "drafts": [
                            {"target": "Slack #alpha", "body_en": "One"},
                            {"target": "Slack #shared-room", "body_en": "Two"},
                        ],
                    },
                    {
                        "id": 11,
                        "state": "todo",
                        "urgency": "today",
                        "drafts": [
                            {"target": "Slack #shared-room", "body_en": "Three"},
                        ],
                    },
                    {
                        "id": 12,
                        "state": "todo",
                        "urgency": "today",
                        "drafts": [
                            {"target": "Slack #shared-room", "body_en": "Already sent", "sent": True},
                        ],
                    },
                ],
            }
        ]
    }
    rep_dup = audit.Report()
    audit.check_duplicate_targets(b_dup, rep_dup)
    dup_hits = rep_dup.groups.get("Several drafts going to the same place", [])
    if len(dup_hits) != 1 or "10, 11" not in dup_hits[0] or "12" in dup_hits[0]:
        bad.append(f"audit.check_duplicate_targets mismatch: {rep_dup.groups}")

    return bad


def _check_quick_edit_and_mcp_and_agent() -> list[str]:
    bad: list[str] = []

    # quick_edit._apply_tick(..., "sent") must pass --sent, not fall through to done.
    captured_cmd: list[list[str]] = []

    def fake_run(cmd, *a, **kw):
        captured_cmd.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    with mock.patch("quick_edit.subprocess.run", side_effect=fake_run):
        res = quick_edit._apply_tick({"item_id": 5, "mode": "sent", "note": "posted in Slack"})
    if not res or not captured_cmd or "--sent" not in captured_cmd[0]:
        bad.append(f"quick_edit._apply_tick('sent') did not pass --sent: {captured_cmd}")

    # mcp_server stdio loop must return JSON-RPC -32602 on bad int arg and stay alive.
    in_lines = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "dandori_tick", "arguments": {"item_id": 1, "verb": "draft", "number": "not-an-int"}}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
    ]) + "\n"
    out_buf = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(in_lines)), mock.patch("sys.stdout", out_buf):
        rc = mcp_server.main()
    out_msgs = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    if rc != 0 or len(out_msgs) != 2:
        bad.append(f"mcp_server did not survive bad argument: rc={rc}, msgs={out_msgs}")
    else:
        if out_msgs[0].get("error", {}).get("code") != -32602:
            bad.append(f"mcp_server expected -32602 for bad int arg, got {out_msgs[0]}")
        if out_msgs[1].get("id") != 2 or "result" not in out_msgs[1]:
            bad.append(f"mcp_server did not answer follow-up ping: {out_msgs[1]}")

    # dandori_apply_patch must call keep.keep("mcp") before saving.
    keep_calls: list[str] = []
    with tempfile.TemporaryDirectory(prefix="dandori-mcp-patch-") as td:
        base = Path(td)
        board_path = base / "board.json"
        lock_path = base / "board.lock"
        io_util.atomic_write_text(
            board_path,
            json.dumps({"version": 1, "next_id": 1, "checked_at": "2026-12-11T09:00:00+09:00", "tickets": []}),
            mode=0o600,
        )
        with (
            mock.patch.object(B, "BOARD", board_path),
            mock.patch.object(B, "LOCKFILE", lock_path),
            mock.patch.object(mcp_server.T, "rebuild", return_value=None),
            mock.patch.object(keep, "keep", side_effect=lambda reason="": keep_calls.append(reason)),
        ):
            patch_res = mcp_server._call_tool_full("dandori_apply_patch", {"patch": {"swept": False}})
    if keep_calls != ["mcp"] or patch_res.get("isError"):
        bad.append(f"dandori_apply_patch did not call keep.keep('mcp'): calls={keep_calls}, res={patch_res}")

    # agent.tools_ready must respect deadline even if child never emits a newline.
    state_calls: list[int] = []

    class _FakeKind:
        name = "fake-test"
        stream: list[str] = []

        def command(self, model, job="refresh"):
            return [sys.executable, "-c", "import time; time.sleep(5)"]

        def env(self):
            return os.environ.copy()

        def signed_in(self):
            return True

        def mcp_states(self):
            state_calls.append(1)
            return {"asana": "needs-auth", "slack": "connected"}

    t0 = time.monotonic()
    ready, detail = agent.tools_ready(_FakeKind(), timeout=0.4)
    elapsed = time.monotonic() - t0
    if ready or elapsed > 2.5:
        bad.append(f"agent.tools_ready ignored deadline: ready={ready}, elapsed={elapsed:.2f}s, detail={detail}")

    # agent.blockers() must call mcp_states() once (not twice) when tools_ready fails.
    state_calls.clear()
    with mock.patch.object(doctor, "check_network", return_value={"status": "ok"}), \
            mock.patch.object(agent, "tools_ready", return_value=(False, "missing tools")):
        missing, _msg = agent.blockers(_FakeKind())
    if missing != ["asana"] or len(state_calls) != 1:
        bad.append(f"agent.blockers called mcp_states {len(state_calls)} times (missing={missing})")

    return bad


def _check_digest_hoisting_and_doctor() -> list[str]:
    bad: list[str] = []
    # Build a large board so digest.main() hits the scale-retry loop (> BUDGET)
    # and verify audit/calendar/scout precomputations run only once.
    big_tickets = []
    for i in range(18):
        big_tickets.append({
            "id": f"120000000000{i:04d}",
            "ref": f"BIG-{i}",
            "title_en": f"Big ticket {i} " + ("detail " * 25),
            "where_it_stands": "Long status summary " * 25,
            "asana": {"status": "In progress", "section": "Current Cycle", "completed": False},
            "events": [
                {"on": "2026-12-11", "at": "09:00", "who": "Alex", "what": "Update " * 20, "where": "Slack"}
                for _ in range(4)
            ],
            "items": [
                {
                    "id": i + 1,
                    "title": f"Item {i + 1}",
                    "state": "todo",
                    "urgency": "today",
                    "steps": ["Step " + ("text " * 15)],
                    "done_when": "Done",
                }
            ],
        })
    big_board = {
        "version": 1,
        "checked_at": "2026-12-11T09:00:00+09:00",
        "tickets": big_tickets,
    }
    counts = {"audit": 0, "cal": 0, "scout": 0}

    def fake_audit(b, rep):
        counts["audit"] += 1

    def fake_standup(b=None):
        counts["cal"] += 1
        return None

    def fake_seen():
        counts["scout"] += 1
        return {}

    board_calls = 0
    orig_board = digest._board

    def wrapped_board(*a, **kw):
        nonlocal board_calls
        board_calls += 1
        return orig_board(*a, **kw)

    out = io.StringIO()
    with (
        mock.patch.object(digest.B, "load", return_value=big_board),
        mock.patch.object(digest, "_board", side_effect=wrapped_board),
        mock.patch.object(digest.audit, "CHECKS", [fake_audit]),
        mock.patch.object(digest.plugins, "audit_checks", return_value=[]),
        mock.patch.object(digest.calendar_sync, "standup_notes", side_effect=fake_standup),
        mock.patch.object(digest.calendar_sync, "unread_notes", return_value=[]),
        mock.patch.object(digest.calendar_sync, "unfolded_room_notes", return_value=[]),
        mock.patch.object(digest.scout, "load_seen", side_effect=fake_seen),
        mock.patch.object(digest.scout, "pre_room_sync", return_value=None),
        mock.patch.object(digest.scout, "huddle_stale_today", return_value=[]),
        mock.patch.object(digest.targets, "configured_mcps", return_value={"asana", "slack"}),
        mock.patch.object(digest.targets, "active_canvases", return_value={}),
        mock.patch.object(digest.prioritize, "config", return_value={}),
        mock.patch.object(digest, "BUDGET", 4000),
        mock.patch("sys.argv", ["digest.py"]),
        mock.patch("sys.stdout", out),
    ):
        digest.main()

    if board_calls < 2:
        bad.append(f"digest scale retry did not trigger multiple renders (board_calls={board_calls})")
    if counts != {"audit": 1, "cal": 1, "scout": 1}:
        bad.append(f"digest scale retry re-ran precomputed checks: {counts}")

    # doctor.run_all() preserves deterministic check ordering when running in parallel.
    with (
        mock.patch.object(doctor, "check_server", return_value={"name": "srv", "status": "ok"}),
        mock.patch.object(doctor, "check_network", return_value={"name": "net", "status": "ok"}),
        mock.patch.object(doctor, "check_database", return_value={"name": "db", "status": "ok"}),
        mock.patch.object(doctor, "check_mcp", return_value={"name": "mcp", "status": "ok"}),
        mock.patch.object(doctor, "check_board_state", return_value=[{"name": "brd1", "status": "ok"}, {"name": "brd2", "status": "ok"}]),
    ):
        report = doctor.run_all()
    if [c["name"] for c in report["checks"]] != ["srv", "net", "db", "mcp", "brd1", "brd2"]:
        bad.append(f"doctor.run_all() check order drifted: {[c['name'] for c in report['checks']]}")

    return bad


def _check_serve_decomposition_and_flock() -> list[str]:
    """Verify Track 4 module re-exports, dead chat removal, CachedJson asks,
    render.stamps() parity, pre-flight flock mutual exclusion, and in-process act_on."""
    bad: list[str] = []
    import agent
    import board as B
    import notify
    import render
    import serve
    import serve_agent
    import serve_ai
    import serve_asks
    import settings
    import subprocess

    # 1. Dead chat cleanup
    if (ROOT / "core" / "render_chat.py").exists():
        bad.append("retired core/render_chat.py still exists")
    if "render_chat" in serve._RENDER_MODS:
        bad.append("render_chat still listed in serve._RENDER_MODS")

    # 2. Module re-exports from serve.py
    expected_exports = (
        "run_agent",
        "acquire_sweep_lock",
        "lock_held",
        "run_stream",
        "start_login",
        "sync_status_info",
        "board_checked_at",
        "load_asks",
        "save_ask",
        "forget_ask",
        "clear_asks",
        "pending_asks",
        "act_on",
        "ask_context",
        "open_in_ai",
        "_launch_in_terminal",
        "AI_TARGETS",
    )
    for name in expected_exports:
        if not hasattr(serve, name):
            bad.append(f"serve.py missing re-exported symbol {name}")
    if serve.run_agent is not serve_agent.run_agent:
        bad.append("serve.run_agent is not re-exported from serve_agent")
    if serve.load_asks is not serve_asks.load_asks:
        bad.append("serve.load_asks is not re-exported from serve_asks")
    if serve.open_in_ai is not serve_ai.open_in_ai:
        bad.append("serve.open_in_ai is not re-exported from serve_ai")

    # 3. Single-pass render.stamps() matches legacy render.stamp(True/False)
    full_s, board_s = render.stamps()
    if full_s != render.stamp(True) or board_s != render.stamp(False):
        bad.append("render.stamps() diverged from render.stamp(True/False)")

    # 4. Pre-flight flock mutual exclusion in run_agent()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        lock_file = tmp / "state" / "refresh.lock"
        tmp_dir = tmp / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        stale_marker = tmp_dir / "patch.json"
        agent_dir = tmp / "agent"
        other_marker = agent_dir / "tmp" / "patch.json"
        other_marker.parent.mkdir(parents=True)
        other_marker.write_text("{}", encoding="utf-8")
        seen_file = lock_file.parent / "scout-seen.json"
        stale_marker.write_text("{}", encoding="utf-8")

        entered_preflight = threading.Event()
        release_preflight = threading.Event()
        preflight_calls = 0

        class FakeRunner:
            name = "fake"

            def wait_for_credential(self, say=None, fresh=False):
                nonlocal preflight_calls
                preflight_calls += 1
                entered_preflight.set()
                release_preflight.wait(timeout=5.0)
                return False

        job_messages: list[tuple[str, str]] = []
        orig_set_job = serve_agent.set_job

        def capture_set_job(state, message="", *args, **kwargs):
            job_messages.append((state, message))
            orig_set_job(state, message, *args, **kwargs)

        with (
            mock.patch.object(serve, "LOCK", lock_file),
            mock.patch.object(serve_agent, "LOCK", lock_file),
            mock.patch.object(settings, "TMP_DIR", tmp_dir),
            mock.patch.object(settings, "agent_directory", return_value=agent_dir),
            mock.patch.object(serve, "BOARD", lock_file.parent / "board.json"),
            mock.patch.object(scout, "SEEN", seen_file),
            mock.patch.object(scout, "_seen_cache", None),
            mock.patch.object(agent, "pick", return_value=FakeRunner()),
            mock.patch.object(serve_agent, "blockers", return_value=(["account"], "locked")),
            mock.patch.object(serve_agent, "set_job", side_effect=capture_set_job),
        ):
            t1 = threading.Thread(target=serve.run_agent, args=("refresh",))
            t1.start()
            if not entered_preflight.wait(timeout=3.0):
                bad.append("first run_agent did not reach pre-flight")
            else:
                if not serve.lock_held():
                    bad.append("lock_held() returned False while first run_agent held pre-flight flock")
                if stale_marker.exists() or other_marker.exists():
                    bad.append("pre-flight failed to clear both isolated patch files")
                if not scout.load_seen().get("last_full_attempt_at"):
                    bad.append("pre-flight did not record its attempt in the isolated workspace")
                # Only the holder of the lock may clean either staging directory.
                other_marker.write_text("{}", encoding="utf-8")
                stale_marker.write_text("{}", encoding="utf-8")
                t2 = threading.Thread(target=serve.run_agent, args=("refresh",))
                t2.start()
                t2.join(timeout=3.0)
                if not stale_marker.exists() or not other_marker.exists():
                    bad.append("second run_agent touched tmp/*.json before acquiring flock")
                if preflight_calls != 1:
                    bad.append(f"second run_agent entered pre-flight while flock was held (calls={preflight_calls})")
                if not any("already running" in msg for _, msg in job_messages):
                    bad.append(f"contending run_agent did not report already running: {job_messages}")
            release_preflight.set()
            t1.join(timeout=3.0)

            if serve.lock_held():
                bad.append("lock_held() remained True after run_agent exited")
            if lock_file.exists() and lock_file.stat().st_size != 0:
                bad.append("refresh.lock was not truncated to 0 bytes after release")
            with serve.acquire_sweep_lock("refresh"):
                if not serve.lock_held():
                    bad.append("lock_held() returned False inside acquire_sweep_lock")
            if serve.lock_held():
                bad.append("lock_held() remained True after acquire_sweep_lock exited")

        # 5. CachedJson asks store + 0o600 permissions + in-process act_on
        asks_path = tmp / "state" / "asks.json"
        board_path = tmp / "state" / "board.json"
        board_lock = tmp / "state" / "board.lock"
        out_dir = tmp / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        io_util.atomic_write_text(
            board_path,
            json.dumps({
                "checked_at": "2026-12-11T09:00:00+09:00",
                "next_id": 10,
                "tickets": [{
                    "id": "t1",
                    "ref": "ACT-1",
                    "title_en": "Act On Test",
                    "items": [{
                        "id": 9,
                        "title": "Close me",
                        "state": "todo",
                        "urgency": "today",
                        "done_when": "Done",
                    }],
                    "events": [],
                }],
            }),
            mode=0o600,
        )
        with (
            mock.patch.object(serve, "ASKS", asks_path),
            mock.patch.object(serve_asks, "ASKS", asks_path),
            mock.patch.object(serve, "BOARD", board_path),
            mock.patch.object(serve_asks, "BOARD", board_path),
            mock.patch.object(B, "BOARD", board_path),
            mock.patch.object(B, "LOCKFILE", board_lock),
            mock.patch.multiple(keep, BOARD=board_path, HISTORY=board_path.parent / "history"),
            mock.patch.object(settings, "STATE_DIR", board_path.parent),
            mock.patch.object(settings, "OUTPUT_DIR", out_dir),
            mock.patch.object(notify, "sync_reminders_bg", lambda: None),
        ):
            serve.invalidate_asks_cache()
            serve.invalidate_render_cache()
            serve.save_ask({
                "id": "a1",
                "ref": "item:9",
                "question": "Can we close 9?",
                "state": "answered",
                "answer": "Yes.\n\nACTION: tick 9 done",
                "asked_at": "2026-12-11 09:05",
            })
            asks_mode = stat.S_IMODE(asks_path.stat().st_mode)
            if asks_mode != 0o600:
                bad.append(f"asks.json mode is {oct(asks_mode)}, expected 0o600")
            if len(serve.load_asks()) != 1:
                bad.append("load_asks() did not see saved ask after cache invalidation")

            orig_subproc_run = subprocess.run

            def block_tick_subproc(*args, **kwargs):
                cmd = args[0] if args else kwargs.get("args", ())
                if any("tick.py" in str(a) for a in cmd):
                    raise AssertionError(f"act_on unexpectedly spawned tick.py: {cmd!r}")
                return orig_subproc_run(*args, **kwargs)

            with mock.patch.object(subprocess, "run", side_effect=block_tick_subproc):
                code, res = serve.act_on({"id": "a1", "n": "9", "verb": "done", "who": ""})
            if code != 200 or "Marked 9 done" not in str(res.get("acted_on", "")):
                bad.append(f"in-process act_on failed: code={code} res={res}")
            after = B.load(board_path, track_base=False)
            if after["tickets"][0]["items"][0].get("state") != "done":
                bad.append("in-process act_on did not update item 9 to done")
            backups = list(keep.HISTORY.glob("board-*-tick-*.json"))
            if len(backups) != 1 or json.loads(backups[0].read_bytes())["tickets"][0]["id"] != "t1":
                bad.append("act_on did not preserve the temporary board in its own history")
            if serve.forget_ask("a1") != 1 or serve.load_asks() != []:
                bad.append("forget_ask() did not invalidate asks cache")
            serve.invalidate_asks_cache()
            serve.invalidate_render_cache()

    return bad


def _check_bundled_files() -> list[str]:
    import check
    bad = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        core = root / "core"
        core.mkdir()
        manifest = core / ".bundle-files"
        (core / "check.py").touch()
        manifest.write_text("core/check.py\n")
        with mock.patch.object(check.subprocess, "run", side_effect=AssertionError("Git unavailable")):
            if check.distribution_files(root) != ["core/check.py"]:
                bad.append("installed manifest was ignored")
            for extra in ("../outside", "core/missing", str(core / "check.py")):
                manifest.write_text("core/check.py\n" + extra + "\n")
                try:
                    check.distribution_files(root)
                except ValueError:
                    continue
                bad.append("invalid inventory entry accepted")
    return bad


def _check_handoff() -> list[str]:
    import subprocess
    import serve_ai as ai
    import scout
    import handoff_hook
    from contextlib import ExitStack
    from urllib.parse import unquote

    bad = []
    job = {"id": 7, "state": "todo", "title": "SensitiveTitle",
           "draft": {"body_en": "SelectedDraft", "target": "Review"},
           "drafts": [{"body_en": "OtherDraft", "target": "Other"}],
           "prepared": {"built_at": "2026-01-01", "files": [{"path": "PrivateFile"}]}}
    t = {"ref": "ABC", "id": "12", "items": [job, {"id": 8, "title": "OtherJob"}],
         "events": [{"on": "2026-01-02", "what": "NewFinding"}],
         "prep": {"script": "SpeakingLines"}}
    b = {"tickets": [t], "script": {"for_date": "2026-01-03"}}
    base = {"ref": "item:7", "draft": 1, "question": "UniqueQuestion",
            "follow_up": "PreviousAnswer", "mode": "work", "target": "chatgpt"}
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        def patch(obj, key, **kwargs):
            return stack.enter_context(mock.patch.object(obj, key, **kwargs))
        stack.enter_context(mock.patch.object(ai.settings, "TMP_DIR", tmp))
        loader = patch(ai.mcp_server.B, "load", return_value=b)
        patch(scout, "load_seen", return_value={"pending_since": "now"})
        run = patch(subprocess, "run")
        patch(ai.ide, "find", return_value="/Mock/Grok.app")
        patch(ai.ide, "info", return_value={"scheme": "cursor", "name": "Grok Build"})
        patch(ai, "_find_claude_app", return_value="/Mock/Claude.app")
        patch(ai, "_find_claude_cli", return_value="/Mock/claude")
        patch(ai, "_find_codex_app", return_value="/Mock/Codex.app")
        blocked = patch(ai, "_claude_links_blocked", return_value=False)
        server = ai.mcp_server
        rev = server._app_revision()
        result = server._call_tool_full("dandori_app_state", {"revision":rev})
        if not result["structuredContent"].get("unchanged") or loader.called:
            bad.append("idle host refresh reloaded the board")
        result = server._call_tool_full("dandori_board", {"focus":"7", "draft":1})
        if loader.call_count != 1 or result["structuredContent"]["board"]["revision"] != rev:
            bad.append("widget and focused context used different reads")
        for action in ({"item_id":7}, {"item_id":7, "verb":"invalid"},
                       {"item_id":7,"verb":"draft","number":-1}, {"verb":"done","item_id":"--rebuild"}):
            try:
                server._call_tool_full("dandori_tick", action)
                bad.append("MCP accepted an invalid job action")
            except ValueError:
                pass
        for override in ({"target": "oops"}, {"draft": 3}, {"draft": -1}, {"draft": True},
                         {"draft": 1.2}, {"ref": "item:99"}, {"ref": ""}, {"mode": "unknown"}):
            if ai.open_in_ai({**base, **override})[0] != 400:
                bad.append("invalid handoff accepted: " + str(override))
        for target in ai.PORTABLE:
            loader.reset_mock()
            code, result = ai.open_in_ai({**base, "target": target, "images": [{"data": "local-only"}]})
            brief = result.get("brief", "")
            if (code != 200 or result.get("opened") or not result.get("portable")
                    or loader.call_count != 1 or brief.count("UniqueQuestion") != 1
                    or any(word in brief for word in ("PrivateFile", "OtherDraft", "OtherJob", "local-only", str(ROOT)))
                    or any(word not in brief for word in ("SelectedDraft", "PreviousAnswer", "NewFinding",
                                                         "Recheck", "Sync pending", "Screenshots"))):
                bad.append("wrong scope, stale signal, image or request in " + target)
        _, script = ai.open_in_ai({**base, "draft": 0, "mode": "script", "ref": "ticket:ABC"})
        if "SpeakingLines" not in script["brief"] or "2026-01-03" not in script["brief"]:
            bad.append("speaking context omitted")
        if run.called or list(tmp.iterdir()):
            bad.append("portable or invalid request launched a process or saved data")

        paths = set()
        for target, prefix in (("cursor", "cursor://"), ("claude-desktop", "claude://"),
                               ("codex", "codex://"), ("claude-code", "Terminal")):
            run.reset_mock()
            loader.reset_mock()
            code, result = ai.open_in_ai({**base, "target": target})
            ctx = Path(result["context_file"])
            paths.add(ctx)
            if (code != 200 or not result["opened"] or loader.call_count != 1 or
                    stat.S_IMODE(ctx.stat().st_mode) != 0o600 or
                    ctx.read_text().count("UniqueQuestion") != 1):
                bad.append("invalid local context for " + target)
            cmd = unquote(str(run.call_args))
            if target == "claude-code":
                script_file = next(tmp.glob("*.command"))
                cmd += script_file.read_text()
                if stat.S_IMODE(script_file.stat().st_mode) != 0o700:
                    bad.append("Terminal script permissions")
            if (prefix not in cmd or ctx.name not in cmd or
                    any(x in cmd for x in ("SensitiveTitle", "UniqueQuestion", "SelectedDraft"))):
                bad.append("unsafe or incorrectly routed launch " + target)
        if len(paths) != 4 or (tmp / "ai-pending.json").exists():
            bad.append("handoffs may overwrite one another")
        blocked.return_value = True
        run.reset_mock()
        _, reply = ai.open_in_ai({**base, "target": "claude-desktop"})
        if not reply["fallback_copy"] or "claude://" in str(run.call_args_list):
            bad.append("managed deep link preference ignored")
        run.side_effect = subprocess.CalledProcessError(1, ["open"])
        _, reply = ai.open_in_ai({**base, "target": "codex"})
        if reply["opened"] or not reply["fallback_copy"]:
            bad.append("failed app launch reported success")
        before = handoff_hook._recorded("item:7")
        handoff_hook.remember_session("item:7", "../invalid", "terminal")
        if not before or handoff_hook._recorded("item:7") != before:
            bad.append("session registry accepted invalid ID")
        old = next(iter(paths))
        os.utime(old, (1, 1))
        keep = tmp / "ai-personal.md"
        keep.touch()
        os.utime(keep, (1, 1))
        ai._expire_handoffs(time.time())
        if old.exists() or not keep.exists():
            bad.append("handoff cleanup did not respect file scope")
    return bad


def main() -> int:
    problems = (
        _check_io_util()
        + _check_bundled_files()
        + _check_handoff()
        + _check_saved_file_boundaries()
        + _check_path_traversal_guards()
        + _check_quoting_and_secrets()
        + _check_board_concurrency()
        + _check_people_concurrency()
        + _check_audit_and_iso_fixes()
        + _check_quick_edit_and_mcp_and_agent()
        + _check_digest_hoisting_and_doctor()
        + _check_serve_decomposition_and_flock()
    )
    for p in problems:
        print(f"FAIL: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
