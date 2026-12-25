#!/usr/bin/env python3
"""Every meeting on the owner's calendar, kept where the page can draw it.

The week strip used to know two rooms, the standup and the weekly, because
those were the ones `sessions` on the board carried. Everything else the owner
walked into (a programme-wide meeting, a session with the client, a huddle)
they found by opening Google Calendar, and its notes by opening the event again
afterwards. So the desk was a one-stop shop for the work and not for the day.

This reads the calendar and writes `state/calendar.json`, which the page draws
from beside the board. It is not on the board on purpose: a meeting is a fact
about the owner's week, not a job, and a sweep rewriting tickets has no business
touching it. Nothing here ever writes to the calendar; the run that reads it is
handed exactly one tool, the search.

A reviewed calendar_search_events mapping can read the window directly.
Otherwise the read goes through a headless Claude run because the Google connection is an
MCP server behind the hub and there is no other way in. It is the cheapest run
this repo makes: Haiku, one tool, no project instructions, about 8 cents. The
tool's answer is too long for the model to read and is saved to a file, which is
the point: this reads that file directly, so the events arrive exactly as Google
sent them and the model is never asked to repeat 190KB of JSON.

    ./calendar_sync.py            fetch now, print what it found
    ./calendar_sync.py --show     print what is stored, fetch nothing
"""

from __future__ import annotations

import hashlib
import json
import os
import heapq
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import io_util  # noqa: E402
import settings  # noqa: E402
STORE = settings.STATE_DIR / "calendar.json"
# When it last looked, kept apart from the events. The page reloads when
# calendar.json changes, and an hourly look that found nothing new should not
# take the page away from the owner.
SEEN = settings.STATE_DIR / "calendar-seen.json"
LOCK = settings.STATE_DIR / "calendar.lock"

_store_cache: io_util.CachedJson | None = None
_seen_cache: io_util.CachedJson | None = None

TOOL = "mcp__google__calendar_search_events"

# Words that make a meeting about Kraken delivery work whatever the client or
# the workstream. The owner's own words (the workstream, the client's names,
# `calendar.work_words` in config.json) come from settings.work_words().
KRAKEN_WORDS = ("cdl",)
# An attachment that is the meeting's notes rather than its slides. The
# Japanese words are what Meet and Docs call notes in a Japanese locale.
NOTES = re.compile(r"gemini|メモ|notes|transcript|議事録|minutes", re.I)


def model() -> str:
    """The cheap model the calendar read runs on: Haiku, unless overridden."""
    return settings.env("CALENDAR_MODEL") or settings.model_id("haiku")


def _word(w: str) -> str:
    """One work word as a pattern. A short Latin word (a client's initials, CE)
    must stand on its own, or two letters would match inside every title. A
    space inside a name may be missing or a hyphen, as titles write it."""
    text = r"[\s\-]?".join(re.escape(p) for p in w.lower().split())
    if len(w) <= 3 and re.fullmatch(r"[A-Za-z0-9]+", w):
        return rf"(?<![a-z0-9]){text}(?![a-z0-9])"
    return text


def work_rx() -> re.Pattern | None:
    """A title that is about this work even when no client address is on the
    invite. Built at call time, so an edit to config.json reaches a running
    server. None when there are no words at all."""
    words = sorted({w for w in settings.work_words() + KRAKEN_WORDS if w}, key=len, reverse=True)
    if not words:
        return None
    return re.compile("|".join(_word(w) for w in words), re.I)


def window(today: date | None = None) -> tuple[date, date]:
    """Monday of last week to the Friday after next: the weeks the strip flips to."""
    today = today or settings.now().date()
    monday = today - timedelta(days=today.weekday())
    if today.weekday() >= 5:
        monday += timedelta(days=7)
    return monday - timedelta(weeks=1), monday + timedelta(weeks=2, days=5)


# Words in an all-day calendar event that mark the owner out of office / PTO.
OFF_RX = re.compile(
    r"\b(?:pto|ooo|out\s+of\s+office|vacation|annual\s+leave|paid\s+leave|holiday|day\s+off|leave)\b"
    r"|\boff\b|休暇|有給|有休|不在|休み",
    re.I,
)
# All-day working-location / company notice events that do not mean the owner is off.
NOT_OFF_RX = re.compile(r"^\s*(?:home|office|wfh|remote|hybrid|in\s+office)\s*$|office\s+close", re.I)


def off_days(raw: dict, me: str) -> list[str]:
    """ISO date strings if `raw` is an all-day or OOO event saying the owner is off."""
    if raw.get("status") == "cancelled":
        return []
    is_ooo = raw.get("event_type") == "outOfOffice"
    if not is_ooo and not raw.get("all_day"):
        return []
    people = raw.get("attendees") or []
    if people:
        mine = next((a for a in people if str(a.get("email", "")).lower() == me), None)
        if not mine or mine.get("response_status") == "declined":
            return []
    title = str(raw.get("summary") or "").strip()
    if not is_ooo and (not title or NOT_OFF_RX.search(title) or not OFF_RX.search(title)):
        return []
    start_iso = str(raw.get("start") or "")[:10]
    end_iso = str(raw.get("end") or "")[:10]
    try:
        cur = date.fromisoformat(start_iso)
    except ValueError:
        return []
    try:
        stop = date.fromisoformat(end_iso)
    except ValueError:
        stop = cur + timedelta(days=1)
    # Google Calendar all-day end is exclusive; an OOO event ending at 18:00 on the same day has stop == cur.
    if stop <= cur:
        stop = cur + timedelta(days=1)
    days = []
    while cur < stop and len(days) < 31:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def tidy(raw: dict, me: str, work: re.Pattern | None = None) -> dict | None:
    """One event the way the page uses it, or None for one it never draws.

    Declined, cancelled and all-day events go: an all-day "Home" is the owner's
    working location, not a meeting, and a declined one is a room they are not in.
    `work` is the title pattern from work_rx(), passed in so a whole week is
    matched against one compiled pattern.
    """
    if work is None:
        work = work_rx()
    if raw.get("status") == "cancelled" or raw.get("all_day"):
        return None
    start, end = str(raw.get("start") or ""), str(raw.get("end") or "")
    if len(start) < 16:
        return None
    people = raw.get("attendees") or []
    mine = next((a for a in people if str(a.get("email", "")).lower() == me), None)
    answer = (mine or {}).get("response_status") or ("accepted" if not people else "needsAction")
    if answer == "declined":
        return None
    emails = [str(a.get("email", "")).lower() for a in people]
    # A meeting with one of the client's own domains on the invite is a room
    # where the client hears from the owner, which is the thing worth drawing
    # loudly.
    domains = settings.client_domains()
    client = any(e.endswith(d) for e in emails for d in domains)
    title = str(raw.get("summary") or "(no title)").strip()
    notes = [
        {"title": str(a.get("title") or "Notes"), "url": str(a.get("file_url") or "")}
        for a in raw.get("attachments") or []
        if a.get("file_url") and "document" in str(a.get("mime_type") or "")
        and NOTES.search(str(a.get("title") or ""))
    ]
    return {
        "id": str(raw.get("id") or ""),
        "title": title,
        "date": start[:10],
        "at": start[11:16],
        "until": end[11:16] if end[:10] == start[:10] else "",
        "start": start,
        "end": end,
        "answer": answer,
        "join": str(raw.get("conference_url") or ""),
        "link": str(raw.get("html_link") or ""),
        "notes": notes,
        "client": client,
        "work": bool(client or (work and work.search(title))
                     or any(rx.search(title) for rx, _ in records())),
        "people": len(people),
    }


def _page(body) -> dict | None:
    """Read inline and trusted saved responses without treating event text as a path."""
    import compact

    if isinstance(body, dict) and (body.get("isError") or body.get("is_error")):
        return None
    text = compact.response_text(body)
    try:
        data = json.loads(text)
    except ValueError:
        saved = compact.SAVED_FILE_RE.search(text)
        if not saved:
            return None
        try:
            data = json.loads(compact.read_saved_file(saved.group(1)) or "")
        except ValueError:
            return None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        try:
            data = json.loads(data[0].get("text") or "")
        except (TypeError, ValueError):
            return None
    if (not isinstance(data, dict) or data.get("error") or data.get("isError")
            or not isinstance(data.get("items"), list)
            or any(not isinstance(e, dict) or not e.get("id") for e in data["items"])):
        return None
    token = data.get("next_page_token") or data.get("nextPageToken")
    if (data.get("has_more") and not token) or (token and not isinstance(token, str)):
        return None
    return {"items": data["items"], "next_page_token": token}


def _calendar_hook(folder: Path) -> int:
    """Keep the event data local. Only the pagination token goes back to the model."""
    event = json.load(sys.stdin)
    if event.get("tool_name") != TOOL:
        return 0
    page = _page(event.get("tool_response"))
    if page is None:
        return 0  # Older or unknown envelopes still go through the stream parser.
    path = folder / f"{time.time_ns()}-{os.getpid()}.json"
    io_util.atomic_write_text(path, json.dumps([event.get("tool_input"), page]), mode=0o600)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedMCPToolOutput": json.dumps({"next_page_token": page["next_page_token"]}),
    }}))
    return 0


def _stream_pages(stream: str):
    calls = {}
    for line in stream.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") not in ("assistant", "user"):
            continue
        for part in (row.get("message") or {}).get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") == TOOL:
                calls[part.get("id")] = part.get("input")
            if part.get("type") == "tool_result" and not part.get("is_error"):
                page = _page(part.get("content"))
                if page is not None:
                    yield calls.get(part.get("tool_use_id")), page


def _complete_window(pages, expected: dict | None = None) -> list[dict] | None:
    """Take the first complete traversal. Never mix a retry into an earlier page."""
    out = []
    token = None
    used = set()
    for args, page in pages:
        if expected is not None:
            if not isinstance(args, dict) or any(args.get(k) != v for k, v in expected.items()):
                continue
            if any(v is not None for k, v in args.items() if k not in (*expected, "page_size", "page_token")):
                continue
        if isinstance(args, dict):
            requested = args.get("page_token")
            if not requested:
                out = []
                used.clear()
            elif requested != token or requested in used:
                continue
            else:
                used.add(requested)
        out.extend(page["items"])
        token = page["next_page_token"]
        if not token:
            return out
    return None


def results(stream: str) -> list[dict]:
    """Read a complete calendar response from a legacy stream."""
    return _complete_window(_stream_pages(stream)) or []


def _claude_window(kind, expected, timeout):
    import agent

    with tempfile.TemporaryDirectory(prefix="dandori-calendar-") as td:
        folder = Path(td)
        hook = shlex.join([sys.executable, str(Path(__file__).resolve()), "--hook", td])
        cmd = [
            kind.binary, "--print", "--model", model(),
            "--tools", "ToolSearch", "--allowedTools", TOOL,
            "--setting-sources", "user",
            *agent.strict_mcp_flags(("google",)),
            "--settings", json.dumps({
                "apiKeyHelper": "printenv ANTHROPIC_API_KEY",
                "env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0"},
                "hooks": {"PostToolUse": [{"matcher": TOOL,
                    "hooks": [{"type": "command", "command": hook, "timeout": 20}]}]},
            }),
            "--output-format", "stream-json", "--verbose",
        ]
        # Everything but the one search is taken away, so the run cannot write
        # to the calendar or reach anything else even if it wanted to.
        db = settings.database_mcp()
        for gone in ("mcp__dandori__*", "mcp__incident_io__*", "mcp__miro__*",
                     "mcp__asana__*", "mcp__slack__*", "mcp__notion__*",
                     *((f"mcp__{db}__*",) if db else ()), "mcp__glean*", "mcp__google__gmail_*",
                     "mcp__google__drive_*", "mcp__google__sheets_*", "mcp__google__slides_*",
                     "mcp__google__calendar_create*", "mcp__google__calendar_update*",
                     "mcp__google__calendar_delete*", "mcp__google__calendar_respond*",
                     "mcp__google__calendar_suggest*", "mcp__google__search*"):
            cmd += ["--disallowedTools", gone]
        prompt = (
            f"Call {TOOL} once with {json.dumps(dict(expected, page_size=250))}. "
            "Python stores each page. Repeat with the same arguments and page_token ONLY "
            "for an explicit non-empty next_page_token. If the tool reports a saved file, "
            "do not open it or repeat the search. Reply only DONE."
        )
        try:
            ran = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                                 cwd="/tmp", env=kind.env(), timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"error": f"the calendar read ran past {timeout}s"}
        raw = None
        if ran.returncode == 0:
            pages = (json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json")))
            raw = _complete_window(pages, expected)
            if raw is None:
                raw = _complete_window(_stream_pages(ran.stdout), expected)
    if raw is None:
        if agent.KEY_REFUSED_RE.search(f"{ran.stdout}\n{ran.stderr}"):
            kind.forget_credential()
            return {"error": "The calendar could not use the model credential. Check Connections."}
        return {"error": "Calendar read incomplete. Keeping the last verified snapshot and retrying."}
    return raw


def fetch(timeout: int = 240) -> dict:
    """Read the calendar now and store it. Returns what was stored, or an error."""
    sys.path.insert(0, str(ROOT))
    import agent  # noqa: E402  (stdlib-only repo; agent.py sits beside this)

    try:
        lock_cm = io_util.file_lock(LOCK, blocking=False, metadata=f"{os.getpid()}\n")
        lock_cm.__enter__()
    except BlockingIOError:
        return {"error": "a calendar read is already running"}
    try:
        import connector_scout as direct
        try:
            servers = direct.policy()
        except direct.ConnectorError as ex:
            return {"error": str(ex)}
        first, last = window()
        after = last + timedelta(days=1)
        expected = {"calendar_id": "primary",
                    "time_min": f"{first.isoformat()}T00:00:00{settings.offset(first)}",
                    "time_max": f"{after.isoformat()}T00:00:00{settings.offset(after)}"}
        if direct.calendar_enabled(servers):
            try:
                raw = direct.calendar(servers, expected, timeout)
            except direct.ConnectorError as ex:
                return {"error": str(ex), "retry_after": ex.retry_after}
        else:
            kind = agent.pick("claude")
            if kind is None or kind.name != "claude":
                return {"error": "Claude Code is not available to read the calendar"}
            raw = _claude_window(kind, expected, timeout)
            if isinstance(raw, dict):
                return raw
        me = settings.owner_email()
        work = work_rx()
        seen: dict[str, dict] = {}
        off_set: set[str] = set()
        for r in raw:
            off_set.update(off_days(r, me))
            e = tidy(r, me, work)
            if e and e["id"] not in seen:
                seen[e["id"]] = e
        events = sorted(seen.values(), key=lambda e: (e["start"], e["title"]))
        off = sorted(off_set)
        now = settings.now().isoformat(timespec="seconds")
        data = {"from": first.isoformat(), "to": last.isoformat(), "events": events, "off_days": off}
        prev = load_raw()
        io_util.ensure_private_dir(STORE.parent)
        if any(prev.get(k) != v for k, v in data.items()):
            data["fetched_at"] = now
            io_util.atomic_write_text(
                STORE,
                json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                mode=0o600,
            )
            if _store_cache is not None:
                _store_cache.invalidate()
        io_util.atomic_write_text(
            SEEN,
            json.dumps({"at": now, "events": len(events)}) + "\n",
            mode=0o600,
        )
        if _seen_cache is not None:
            _seen_cache.invalidate()
        return {"at": now, "events": len(events), "from": data["from"], "to": data["to"]}
    finally:
        lock_cm.__exit__(None, None, None)


def _norm_now(now: datetime | None) -> datetime:
    if now is None:
        return settings.now()
    if now.tzinfo is None:
        return now.replace(tzinfo=settings.tz())
    return now


def load_raw() -> dict:
    global _store_cache
    if _store_cache is None or _store_cache.path != STORE:
        _store_cache = io_util.CachedJson(STORE)
    data = _store_cache.load({}, copy_value=False)
    return data if isinstance(data, dict) else {}


def seen_at() -> str:
    """When the calendar was last read, whether or not it had changed."""
    global _seen_cache
    snapshot = load_raw()
    if not isinstance(snapshot.get("events"), list):
        # An isolated heartbeat cannot make a missing or corrupt snapshot fresh.
        return ""
    if _seen_cache is None or _seen_cache.path != SEEN:
        _seen_cache = io_util.CachedJson(SEEN)
    data = _seen_cache.load(None, copy_value=False)
    if isinstance(data, dict) and data.get("at"):
        return str(data.get("at") or "")
    return str(snapshot.get("fetched_at") or "")


def events_on(day: str) -> list[dict]:
    return [e for e in load_raw().get("events") or [] if e.get("date") == day]


def owner_off_days() -> set[str]:
    """ISO dates where the owner's calendar marks them out of office / PTO."""
    return {str(d)[:10] for d in load_raw().get("off_days") or [] if d}


_EPOCH = datetime(1970, 1, 1)
_MICROSECOND = timedelta(microseconds=1)


def _native_plan(now: datetime | None, calendar: dict | None = None, automatic: bool = True) -> dict | None:
    """Pass only clocks and check state to the running native workspace.

    The timezone database lives in the host. Converting both ends of the
    calculation here lets Rust do local weekday arithmetic without assuming
    the UTC offset on Monday is the same as the one on Friday.
    """
    if not getattr(sys, "_dandori_store", None):
        return None
    import workspace_app
    worker = workspace_app.current_native_store()
    if worker is None:
        return None
    now = _norm_now(now)
    then = io_util.parse_iso(seen_at(), default_tz=settings.tz())

    def civil(moment):
        local = moment.astimezone(now.tzinfo).replace(tzinfo=None)
        return (local - _EPOCH) // _MICROSECOND

    request = dict(now=civil(now), checked=civil(then) if then else None,
                   ends=[civil(end) for end in _awaiting_notes(now)])
    if calendar is not None:
        request["status"] = dict(state=calendar["state"], automatic=automatic,
                                 retry_after=int(calendar.get("retry_after", 0)),
                                 limited_until=int(calendar.get("limited_until", 0)))
    result = worker.calendar_plan(**request)
    local_next = _EPOCH + timedelta(microseconds=result.pop("next_local"))
    next_at = int(local_next.replace(tzinfo=now.tzinfo).timestamp())
    floor = result.pop("not_before", next_at)
    result["next"] = max(next_at, floor) if floor is not None else None
    result["checked"] = int(then.timestamp()) if then else None
    return result


def check_plan(now: datetime | None = None) -> dict:
    """One timing decision for the scheduler and its visible receipt.

    Only describe actual calendar reads. Finding a document and incorporating
    its contents into a delivery brief are separate operations.
    """
    if (plan := _native_plan(now)) is not None:
        del plan["stale"]
        return plan
    now = _norm_now(now)
    then = io_util.parse_iso(seen_at(), default_tz=settings.tz())
    pending = [end for end in _awaiting_notes(now) if now - end <= timedelta(hours=2)]
    target = then + timedelta(hours=1) if then else now
    for end in pending:
        age = now - end
        first = end + timedelta(minutes=2)
        if then is None or then < first:
            target = min(target, first)
        else:
            interval = 5 if age < timedelta(minutes=30) else 15
            target = min(target, then + timedelta(minutes=interval))
    # Outside work hours checks resume at the next weekday opening.
    late = then is None or now - target > timedelta(seconds=65)
    target = max(now, target)
    if target.hour >= 20:
        target = (target + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    if target.hour < 7:
        target = target.replace(hour=7, minute=0, second=0, microsecond=0)
    while target.weekday() >= 5:
        target = (target + timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    return {"checked": int(then.timestamp()) if then else None, "waiting": len(pending),
            "next": int(target.timestamp()), "due": target <= now, "late": late and target <= now}


def check_receipt(now: datetime, calendar: dict, automatic: bool) -> dict:
    if (plan := _native_plan(now, calendar, automatic)) is not None:
        del plan["stale"]
        return plan
    plan = check_plan(now)
    retry = max(calendar.get("retry_after", 0), calendar.get("limited_until", 0))
    plan["next"] = max(plan["next"], int(retry)) if automatic else None
    plan["failed"] = calendar["state"] == "failed"
    # The calendar loop wakes once a minute. Becoming due is normal.
    plan["behind"] = plan["failed"] or (automatic and plan["late"] and calendar["state"] != "running")
    return plan


def due(now: datetime | None = None) -> bool:
    return check_plan(now)["due"]


def watching_notes(now: datetime) -> bool:
    if (plan := _native_plan(now)) is not None:
        return bool(plan["waiting"])
    return any(now - end <= timedelta(hours=2) for end in _awaiting_notes(now))


_notes_cache: tuple | None = None


def _awaiting_notes(now: datetime) -> list[datetime]:
    """When each work meeting since yesterday ended, for those that have ended
    without Gemini's notes on them yet. A shared running doc is not Gemini's
    notes, so only those count."""
    global _notes_cache
    now = _norm_now(now)
    tz, today = settings.tz(), now.date()
    events = load_raw().get("events")
    if not isinstance(events, list):
        _notes_cache = None
        return []
    # CachedJson replaces the list on each calendar revision. Cache only
    # grouping and parsing. An end can become relevant even on a quiet day.
    cached = _notes_cache
    if cached and cached[0] is events and cached[1:3] == (tz, today):
        return [end for end in cached[3] if end <= now]
    ends = []
    days = {(today - timedelta(days=1)).isoformat(): [], today.isoformat(): []}
    for event in events:
        if isinstance(event, dict) and event.get("date") in days:
            days[event["date"]].append(event)
    for group in days.values():
        for call in _calls(group):
            if any(GEMINI.search(n.get("title", "")) for e in call for n in e.get("notes") or []):
                continue
            end = max((at for e in call if (at := io_util.parse_iso(e.get("end"), default_tz=tz))),
                      default=None)
            if end is not None:
                ends.append(end)
    _notes_cache = (events, tz, today, tuple(ends))
    return [end for end in ends if end <= now]


def stale_for_sweep(now: datetime | None = None) -> bool:
    """One preflight read if a meeting ended since the last successful read."""
    if (plan := _native_plan(now)) is not None:
        return plan["stale"]
    now = _norm_now(now)
    last = seen_at()
    then = io_util.parse_iso(last, default_tz=settings.tz()) if last else None
    if then is None:
        return True
    return any(then < end for end in _awaiting_notes(now))


def _title_rx(name: str) -> re.Pattern | None:
    """A meeting name as a title pattern: a trailing "(...)" dropped, case and
    the spacing or hyphens between words ignored."""
    name = re.sub(r"\s*\([^)]*\)\s*$", "", str(name or "")).strip()
    words = [re.escape(w) for w in re.split(r"[\s\-]+", name) if w]
    return re.compile(r"[\s\-]*".join(words), re.I) if words else None


def records() -> list[tuple[re.Pattern, str]]:
    """Which board record already says a room's notes were read.

    The main standup's notes go in `meeting_note`, matched by
    `meeting.notes_title` or its name. The programme-wide meetings in
    `meeting.also` share `migration_note`, unless an entry names another
    record with `"record"` (an empty one keeps that room out of the check).
    Read at call time, so a config edit reaches a running server.
    """
    m = settings.meeting()
    out = []
    for name in {settings.notes_title(), str(m.get("name") or "")}:
        rx = _title_rx(name)
        if rx:
            out.append((rx, "meeting_note"))
    for a in m.get("also") or []:
        if not isinstance(a, dict):
            continue
        rec = str(a.get("record", "migration_note") or "")
        rx = _title_rx(str(a.get("notes_title") or a.get("name") or ""))
        if rx and rec:
            out.append((rx, rec))
    return out


# Gemini writes one document per meeting. The other attachments are running
# documents shared by every occurrence of a series, so they are a Notes link on
# the strip but never evidence that a meeting is new. The Japanese is the title
# Gemini gives its notes in a Japanese locale.
GEMINI = re.compile(r"gemini|によるメモ", re.I)


def read_docs(board: dict) -> set[str]:
    """Every Google doc the board shows a sweep has read, by document id.

    A doc is read when a note record (`meeting_note`, `migration_note`, an
    `other_notes` row) links it, or when a timeline event cites it as its
    `source_url`. Compared by id, so the calendar's `?usp=meet_tnfm_calendar`
    link and a sweep's `/edit` one are the same doc.
    """
    out: set[str] = set()
    for key in ("meeting_note", "migration_note"):
        out.add(doc_id((board.get(key) or {}).get("url")))
    for n in board.get("other_notes") or []:
        out.add(doc_id(n.get("url")))
    for t in board.get("tickets") or []:
        for ev in t.get("events") or []:
            out.add(doc_id(ev.get("source_url")))
    out.discard("")
    return out


def unread_notes(board: dict, days: int = 14) -> list[dict]:
    """Work meetings with Gemini notes no sweep has read yet, newest first.

    Read means the doc is one `read_docs` names, or `other_notes` has the
    meeting by its day and title, or the record that room belongs to is dated
    a later day (an earlier run of the room nobody went back for). A record
    dated the same day does not count on its date alone: the post run or step
    R may have filled it from a Notion note before Gemini's doc was written, and
    the Gemini doc, with its transcript, is the better source and still has to
    be read. This is what tells a refresh which rooms happened since it last
    looked, and what the page counts as notes to fold in.
    """
    urls: set[str] = set()
    named: list[tuple[str, str]] = []
    for n in board.get("other_notes") or []:
        urls.add(str(n.get("url") or ""))
        title = re.sub(r"\s+\d{1,2}:\d{2}.*$", "", str(n.get("title") or "")).strip().lower()
        named.append((str(n.get("date") or ""), title))
    for key in ("meeting_note", "migration_note"):
        urls.add(str((board.get(key) or {}).get("url") or ""))
    urls.discard("")
    seen = read_docs(board)
    now = settings.now()
    floor = (now.date() - timedelta(days=days)).isoformat()
    rooms = records()
    out = []
    tz = settings.tz()
    for e in load_raw().get("events") or []:
        gem = [n for n in e.get("notes") or [] if GEMINI.search(n.get("title", ""))]
        if not e.get("work") or not gem or e["date"] < floor:
            continue
        end = io_util.parse_iso(e.get("end"), default_tz=tz)
        if end is None or end.timestamp() > now.timestamp():
            continue
        rec = next((k for rx, k in rooms if rx.search(e["title"])), "")
        if rec:
            # A citation on a ticket or the other half of a shared call
            # cannot stand in for this room's own note record.
            note = board.get(rec) or {}
            if str(note.get("date") or "") > e["date"]:
                continue
            if (note.get("found") and note.get("date") == e["date"]
                    and doc_id(note.get("url")) in {doc_id(n["url"]) for n in gem} - {""}):
                continue
            out.append(e)
            continue
        if {n["url"] for n in gem} & urls or {doc_id(n["url"]) for n in gem} & seen:
            continue
        mine = e["title"].strip().lower()
        if any(d == e["date"] and t and (t.startswith(mine) or mine.startswith(t))
               for d, t in named):
            continue
        out.append(e)
    return sorted(out, key=lambda e: _order(e.get("start"), tz), reverse=True)


def standup_notes(board: dict, days: int = 7) -> dict | None:
    """The main standup's latest run, when `meeting_note` has not caught up.

    None when no standup has ended in the last `days`, or `meeting_note` is
    dated that day or later. Otherwise the standup's event with `docs`, the
    Gemini documents that cover it, and `ready`, whether they are written yet.

    Gemini writes one document per Meet call, not per calendar event. A
    standup that shares its Meet link with the programme room after it, so the
    two are one call, gets no Gemini doc of its own: it lands on the later
    event, and only once the whole call has ended.
    Follow the contiguous events on that link. A later meeting reusing the
    same room after a break has its own notes and must never delay this one.
    """
    rx = [r for r, k in records() if k == "meeting_note"]
    if not rx:
        return None
    note = board.get("meeting_note") or {}
    done = str(note.get("date") or "") if note.get("found") else ""
    now = settings.now()
    floor = (now.date() - timedelta(days=days)).isoformat()
    events = [e for e in load_raw().get("events") or [] if e.get("date", "") >= floor]
    tz = settings.tz()
    ended = []
    for e in events:
        if not e.get("work") or not any(r.search(e.get("title", "")) for r in rx):
            continue
        end = io_util.parse_iso(e.get("end"), default_tz=tz)
        if end is not None and end.timestamp() <= now.timestamp():
            ended.append(e)
    if not ended:
        return None
    last = max(ended, key=lambda e: _order(e.get("start"), tz))
    if done > last["date"]:
        return None
    shared = next(group for group in _calls(events) if last in group)
    start = _order(last.get("start"), tz)
    call = [e for e in shared if _order(e.get("start"), tz) >= start]
    docs, seen = [], set()
    for e in call:
        for n in e.get("notes") or []:
            if not GEMINI.search(n.get("title", "")):
                continue
            if n["url"] not in seen:
                seen.add(n["url"])
                docs.append({**n, "on": e["title"], "at": e["at"]})
    until = max((e["end"] for e in call), key=lambda v: _order(v, tz), default=last["end"])
    until_dt = io_util.parse_iso(until, default_tz=tz)
    ready = until_dt is None or until_dt.timestamp() <= now.timestamp()
    # `meeting_note` already dated that day. It still counts as caught up when
    # the call has no Gemini doc (yet), or when the board has read that doc. It
    # does not when the post run took a Notion note while the shared call was
    # still running and Gemini's doc landed after: the Notion note is a
    # fallback, it has missed whole topics before (2 Dec 2026), so the doc is
    # read in full and what the fallback missed is added. `superseded` names
    # what meeting_note was folded from.
    superseded = ""
    if done == last["date"]:
        if not (ready and docs):
            return None
        if doc_id(note.get("url")) in {doc_id(d["url"]) for d in docs} - {""}:
            return None
        superseded = str(note.get("url") or "an earlier source")
    return {**last, "docs": docs, "ready": ready, "superseded": superseded,
            "until": until[11:16], "shared": [e["title"] for e in call[1:]]}


def unfolded_room_notes(board: dict, now: datetime | None = None) -> list[dict]:
    """Scheduled rooms (`meeting` + `meeting.also`) that have ended today without
    their board note record (`meeting_note`, `migration_note`, etc.) updated yet
    and without a Gemini doc already attached on `calendar.json`.

    Covers rooms whose notes land in Notion (`notion-query-meeting-notes`) rather
    than (or before) Google Meet Gemini Docs, so neither Tuesday/Thursday
    programme standups nor Monday/Wednesday standups are missed.
    """
    now = now or settings.now()
    today = now.date().isoformat()
    dow = settings.DAYS[now.weekday()]
    now_mins = now.hour * 60 + now.minute

    skipped_today: set[str] = set()
    for s in board.get("sessions") or []:
        if s.get("skipped") and str(s.get("date") or "") == today:
            skipped_today.add(str(s.get("kind") or "standup").lower())

    m = settings.meeting()
    specs: list[dict] = [{
        "kind": "standup",
        "name": str(m.get("name") or "Standup"),
        "notes_title": settings.notes_title(),
        "record": "meeting_note",
        "days": list(m.get("days") or []),
        "time_local": str(m.get("time_local") or ""),
        "minutes": int(m.get("minutes") or 30),
        "link": str(m.get("link") or ""),
    }]
    for a in m.get("also") or []:
        if not isinstance(a, dict):
            continue
        rec = str(a.get("record", "migration_note") or "").strip()
        nt = str(a.get("notes_title") or a.get("name") or "").strip()
        if not rec or not nt:
            continue
        specs.append({
            "kind": str(a.get("kind") or "other").lower(),
            "name": str(a.get("name") or nt),
            "notes_title": nt,
            "record": rec,
            "days": list(a.get("days") or []),
            "time_local": str(a.get("time_local") or "11:00"),
            "minutes": int(a.get("minutes") or 30),
            "link": str(a.get("link") or ""),
        })

    today_events = events_on(today)
    st_info = standup_notes(board, days=2)
    gem_urls = {
        str(n.get("url") or "")
        for e in today_events
        for n in (e.get("notes") or [])
        if GEMINI.search(str(n.get("title") or ""))
    }
    if st_info and st_info.get("docs"):
        gem_urls |= {str(d.get("url") or "") for d in st_info["docs"]}

    out: list[dict] = []
    seen_rec_title: set[tuple[str, str]] = set()
    for sp in specs:
        if sp["kind"] in skipped_today:
            continue
        rec = sp["record"]
        rec_obj = board.get(rec) if isinstance(board.get(rec), dict) else {}
        if rec_obj.get("found") and str(rec_obj.get("date") or "") >= today:
            continue
        rx = _title_rx(sp["notes_title"]) or _title_rx(sp["name"])
        cal_hit = next(
            (e for e in today_events if e.get("work") and rx and rx.search(str(e.get("title") or ""))),
            None,
        )
        end_mins: int | None = None
        end_hm = ""
        has_gemini = False
        if cal_hit is not None:
            has_gemini = any(
                GEMINI.search(str(n.get("title") or ""))
                for n in (cal_hit.get("notes") or [])
            )
            if sp["record"] == "meeting_note" and st_info and st_info.get("docs"):
                has_gemini = True
            until_str = (
                st_info["until"]
                if (sp["record"] == "meeting_note" and st_info and st_info.get("until"))
                else str(cal_hit.get("until") or "")
            )
            if len(until_str) >= 5 and ":" in until_str:
                try:
                    eh, em = (int(x) for x in until_str[:5].split(":"))
                    end_mins = eh * 60 + em
                    end_hm = until_str[:5]
                except ValueError:
                    pass
        elif dow in sp["days"] and sp["time_local"] and ":" in sp["time_local"]:
            try:
                sh, sm = (int(x) for x in sp["time_local"][:5].split(":"))
                end_mins = sh * 60 + sm + sp["minutes"]
                end_hm = f"{(end_mins // 60) % 24:02d}:{end_mins % 60:02d}"
            except ValueError:
                pass

        if end_mins is None or has_gemini:
            continue
        # Wait 10 minutes after the call ends so Notion AI / transcript has finished writing,
        # and only poll automatically within 6 hours of the meeting ending.
        if not (end_mins + 10 <= now_mins <= end_mins + 360):
            continue
        key = (rec, sp["notes_title"].lower())
        if key in seen_rec_title:
            continue
        seen_rec_title.add(key)
        out.append({
            "kind": sp["kind"],
            "name": sp["name"],
            "notes_title": sp["notes_title"],
            "record": rec,
            "date": today,
            "ended_at": end_hm,
            "link": sp["link"],
        })
    return out


def doc_id(url: str) -> str:
    """The document a Google Docs link opens, whatever tab or query it carries,
    so the calendar's `?usp=meet_tnfm_calendar` and a sweep's `/edit` match."""
    m = re.search(r"/d/([\w-]{20,})", str(url or ""))
    return m.group(1) if m else ""


_MISSING_INSTANT = datetime.min.replace(tzinfo=timezone.utc)


def _order(stamp, tz):
    """An absolute sort key even when the same local hour occurs twice."""
    try:
        moment = io_util.parse_iso(stamp, default_tz=tz)
        return moment.astimezone(timezone.utc) if moment is not None else _MISSING_INSTANT
    except OverflowError:
        return _MISSING_INSTANT


def _calls(events: list[dict]) -> list[list[dict]]:
    """Work meetings grouped into the Meet calls they were held on.

    One call is one Gemini document, put on whichever event was last in it, so
    a standup that runs straight into the programme room on the same link has
    its notes on the other event. Events with no Meet link are a call each.
    """
    calls = []
    active = {}
    tz = settings.tz()
    # ISO strings and same-zone wall-clock comparisons both misorder the
    # repeated hour at the end of daylight saving time.
    schedule = [(_order(e.get("start"), tz), e) for e in events if e.get("work")]
    for start, e in sorted(schedule, key=lambda row: row[0]):
        key = (e.get("date"), e.get("join"))
        end = _order(e.get("end"), tz)
        previous, group = active.get(key, (None, None))
        if not e.get("join") or start == _MISSING_INSTANT or not previous or start > previous:
            group = [e]
            calls.append(group)
        else:
            group.append(e)
            end = max(previous, end)
        active[key] = (end, group)
    return calls


def _squash(text: str) -> str:
    """A meeting name with case, spacing and punctuation gone, for matching."""
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def _named(where: str) -> str:
    """The meeting a timeline event's `where` names, squashed, or "".

    `where` is free text a sweep wrote ("Billing standup (Gemini notes)",
    "Programme Daily Stand Up, 13 Oct"), so what comes before a bracket or
    comma is the room."""
    return _squash(re.split(r"[(,（、]", str(where or ""), maxsplit=1)[0])


def _inside(e: dict, at: str) -> bool:
    return bool(at) and e.get("at", "") <= at < (e.get("until") or "99:99")


def _note_key(value):
    return hashlib.sha256(value.encode()).hexdigest() if value else ""


def _gemini_docs(event):
    return [n for n in event.get("notes") or [] if GEMINI.search(n.get("title", ""))]


def _note_inputs(rooms, requested=None):
    """Week considers visible doc IDs for the past year. The live receipt
    counts distinct documents from two weeks, including non-Docs links."""
    pending = requested is None
    now, zone = settings.now(), settings.tz()
    floor = (now.date() - timedelta(days=14 if pending else 366)).isoformat()

    def identifier(note):
        url = note["url"] if pending else note.get("url")
        return _note_key(doc_id(url) or (url if pending else ""))

    candidates, standup = [], None
    for e in load_raw().get("events") or []:
        if not e.get("work") or e.get("date", "") < floor:
            continue
        docs = _gemini_docs(e)
        if not docs:
            continue
        ids = [identifier(n) for n in docs]
        if not pending and not requested.intersection(ids):
            continue
        end = io_util.parse_iso(e.get("end"), default_tz=zone)
        if end is None or end.timestamp() > now.timestamp():
            continue
        room = next((k for rx, k in rooms if rx.search(e["title"])), "")
        candidates.append(dict(day=e["date"], room=room, docs=ids,
                               title="" if room else e["title"].strip().lower(),
                               links=[] if room else [_note_key(n.get("url")) for n in docs]))
    # Empty board selects the latest relevant standup with no assumption
    # that its notes were read. The verified native board decides that.
    st = standup_notes({}, days=7 if pending else 366)
    if st and (not pending or st["ready"]):
        ids = [identifier(n) for n in st["docs"]]
        if ids and (pending or requested.intersection(ids)):
            standup = dict(day=st["date"], ready=st["ready"], docs=ids)
    return candidates, standup


def pending_native(store):
    """Ask the owner's cached board for a count. No note bodies or URLs cross the pipe."""
    signature = store._board_signature()
    if not signature:
        return None
    candidates, standup = _note_inputs(records())
    if not candidates and not standup:
        return 0
    return store.calendar_minutes(signature, calls=[], candidates=candidates,
                                  standup=standup, pending=True)


def _native_minutes(events, join):
    """Resolve local room rules, contiguous calls and civil times at the host.

    The worker needs normalized meeting names and opaque document comparison
    keys, never event IDs, attendees, credentials, URLs, or note bodies.
    """
    rooms = records()
    main = [rx for rx, field in rooms if field == "meeting_note"]
    calls, originals, requested = [], [], set()
    for group in _calls(events):
        docs = [n for e in group for n in _gemini_docs(e)]
        keys = {_note_key(doc_id(n.get("url"))) for n in docs}
        requested.update(keys)
        slots = {}
        entries = []
        for e in group:
            title = e.get("title", "")
            entries.append(dict(slot=slots.setdefault(e["id"], len(slots)),
                                name=_squash(title), main=any(rx.search(title) for rx in main),
                                at=e.get("at") or "", until=e.get("until") or "99:99"))
        calls.append(dict(day=group[0].get("date", ""), docs=sorted(keys), entries=entries))
        originals.append((slots, docs))
    if not calls:
        return {}

    candidates, standup = _note_inputs(rooms, requested) if requested else ([], None)
    result = join(calls=calls, candidates=candidates, standup=standup)
    out = {}
    if len(originals) != len(result):
        raise ValueError("Incomplete calendar join")
    for (slots, docs), info in zip(originals, result):
        for event_id, slot in slots.items():
            refs = info["refs"][slot]
            if docs or refs:
                out[event_id] = dict(notes=docs[0] if docs else None, refs=refs,
                                     state="unread" if info["unread"] else "read")
    return out


def minutes(board: dict | None, events: list[dict] | None = None, *, native=None) -> dict[str, dict]:
    """What each work meeting did to the board, by calendar event id.

    `refs` is every ticket whose timeline has something from that meeting, in
    board order, and `state` is "unread" while Gemini's notes are in and no
    sweep has folded them, "read" after. `notes` is the Gemini document for the
    meeting's call, when there is one.

    A timeline event belongs to a meeting when it cites the meeting's notes as
    its source, or when it is dated that day and its `where` names the room.
    One Meet call is one document covering every meeting on it, so an event
    citing it goes to the meeting its time falls in, and to all of them when
    its time lands in none. A bare "standup" is the main standup. Meetings with
    neither notes nor anything on the board are left out, so the strip says
    nothing rather than "nothing" about a meeting it knows nothing about.
    This is the line from the calendar to the board: what a meeting moved, and
    which meetings nobody has read yet.
    """
    events = (load_raw().get("events") or []) if events is None else events
    if native is not None:
        return _native_minutes(events, native)
    unread = unread_notes(board, days=366)
    late = {doc_id(n["url"]) for e in unread for n in e.get("notes") or []
            if GEMINI.search(n.get("title", ""))}
    st = standup_notes(board, days=366)
    if st:
        late |= {doc_id(n["url"]) for n in st.get("docs") or []}
    main = [rx for rx, k in records() if k == "meeting_note"]
    # Index once. An undated timeline entry can cite a document for any
    # meeting. Merge those entries back in original ticket order.
    by_day: dict[str, list] = {}
    index = 0
    for ticket in board.get("tickets") or []:
        for event in ticket.get("events") or []:
            by_day.setdefault(event.get("on") or "", []).append((index, ticket.get("ref", ""), event))
            index += 1
    undated = by_day.get("", [])
    out: dict[str, dict] = {}
    for call in _calls(events):
        day = call[0].get("date", "")
        docs = [n for e in call for n in e.get("notes") or [] if GEMINI.search(n.get("title", ""))]
        ids = {doc_id(n["url"]) for n in docs}
        refs: dict[str, list[str]] = {e["id"]: [] for e in call}
        dated = by_day.get(day, [])
        candidates = heapq.merge(dated, undated) if day and undated else dated
        valid_ids = ids - {""}
        for _, ref, ev in candidates:
            on, at = ev.get("on", ""), ev.get("at", "")
            if valid_ids and doc_id(ev.get("source_url", "")) in valid_ids:
                hit = [e for e in call if _inside(e, at)] or call
            elif on == day and (name := _named(ev.get("where", ""))):
                if name in {"standup", "thestandup"}:
                    hit = [e for e in call if any(rx.search(e.get("title", "")) for rx in main)]
                elif len(name) >= 6:
                    hit = [e for e in call if name in _squash(e.get("title", ""))]
                else:
                    hit = []
                if len(hit) > 1:
                    hit = [e for e in hit if _inside(e, at)] or hit
            else:
                continue
            for e in hit:
                if ref not in refs[e["id"]]:
                    refs[e["id"]].append(ref)
        for e in call:
            if not docs and not refs[e["id"]]:
                continue
            out[e["id"]] = {"notes": docs[0] if docs else None,
                            "state": "unread" if ids & late else "read",
                            "refs": refs[e["id"]]}
    return out


def ago(stamp: str) -> str:
    """"just now", "12m ago", "3h ago", or the day."""
    then = io_util.parse_iso(stamp, default_tz=settings.tz())
    if then is None:
        return stamp
    mins = int((settings.now() - then).total_seconds() // 60)
    if mins < 2:
        return "just now"
    if mins < 60:
        return f"{mins}m ago"
    if mins < 24 * 60:
        return f"{mins // 60}h ago"
    return settings.format_day(then, "%-d %b")


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--hook":
        return _calendar_hook(Path(sys.argv[2]))
    if "--standup" in sys.argv:
        import board as B
        st = standup_notes(B.load())
        if not st:
            print("no standup waiting: none has ended this week, or meeting_note already covers it")
            return 0
        print(f"{st['date']} {st['at']} {st['title']}: call ends {st['until']}, "
              f"{'notes written' if st['ready'] else 'notes not written yet'}")
        for d in st["docs"]:
            print(f"  {d['at']} {d['on']}  {d['url']}")
        if not st["docs"]:
            print("  no Gemini doc on the calendar")
        return 0
    if "--show" in sys.argv:
        data = load_raw()
        print(f"stored {data.get('fetched_at', 'never')}, looked {seen_at() or 'never'}, "
              f"{data.get('from', '?')} to {data.get('to', '?')}")
        for e in data.get("events") or []:
            mark = "*" if e.get("work") else " "
            extra = (" join" if e.get("join") else "") + (" notes" if e.get("notes") else "")
            print(f" {mark} {e['date']} {e['at']} {e['answer'][:4]:<4} {e['title'][:60]}{extra}")
        return 0
    got = fetch()
    if got.get("error"):
        print(got["error"], file=sys.stderr)
        return 1
    print(f"{got['events']} meetings, {got['from']} to {got['to']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
