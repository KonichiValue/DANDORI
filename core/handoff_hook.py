#!/usr/bin/env python3
"""Hand a "Work on this in Claude Desktop" press to the session it opened.

Kraken's MDM sets `disableDeepLinkRegistration` for the Claude app, which then
drops every `claude://` link, and a folder handed to the app opens in Cowork
rather than the Code tab. So the button can only bring the app forward with the
prompt on the clipboard and say "Code tab, Cmd+N, Cmd+V". Where links do work,
the app only *seeds* the composer with the prompt and keeps an older draft
instead. Either way the session can start with nothing but the owner's own
words and no idea which job they were looking at.

`serve.open_in_ai()` therefore also writes `tmp/ai-pending.json`, and this
script runs as the project's SessionStart hook (`.claude/settings.json`). The
first attended session to start in this folder within `WINDOW` of a press
claims it: the prompt goes in as context, and the file is renamed so a second
session does not pick it up too. The claiming session is recorded in
`tmp/ai-sessions.json` as that job's, the same registry the Terminal launch
writes, so the next Claude Code press on the job carries on in it. Headless runs (`agent.py` sets
`DANDORI_HEADLESS`) and the Terminal launch, whose prompt is its first message
(`DANDORI_PROMPT_SENT`), never claim it.

Prints nothing and exits 0 whenever there is nothing to hand over, so a broken
or missing file can never stop a session from starting.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

WINDOW = 15 * 60  # seconds between the press and the session starting


RESUME_FOR = 5 * 24 * 3600  # a job's session older than this starts fresh


def pending_path() -> Path:
    import settings
    return settings.TMP_DIR / "ai-pending.json"


def _sessions_path() -> Path:
    import settings
    return settings.TMP_DIR / "ai-sessions.json"


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def remember_session(key: str, session_id: str, via: str) -> None:
    """Record which Claude Code session is working on one job (`item:<n>` or
    `ticket:<ref>`), so the next press on it carries on in that session."""
    if not key or not session_id:
        return
    path = _sessions_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = {"id": session_id, "at": time.time(), "via": via}
    cutoff = time.time() - 4 * RESUME_FOR
    data = {k: v for k, v in data.items() if isinstance(v, dict) and float(v.get("at") or 0) > cutoff}
    try:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _recorded(key: str) -> str:
    try:
        rec = json.loads(_sessions_path().read_text(encoding="utf-8")).get(key) or {}
        return str(rec.get("id") or "")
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
            if info.get("sessionId") == sid:
                os.kill(int(info.get("pid")), 0)
                live = True
                break
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sid, live


def claim(now: float | None = None) -> dict | None:
    """Take the pending handoff if it is fresh, or return None."""
    path = pending_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = time.time() if now is None else now
    age = now - float(data.get("created_at") or 0)
    claimed = path.with_name("ai-pending.claimed.json")
    try:
        path.replace(claimed)
    except OSError:
        return None  # another session claimed it a moment ago
    if not (0 <= age <= WINDOW) or not data.get("prompt"):
        return None
    return data


def main() -> int:
    if os.environ.get("DANDORI_HEADLESS") == "1" or os.environ.get("DANDORI_PROMPT_SENT") == "1":
        return 0
    try:
        hook_in = json.load(sys.stdin)
    except ValueError:
        hook_in = {}
    if hook_in.get("source") not in (None, "startup"):
        return 0  # a resume, /clear or compaction is not a new press
    data = claim()
    if not data:
        return 0
    remember_session(str(data.get("key") or ""), str(hook_in.get("session_id") or ""), "desktop")
    pressed = time.strftime("%H:%M", time.localtime(float(data["created_at"])))
    context = (
        f"This session was opened from the DANDORI page's Work on this button at {pressed}"
        f" ({str(data.get('subject') or 'the board').rstrip('.')}). The app may not have sent that"
        " button's prompt, so the owner's first message may be a paste of it, a short \"go\", or"
        " a question that assumes you know the job. Unless their first message is clearly about"
        " something else, treat the prompt below as their request:\n\n"
        + str(data["prompt"])
    )
    json.dump(
        {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}},
        sys.stdout,
        ensure_ascii=False,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # never block a session from starting
        sys.exit(0)
