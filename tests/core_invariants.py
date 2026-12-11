#!/usr/bin/env python3
"""Security boundary and safe-I/O invariant tests for DANDORI Core.

Covers Track 1 hardening primitives so regressions fail `./core/check.py`:
- `io_util`: `0o600`/`0o700` atomic writes, concurrent thread safety, `flock`
  exclusivity, Python 3.9 `parse_iso` (`Z` suffix + timezone normalization),
  and `CachedJson` invalidation.
- Saved-file read confinement in `compact.py`, `scout.py`, and `calendar_sync.py`.
- Path traversal confinement in `quick_edit._resolve_local_doc`,
  `plugins.find_script`, and `settings._safe_client_dir`.
- Shell and AppleScript quoting in `agent.py`, `launchd.py`, `notify.py`,
  `remind.py`, and `bin/DANDORI`.
- Universal secret scanning in `check.py`.

Prints `FAIL: ...` lines for check.py and exits 1 on any failure.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
from datetime import timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
sys.path.insert(0, str(CORE))

import agent  # noqa: E402
import calendar_sync  # noqa: E402
import check  # noqa: E402
import compact  # noqa: E402
import io_util  # noqa: E402
import launchd  # noqa: E402
import notify  # noqa: E402
import plugins  # noqa: E402
import quick_edit  # noqa: E402
import remind  # noqa: E402
import scout  # noqa: E402
import settings  # noqa: E402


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
    if "refresh >>" not in brief_cmd or "'\"'\"'" not in brief_cmd:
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


def main() -> int:
    problems = (
        _check_io_util()
        + _check_saved_file_boundaries()
        + _check_path_traversal_guards()
        + _check_quoting_and_secrets()
    )
    for p in problems:
        print(f"FAIL: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
