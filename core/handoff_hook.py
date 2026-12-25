#!/usr/bin/env python3
"""Remember explicit Terminal sessions. Never inject a job into an unrelated chat.

Older installs still invoke this module on SessionStart. Running it directly
is intentionally a no-op.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import io_util

_SESSION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)

RESUME_FOR = 5 * 24 * 3600  # a job's session older than this starts fresh


def _sessions_path() -> Path:
    import settings
    return settings.TMP_DIR / "ai-sessions.json"


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def remember_session(key: str, session_id: str, via: str) -> None:
    """Record which Claude Code session is working on one job (`item:<n>` or
    `ticket:<ref>`), so the next press on it carries on in that session."""
    if not key or not _SESSION.fullmatch(session_id):
        return
    path = _sessions_path()
    try:
        with io_util.file_lock(path.with_suffix(".lock")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            cutoff = time.time() - 4 * RESUME_FOR
            data = {k: v for k, v in (data.items() if isinstance(data, dict) else [])
                    if isinstance(v, dict) and isinstance(v.get("at"), (float, int))
                    and v["at"] > cutoff}
            data[key] = {"id": session_id, "at": time.time(), "via": via}
            io_util.atomic_write_text(path, json.dumps(data) + "\n")
    except OSError:
        pass  # A successful launch should survive a failed cache write.


def _recorded(key: str) -> str:
    try:
        rec = json.loads(_sessions_path().read_text(encoding="utf-8")).get(key) or {}
        sid = str(rec.get("id") or "")
        return sid if _SESSION.fullmatch(sid) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def _fresh(paths: "list[Path]") -> bool:
    try:
        return any(time.time() - p.stat().st_mtime < RESUME_FOR for p in paths if p.exists())
    except OSError:
        return False


def recall_session(key: str) -> "tuple[str, bool]":
    """(session id, still running) for the job's session when its transcript
    was written in the last `RESUME_FOR`, else ("", False)."""
    sid = _recorded(key) if key else ""
    if not sid:
        return "", False
    home = _claude_home()
    if not _fresh(list((home / "projects").glob(f"*/{sid}.jsonl"))):
        return "", False
    live = False
    for f in (home / "sessions").glob("*.json"):
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
            if info.get("sessionId") == sid and os.name != "nt":
                pid = int(info.get("pid"))
                if pid <= 0:
                    continue
                os.kill(pid, 0)
                live = True
                break
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sid, live
