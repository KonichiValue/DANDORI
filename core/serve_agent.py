#!/usr/bin/env python3
"""Sweep/prep agent runner, stream parser, OAuth PTY login, and flock sweep lock.

Extracted from `core/serve.py` so the HTTP server and the background agent
execution machinery evolve independently. `core/serve.py` re-exports all public
symbols from this module for backwards compatibility.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import agent
import asana_status
import board
import calendar_sync
import doctor
import io_util
import keep
import notify
import scout
import settings

ROOT = settings.REPO
BOARD = settings.STATE_DIR / "board.json"
LOCK = settings.STATE_DIR / "refresh.lock"

# A refresh is a sweep. A prep is that same sweep and then the script written on
# top of it, so it needs longer before the timeout counts it dead: a lean sweep
# that finishes in time only to have the script it set up killed is the worst
# outcome, because the page then shows yesterday's words on a board swept today.
TIMEOUT_SECS = 1800
PREP_TIMEOUT_SECS = 2700

# Liveness / stall watchdog thresholds.
STALL_SECS = 150
STARTUP_GRACE_SECS = 300
MODEL_STALL_SECS = 480

# A lock older than the longest job could ever run is stale by definition.
MAX_LOCK_AGE_SECS = PREP_TIMEOUT_SECS + 120

job: dict = {"state": "idle", "message": "", "url": "", "at": ""}
job_lock = threading.Lock()

# Per-run live progress, keyed like `procs`: "sweep" or ask_id.
live: dict[str, dict] = {}
live_lock = threading.Lock()

procs: dict[str, "subprocess.Popen[str]"] = {}  # ask_id (or "sweep") -> live process
asks_running = 0
cancelled: set[str] = set()
cancel_lock = threading.Lock()

# The last diagnostics run, for the Settings panel.
health: dict = {"state": "cold", "at": "", "rows": [], "note": ""}
health_lock = threading.Lock()

# The calendar read, for the week strip.
cal: dict = {"state": "idle", "said": ""}
cal_lock = threading.Lock()

scout_state: dict = {"state": "idle", "said": "", "at": "", "finished_ts": 0.0}
scout_lock = threading.Lock()
_queued_sweep: list[str] = [""]
SCOUT_MIN_GAP_SECS = 75

_cred_fetch_lock = threading.Lock()
_last_cred_fetch_ts = 0.0
CRED_INTERACTIVE_BACKOFF_SECS = 300
CRED_TIMER_BACKOFF_SECS = 1800

GRANTS_EVERY_SECS = 600
HUB_MCP_BASE = "https://hub.ai.ktl.net/mcp"
db_state: dict = {"configured": False, "state": "idle", "said": "", "at": ""}
db_lock = threading.Lock()

# Held for the whole of a sign-in walk.
login_lock = threading.Lock()

# Registered by `core/serve.py` so sweeps rebuild outputs in-process instead of
# spawning `python3 core/tick.py --rebuild`.
_rebuild_hook: Callable[[bool], object] | None = None

# Cached 4KB header sniff for `checked_at` in `board.json`, keyed by
# `(str(path), mtime_ns, size)` so 2-second `/api/status` polls do zero disk reads
# when the board has not moved.
_checked_at_lock = threading.Lock()
_checked_at_cache: dict = {"sig": None, "raw": ""}


def register_rebuild(fn: Callable[[bool], object]) -> None:
    """Register the in-process HTML/MD rebuild callback from `serve.py`."""
    global _rebuild_hook
    _rebuild_hook = fn


def _board_path() -> Path:
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "BOARD"):
        return serve_mod.BOARD
    return BOARD


def _lock_path() -> Path:
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "LOCK"):
        return serve_mod.LOCK
    return LOCK


def _get_last_cred_fetch_ts() -> float:
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "_last_cred_fetch_ts"):
        return float(serve_mod._last_cred_fetch_ts)
    return _last_cred_fetch_ts


def _set_last_cred_fetch_ts(val: float) -> None:
    global _last_cred_fetch_ts
    _last_cred_fetch_ts = val
    serve_mod = sys.modules.get("serve")
    if serve_mod is not None and hasattr(serve_mod, "_last_cred_fetch_ts"):
        serve_mod._last_cred_fetch_ts = val


def set_live(
    key: str,
    last: str = "",
    add: int = 0,
    start: bool = False,
    step: bool = False,
) -> None:
    with live_lock:
        if start or key not in live:
            live[key] = {"since": time.time(), "last": "", "chars": 0, "steps": 0}
            if start:
                return
        if last:
            live[key]["last"] = last
        if step:
            live[key]["steps"] = live[key].get("steps", 0) + 1
        live[key]["chars"] += add


def clear_live(key: str) -> None:
    with live_lock:
        live.pop(key, None)


def live_view() -> dict[str, dict]:
    """Each run's progress as the page reads it: seconds, last words, size."""
    with live_lock:
        return {
            k: {
                "seconds": int(time.time() - v["since"]),
                "last": v["last"],
                "written": v["chars"],
                "steps": v.get("steps", 0),
            }
            for k, v in live.items()
        }


def board_checked_at() -> str:
    """Return `board.json`'s `checked_at` string, cached by file identity, timestamp and size."""
    path = _board_path()
    try:
        st = path.stat()
        sig = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        with _checked_at_lock:
            _checked_at_cache["sig"] = None
            _checked_at_cache["raw"] = ""
        return ""
    with _checked_at_lock:
        if _checked_at_cache["sig"] == sig:
            return str(_checked_at_cache["raw"])
    raw = ""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096).decode("utf-8", "ignore")
        m = re.search(r'"checked_at"\s*:\s*"([^"]+)"', head)
        if m:
            raw = m.group(1)
    except OSError:
        raw = ""
    with _checked_at_lock:
        _checked_at_cache["sig"] = sig
        _checked_at_cache["raw"] = raw
    return raw


_notes_lock = threading.Lock()
_notes_cache: tuple = (None, None)


def pending_documents(path: Path, now: datetime) -> int | None:
    """Count distinct notes already found but not yet incorporated.

    The calendar and the delivery board have independent revisions. Cache
    only the count and invalidate it after a minute for calls that just ended.
    """
    global _notes_cache

    def version(file):
        info = file.stat()
        return file, info.st_ino, info.st_mtime_ns, info.st_size

    def signature():
        return (version(path), version(calendar_sync.STORE),
                version(settings.CONFIG) if settings.CONFIG.is_file() else None,
                int(now.timestamp()) // 60)

    if not calendar_sync.STORE.is_file() or not path.is_file():
        return 0
    native = None
    if getattr(sys, "_dandori_store", None):
        import workspace_app
        owner = workspace_app.current_native_store()
        if owner is not None and owner.path.with_name("board.json") == path:
            native = owner
    with _notes_lock:
        try:
            key = (signature(), native.identity if native else None)
            if key == _notes_cache[0]:
                return _notes_cache[1]
            if native:
                count = calendar_sync.pending_native(native)
            else:
                snapshot = board.load(path, track_base=False)
                docs = {calendar_sync.doc_id(n["url"]) or n["url"]
                        for e in calendar_sync.unread_notes(snapshot)
                        for n in e.get("notes") or [] if n.get("url") and calendar_sync.GEMINI.search(n.get("title",""))}
                standup = calendar_sync.standup_notes(snapshot)
                if standup and standup.get("ready"):
                    docs.update(calendar_sync.doc_id(n["url"]) or n["url"] for n in standup.get("docs") or [] if n.get("url"))
                count = len(docs)
            if count is None or signature() != key[0]:
                return None
            _notes_cache = key, count
            return count
        except (OSError, KeyError, TypeError, AttributeError, ValueError):
            return None


def note_status(count: int | None) -> str:
    if count is None:
        return "Meeting notes could not be verified"
    if count:
        label = "note" if count == 1 else "notes"
        return f"{count} new meeting {label} · board update pending"
    return ""


def sync_interruption(current: dict, probe: dict) -> str:
    """The same warning must reach the desk and Today, even on unchanged data."""
    if current.get("kind") == "sweep":
        if current.get("state") == "needs_login":
            return "Sign in to resume updates"
        if current.get("state") == "failed":
            return "Last update failed · review activity"
    if probe.get("state") in ("failed", "waiting"):
        return "Checks interrupted · review connections"
    return ""


def sync_status_info(seen: dict | None = None) -> tuple[str, str]:
    """Warn after one missed interval plus a short grace period for a running read."""
    b_raw = board_checked_at()
    seen_data = seen if seen is not None else scout.load_seen()
    s_raw = str(seen_data.get("verified_clean_at") or "")
    tz = settings.tz()
    b_at = io_util.parse_iso(b_raw, default_tz=tz) if b_raw else None
    s_at = io_util.parse_iso(s_raw, default_tz=tz) if s_raw else None

    if scout.pending_sync(b_raw, seen_data):
        return "Changes pending", "warn"
    if seen_data.get("link_gaps"):
        return "Incomplete dependency checks", "warn"
    candidates = [dt for dt in (b_at, s_at) if dt is not None]
    if not candidates:
        return "Never checked", "warn"
    latest = max(candidates)
    now = settings.now()
    age_mins = max(0.0, (now - latest).total_seconds() / 60.0)
    same_day = latest.date() == now.date()
    when = latest.strftime("%H:%M") if same_day else settings.format_day(latest, "%-d %b %H:%M")

    if age_mins >= 240 or (not same_day and age_mins >= 60):
        return f"Stale · checked {when}", "warn"
    if age_mins >= (settings.auto_sweep_mins() or 40) + 5:
        if same_day and age_mins < 90:
            return f"Checked {int(age_mins)}m ago · {when}", "warn"
        return f"Checked {when}", "warn"
    # A possible DM match is a review task, independent of sync health.
    # Keep it visible without masking stale data or blocking a safe restart.
    if seen_data.get("unlinked_dm"):
        return f"Checked {when} · Review unlinked Slack messages", "ok"
    if s_at and (b_at is None or s_at > b_at):
        return f"Up to date · checked {when}", "ok"
    return f"Up to date · refreshed {when}", "ok"


def last_refreshed() -> str:
    """Header sync pill text, reflecting true freshness."""
    return sync_status_info()[0]


def set_job(
    state: str,
    message: str = "",
    url: str = "",
    kind: str = "sweep",
    background: bool | None = None,
) -> None:
    with job_lock:
        job.update(
            state=state,
            message=message,
            url=url,
            kind=kind,
            at=datetime.now().strftime("%H:%M"),
        )
        if background is not None:
            job["background"] = background
        elif state in ("idle", "done", "failed", "needs_login"):
            job["background"] = False
            job.pop("queued", None)


def ask_job(state: str, message: str = "", url: str = "") -> None:
    """The header line, from a question, unless a sweep is using it."""
    with job_lock:
        if job.get("kind") == "sweep" and job["state"] == "running":
            return
    set_job(state, message, url, kind="ask")


def guarded(work: Callable[[], None], what: str) -> Callable[[], None]:
    """Run a worker so that a crash in it reaches the page."""

    def run() -> None:
        try:
            work()
        except Exception:
            detail = traceback.format_exc()
            try:
                settings.LOGS_DIR.mkdir(parents=True, exist_ok=True)
                with (settings.LOGS_DIR / "serve.log").open("a", encoding="utf-8") as fh:
                    fh.write(f"\n=== {datetime.now():%H:%M:%S} {what} crashed ===\n{detail}\n")
            except OSError:
                pass
            set_job(
                "failed",
                f"the {what} could not start, which is a fault in the desk rather "
                f"than in your work. Nothing was changed. See {settings.client_rel(settings.LOGS_DIR / 'serve.log')}",
            )

    return run


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
URL_IN = re.compile(r"https://[^\s\x07\x1b]+")

PLAIN = (
    ("apply.py", "Writing what it found"),
    ("note.py", "Writing what it found"),
    ("tick.py", "Moving the job"),
    ("audit.py", "Checking what is out of date"),
    ("board.save", "Writing the change"),
    ("digest.py", "Reading the board"),
    ("import board", "Reading the board"),
    ("board.json", "Reading the board"),
    ("asana", "Reading the Asana ticket"),
    ("slack", "Reading the Slack thread"),
    ("gmail", "Checking client email"),
    ("notion", "Reading the Notion notes"),
    ("miro", "Reading the Miro board"),
    ("glean", "Searching Glean"),
    ("database", "Looking at the data"),
    ("kraken-core", "Reading the Kraken code"),
    ("prompts/", "Reading its own instructions"),
    ("docs/", "Reading the working files"),
)


def plain_phrase(phrase: str) -> str:
    """What that step means, for the person watching rather than the log."""
    low = phrase.lower()
    verb = phrase.split(" ", 1)[0].lower()
    if verb in ("editing", "writing", "deleting"):
        return "Writing the change"
    db = agent.DB.lower()
    for probe, words in ((db, "Looking at the data"),) * bool(db) + PLAIN:
        if probe in low:
            return words
    if verb in ("reading", "searching", "looking", "listing"):
        return "Reading around the ticket"
    if verb == "running":
        return "Working through it"
    return phrase[:70]


def mmss(secs: float) -> str:
    return f"{int(secs) // 60:d}:{int(secs) % 60:02d}"


def read_events(
    stream,
    said: list[str],
    noise: list[str],
    calls: list[str],
    began: float,
    beat: list[float],
    fh=None,
    kind: agent.Kind | None = None,
    thinking: list[bool] | None = None,
    key: str = "sweep",
    session: list[str] | None = None,
) -> None:
    """Turn the agent's event stream into progress, and into a readable log."""
    reader = kind or agent.KINDS[0]
    thinking = thinking if thinking is not None else [False]
    try:
        for raw in stream:
            clean = ANSI.sub("", raw).strip()
            if not clean:
                continue
            beat[0] = time.monotonic()
            if not clean.startswith("{"):
                noise.append(clean)
                if not clean.startswith("[claude-code:"):
                    set_live(key, last=clean[-200:])
                if fh is not None:
                    fh.write(clean + "\n")
                    fh.flush()
                continue
            try:
                event = json.loads(clean)
            except ValueError:
                noise.append(clean)
                continue
            if fh is not None and event.get("type") == "result" and event.get("usage"):
                usage = event["usage"]
                if isinstance(usage, dict):
                    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
                    fh.write("[usage] " + " ".join(f"{k}={usage.get(k, 0)}" for k in keys
                                                   if isinstance(usage.get(k, 0), int)) + "\n")
            what, text = reader.event(event)
            if what == "session":
                if session is not None and text:
                    session[:] = [text]
            elif what in ("model", "idle"):
                thinking[0] = what == "model"
            elif what == "said":
                said.append(text)
                set_live(key, add=len(text))
                tail = "".join(said)[-200:].replace("\n", " ").strip()
                if tail and key != "sweep":
                    set_live(key, last=tail)
            elif what == "call":
                thinking[0] = False
                calls.append(text)
                set_live(key, last=plain_phrase(text), step=True)
                if fh is not None:
                    fh.write(f"  [{mmss(time.monotonic() - began)}] {text}\n")
                    fh.flush()
            elif what == "result":
                said[:] = [text]
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


class Ran(NamedTuple):
    text: str          # the agent's final message
    noise: str         # what the CLI said that was not an event
    code: int | None   # None means it was still going at the timeout
    took: int
    calls: int
    stalled: bool = False  # killed for producing nothing, not for running long
    session: str = ""      # the CLI's session id, which is what a resume needs


CONNECTION_LOST = re.compile(
    r"Unable to connect to API|CERTIFICATE|Connection dropped|Can't reach the API"
    r"|ECONNRESET|ECONNREFUSED|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|socket hang up",
    re.I,
)

RECONNECT_WAITS = (30, 90)


def connection_lost(ran: Ran) -> bool:
    """Whether a run failed only because it never reached the model."""
    if ran.calls or (ran.text and not ran.text.startswith("API Error")):
        return False
    return bool(CONNECTION_LOST.search(f"{ran.text}\n{ran.noise}"))


MID_STREAM = re.compile(
    r"API Error: (Response stalled|Server error|Connection closed) mid-(stream|response)",
    re.I,
)
MID_STREAM_RESUMES = 3
RESUME_NOTE = (
    "Your run was interrupted: the connection to the model dropped, or a step hung "
    "and was stopped. Every tool call whose result is above did run; one with no "
    "result did not, so make it again if you still need it. Carry on from exactly "
    "where you stopped and finish the job as your instructions say. "
    "Do not start the sweep again. If you had already applied a patch with "
    "./core/apply.py, read the board with ./core/digest.py before writing anything, "
    "so nothing is applied twice.\n"
)


def resumable(ran: Ran, resumed: bool = False) -> bool:
    """Whether a run that started work and then died can be picked back up."""
    if not ran.session or not (ran.calls or resumed):
        return False
    if ran.code is None:
        return ran.stalled
    if ran.code == 0:
        return False
    lines = [ln for ln in f"{ran.text}\n{ran.noise}".splitlines() if ln.strip()]
    tail = "\n".join(lines[-3:])
    return bool(MID_STREAM.search(tail) or CONNECTION_LOST.search(tail))


KEY_REFUSED = agent.KEY_REFUSED_RE
KEY_REFETCHES = 1


def key_refused(ran: Ran) -> bool:
    """Whether a run died because the gateway would not take its key."""
    if ran.code in (0, None):
        return False
    lines = [ln for ln in f"{ran.text}\n{ran.noise}".splitlines() if ln.strip()]
    return bool(KEY_REFUSED.search("\n".join(lines[-3:])))


KEY_NOTE = (
    "The model gateway turned the key down ({why}) even after it was fetched "
    "again from 1Password. If Zscaler is asking you to sign in, do that first. "
    "Otherwise the key 1Password holds for apiKeyHelper has been rotated or "
    "revoked: put the current one there, then press Log in."
)


def refused_why(ran: Ran) -> str:
    """The CLI's own words for the refusal, for the message on the page."""
    for ln in reversed(f"{ran.text}\n{ran.noise}".splitlines()):
        if KEY_REFUSED.search(ln):
            return ln.strip()[:160]
    return "refused"


CONNECTION_NOTE = (
    "Could not reach the model: the connection kept failing, which on this Mac is "
    "almost always Zscaler reconnecting or asking you to sign in again. Nothing was "
    "read or changed. Check Zscaler shows connected, then press Send."
)


def run_stream(
    cmd: list[str],
    payload: str,
    timeout: int,
    fh=None,
    key: str = "sweep",
    kind: agent.Kind | None = None,
) -> Ran:
    """One agent run, reported as it goes."""
    runner = kind or agent.KINDS[0]
    began = time.monotonic()
    set_live(key, start=True)
    set_live(key, last="Starting the agent")
    payload = settings.worker_prompt(payload)
    proc = subprocess.Popen(
        cmd + runner.stream,
        cwd=settings.agent_directory(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=runner.env(),
    )
    with cancel_lock:
        procs[key] = proc
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        pass
    said: list[str] = []
    noise: list[str] = []
    calls: list[str] = []
    beat = [began]
    thinking = [False]
    session: list[str] = []
    reader = threading.Thread(
        target=read_events,
        args=(
            proc.stdout,
            said,
            noise,
            calls,
            began,
            beat,
            fh,
            runner,
            thinking,
            key,
            session,
        ),
        daemon=True,
    )
    reader.start()
    code: int | None = None
    stalled = False
    while True:
        try:
            code = proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            quiet = now - beat[0]
            silent_start = not said and not calls
            if silent_start:
                allowed = STARTUP_GRACE_SECS
            elif thinking[0]:
                allowed = MODEL_STALL_SECS
            else:
                allowed = STALL_SECS
            stalled = quiet >= allowed
            if stalled or now - began >= timeout:
                proc.kill()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
                break
    reader.join(timeout=10)
    with cancel_lock:
        procs.pop(key, None)
    return Ran(
        "".join(said).strip(),
        "\n".join(noise),
        code,
        round(time.monotonic() - began),
        len(calls),
        stalled,
        session[0] if session else "",
    )


def blockers() -> tuple[list[str], str]:
    """Everything standing between the button and a real run, in one look."""
    return agent.blockers(agent.pick())


# One cached snapshot for the header, Settings and automatic recovery. A passive
# check must never start an approval flow or a model session.
check_lock = threading.Lock()
repair: dict = {"state": "idle", "target": "", "message": "", "url": ""}
sync_wake = threading.Event()
# Remember only a fingerprint of the last incomplete run. A changed finding,
# a board edit, a restored grant or a manual check always gets another pass.
blocked_delta = ""


def blocked_fingerprint() -> str:
    try:
        data = json.loads(scout.DELTA.read_text(encoding="utf-8"))
        board_stat = _board_path().stat()
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    retries = data.get("retry_reads") or []
    if not retries or not all(r.get("tag") == "gmail_client" for r in retries):
        return ""
    for k in ("checked_at", "started_at"):
        data.pop(k, None)
    signature = (settings.now().date().isoformat(), board_stat.st_mtime_ns, data)
    return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()



def connection_targets() -> tuple[str, ...]:
    return ("asana", "slack", "google", "notion")


def unavailable() -> set[str]:
    with health_lock:
        return {r["target"] for r in health["rows"] if r.get("target") and r["ok"] is not True}


def request_check(deep: bool = False) -> None:
    """Coalesce clicks from multiple tabs. Keep the previous results visible."""
    with health_lock:
        if health["state"] == "running" or login_lock.locked():
            return
        if not deep and time.monotonic() - health.get("finished", -120) < 60:
            return
        health["state"] = "running"
    threading.Thread(target=lambda: run_check(deep), daemon=True).start()


def run_check(deep: bool = True) -> None:
    with check_lock:
        before = unavailable()
        with health_lock:
            health["state"] = "running"
        try:
            rows = connection_rows(deep)
        except Exception:  # A diagnostic failure must not overwrite a sweep's state.
            with health_lock:
                health.update(state="failed", note="Could not check connections. Try again.")
            return
        failed = [r for r in rows if r["ok"] is not True]
        note = "All checks passed."
        if failed:
            note = "Check " + ", ".join(r["name"] for r in failed) + "."
        with health_lock:
            health.update(state="done", at=settings.now().strftime("%H:%M"), rows=rows,
                          note=note, finished=time.monotonic())
        down = unavailable()
        if down.intersection(agent.NEEDED_MCPS) or "account" in down:
            agent.forget_readiness()
        recovered = before.intersection(r["target"] for r in rows if r["ok"] is True)
        if recovered.intersection({"account", *connection_targets()}):
            sync_wake.set()
        with health_lock:
            if repair["state"] == "failed" and repair["target"] in recovered:
                repair.update(state="idle", target="", message="", url="")
        if recovered.intersection({"account", *agent.NEEDED_MCPS}) and not down.intersection(
                {"account", *agent.NEEDED_MCPS}):
            with job_lock:
                if job["state"] == "needs_login":
                    job.update(state="idle", message="", url="")


def connection_rows(deep: bool) -> list[dict]:
    rows: list[dict] = []

    def add(name, ok, said, target="", action=""):
        rows.append(dict(name=name, ok=ok, said=said, target=target, action=action))

    kind = agent.pick()
    if kind is None:
        add("Agent", False, agent.blockers(None)[1])
        return rows
    add("Agent", True, f"{kind.name} is installed.")
    cred = bool(kind.signed_in() if deep else kind.credential_quiet())
    add("Model credential", cred, "Available." if cred else "Unlock 1Password to continue.",
        "account", "" if cred else "Sign in")
    states = None
    if cred:
        try:
            states = kind.mcp_states()
        except (OSError, subprocess.SubprocessError):
            pass
    for name in connection_targets() + ((agent.DB,) if agent.DB else ()):
        state = states.get(name, "missing") if states is not None else "unknown"
        ok = state == "connected"
        action = ""
        is_db = name == agent.DB and name not in connection_targets()
        if is_db and not ok and cred and kind.database_connected():
            ok, state = True, "connected"
        if not ok and cred and (is_db or state != "unknown"):
            action = "Connect" if state == "missing" else "Reconnect"
        said = {"connected": "Connected.", "needs-auth": "Approval required.",
                "missing": "Not configured.", "unknown": "Could not verify.",
                "failed": "Connection failed."}.get(state, "Unavailable.")
        if is_db and not ok and cred:
            said = "Database bridge unavailable. Reconnect to check the session and retry the bridge."
        add(name.title() if name in connection_targets() else name,
            None if state == "unknown" else ok, said, name, action)

    if settings.database_mcp():
        dbc = refresh_db_state()
        add("Database session", dbc["state"] == "ok", dbc["said"], "database",
            "" if dbc["state"] == "ok" else "Log in")
    if deep and cred:
        agent.forget_readiness()
        ready, why = agent.tools_ready(kind)
        add("Tools in a real run", ready, "Asana and Slack are available." if ready else why)
    return rows


def connect_target(target: str) -> None:
    """Repair just the selected connection, independently of board progress."""
    def report(state: str, message: str, url: str = "") -> None:
        with health_lock:
            repair.update(state=state, target=target, message=message, url=url)

    with login_lock:
        try:
            kind = agent.pick()
            if kind is None:
                report("failed", "Claude Code is unavailable.")
                return
            if target == "account":
                report("signing_in", "Unlock 1Password and approve access.")
                if not kind.wait_for_credential(fresh=True, say=lambda m: report("signing_in", m)):
                    report("failed", "Unlock 1Password and try again.")
                    return
            else:
                if not kind.credential_quiet():
                    report("failed", "Sign in to the model first.")
                    return
                if target == agent.DB and target not in connection_targets():
                    report("signing_in", "Checking the database session…")
                    if refresh_db_state()["state"] != "ok":
                        report("signing_in", "Approve database access in your browser…")
                        start_db_login()
                        if refresh_db_state()["state"] != "ok":
                            report("failed", "Database sign-in is incomplete. Log in under Database session and retry.")
                            return
                    report("signing_in", "Reconnecting the read-only database bridge…")
                state = kind.mcp_states().get(target)
                if state is None:
                    _ensure_mcp_servers_added(kind, [target])
                    state = kind.mcp_states().get(target)
                if target == agent.DB and target not in connection_targets() and state != "connected":
                    if not kind.database_connected():
                        report("failed", "Session valid, but the database bridge is unavailable. Check the VPN and the database command in delivery setup, then retry.")
                        return
                    state = "connected"
                if state != "connected":
                    if state is None or target not in connection_targets():
                        report("failed", "Could not connect. Check the setup for this service.")
                        return
                    if not connect_one(kind, kind.login_args(target), target.title(),
                                       lambda: kind.mcp_states().get(target) == "connected",
                                       report=report):
                        report("failed", f"{target.title()} was not connected. Try again.")
                        return
            agent.forget_readiness()
            report("signing_in", "Verifying the connection…")
            run_check(deep=False)
            with health_lock:
                verified = health["state"] == "done" and any(
                    r.get("target") == target and r["ok"] is True for r in health["rows"])
            if verified:
                report("done", "Connected.")
                sync_wake.set()
            else:
                report("failed", "Could not verify the connection. Try again.")
        except Exception:
            report("failed", "Connection interrupted. Check your network and try again.")
        finally:
            if repair["state"] == "failed":
                run_check(deep=False)


def calendar_available() -> bool:
    """A separately approved calendar connection is independent of CLI grants."""
    try:
        return scout.direct_calendar() or "google" not in unavailable()
    except scout.direct.ConnectorError:
        return False


def read_calendar(force: bool = False) -> None:
    """One calendar read, its outcome kept where /api/status can report it."""
    with cal_lock:
        if cal["state"] == "running":
            return
        if time.time() < cal.get("limited_until", 0):
            return
        if not force and time.time() < cal.get("retry_after", 0):
            return
        cal.update(state="running", said="Reading the calendar")
    try:
        got = calendar_sync.fetch()
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}
    with cal_lock:
        if got.get("error"):
            failures = min(5, cal.get("failures", 0) + 1)
            cal.update(state="failed", said=str(got["error"])[:200], failures=failures,
                       retry_after=time.time() + min(900, 60 * 2**failures),
                       limited_until=time.time() + got.get("retry_after", 0))
            request_check()
        else:
            cal.update(state="done", said=f"{got['events']} meetings", failures=0, retry_after=0)


def request_sweep(kind: str) -> tuple[int, dict]:
    """Reserve one writer, or let a running read finish and hand it the result.

    Always take scout_lock before job_lock. A simultaneous button press and
    scheduled check must agree which owns the handoff before either starts.
    """
    with scout_lock, job_lock:
        if scout_state["state"] == "running":
            if scout_state.get("queued", kind) != kind:
                return 409, dict(job)
            scout_state["queued"] = kind
            job.update(state="running", kind="sweep", job=kind, queued=kind, background=False,
                       message="Finishing the current source check", url="")
            return 202, {"state": "running", "queued": kind}
        if job["state"] == "running" and job.get("kind") == "sweep":
            can_queue = job.get("background") or (kind == "prep" and job.get("job") == "refresh")
            if can_queue and _queued_sweep[0] in ("", kind):
                _queued_sweep[0] = kind
                job["queued"] = kind
                return 202, {"state": "running", "queued": kind}
            return 409, dict(job)
        if job["state"] == "signing_in" or login_lock.locked():
            return 409, {"state": "signing_in", "message": "Finish signing in first."}
        if lock_held():
            return 409, {"state": "running", "message": "a refresh or prep is already running"}
        job.update(state="running", kind="sweep", job=kind, message="Starting",
                   background=False, url="")
    threading.Thread(target=guarded(lambda: run_agent(kind), kind), daemon=True).start()
    return 202, {"state": "running"}


def _credential_ready_quiet(
    kind: agent.Kind | None,
    allow_fetch: bool = False,
    force: bool = False,
) -> bool:
    """Check whether a model credential is available without nagging 1Password
    on a background timer."""
    if kind is None:
        return False
    if kind.credential_quiet():
        return True
    now_mono = time.monotonic()
    backoff = (
        0
        if force
        else (CRED_INTERACTIVE_BACKOFF_SECS if allow_fetch else CRED_TIMER_BACKOFF_SECS)
    )
    with _cred_fetch_lock:
        if kind.credential_quiet():
            return True
        last_ts = _get_last_cred_fetch_ts()
        if last_ts and (now_mono - last_ts) < backoff:
            return False
        _set_last_cred_fetch_ts(now_mono)
    return bool(kind.credential())


def run_scout(force: bool = False, interactive: bool = False) -> None:
    """Keep the reservation until the probe has fully exited and its writer is chosen."""
    if not _board_path().exists() or login_lock.locked() or lock_held():
        return
    with scout_lock, job_lock:
        if job["state"] in ("running", "signing_in") or scout_state["state"] == "running":
            return
        if time.time() < scout_state.get("limited_until", 0):
            return
        if not force and time.time() < float(scout_state.get("retry_after") or 0):
            return
        if not force and time.time() - float(scout_state.get("finished_ts") or 0) < SCOUT_MIN_GAP_SECS:
            return
        scout_state.update(state="running", said="Checking for changes", at=settings.now().strftime("%H:%M"))
    started = time.monotonic()
    try:
        got = _check_for_changes(force, interactive)
    except Exception as exc:
        got = {"error": str(exc)}

    with scout_lock:
        queued = scout_state.pop("queued", "")
        next_job = _finish_scout(got, force, started, queued)
        if not next_job:
            return
        with job_lock:
            job.pop("queued", None)
            job.update(state="running", kind="sweep", job=next_job, background=not queued, url="",
                       message="Starting" if queued else scout_state["said"])
    # Launch outside the locks. Only an explicit request can take over Stage 2.
    def start() -> None:
        if queued:
            run_agent(queued, handoff=got.get("handoff"))
        else:
            run_agent(next_job, background=True)
    threading.Thread(target=guarded(start, next_job), daemon=True).start()


def can_reconcile() -> bool:
    down = unavailable()
    return not down.intersection(agent.NEEDED_MCPS) and not (
        "google" in down and "google" in scout.targets.configured_mcps())


def _check_for_changes(force: bool, interactive: bool) -> dict:
    direct_reads = scout.direct_enabled()
    if not direct_reads:
        kind = agent.pick()
        if not _credential_ready_quiet(kind, allow_fetch=interactive, force=force and interactive):
            set_job("needs_login", "Sign in to resume automatic updates.")
            request_check()
            return {}
        if not interactive and unavailable().intersection(agent.NEEDED_MCPS):
            request_check()
            return {}
    if scout.daily_full_refresh_due() and can_reconcile():
        # A daily deep review still requires the usual model and grants.
        # Keep checking direct sources when the model is signed out.
        runner = agent.pick() if direct_reads else None
        if not direct_reads or (runner and runner.credential_quiet()):
            return {"full": True}
    if calendar_available() and (calendar_sync.due() or calendar_sync.stale_for_sweep()):
        read_calendar(force=interactive)
    inputs = scout._inputs()
    got = scout.check(check_calendar=False)
    if got.get("changed") and scout.DELTA.exists():
        got["handoff"] = (inputs, scout.DELTA.stat().st_mtime_ns, got.get("summary") or "changes")
    return got


def _finish_scout(got: dict, force: bool, started: float, queued: str) -> str:
    """Complete the transition under scout_lock, including any queued foreground run."""
    now = time.time()
    scout_state.update(at=settings.now().strftime("%H:%M"), finished_ts=now)
    if got.get("error"):
        request_check()
        scout._log_run("failed: " + str(got["error"]).partition("\n")[0][:160],
                       time.monotonic() - started, {})
        failures = min(5, scout_state.get("failures", 0) + 1)
        scout_state.update(state="failed", said=str(got["error"])[:160], failures=failures,
                           retry_after=now + min(900, 60 * 2**failures),
                           limited_until=now + got.get("retry_after", 0))
        return queued
    scout_state.update(state="idle", failures=0, retry_after=0)
    if queued or not got:
        return queued
    with job_lock:
        if job["state"] in ("running", "signing_in") and job.get("kind") == "sweep":
            return ""
    if lock_held() or login_lock.locked():
        return ""
    if got.get("full"):
        scout.record_full_attempt()
        scout_state.update(said="Reconciling the board")
        return "refresh"
    unavailable_now = unavailable()
    if ((got.get("retry_only") and set(got["retry_only"]) <= unavailable_now)
            or (not force and blocked_delta and "google" in unavailable_now
                and blocked_delta == blocked_fingerprint())):
        scout_state.update(state="waiting", said="Reconnect in Settings")
        return ""
    if not got.get("changed"):
        scout_state.update(state="done", said="Up to date")
        with job_lock:
            if job["state"] == "idle" or (
                job["state"] in ("done", "failed") and job.get("job") == "delta"
            ):
                job.update(state="idle", message=last_refreshed() or job.get("message", ""), url="")
        return ""
    summary = str(got.get("summary") or "changes found")
    if got.get("transport") == "direct":
        runner = agent.pick()
        if (not runner or not runner.credential_quiet()
                or unavailable_now.intersection({"account", *agent.NEEDED_MCPS})):
            scout_state.update(state="waiting", said="Changes found. Sign in to update the analysis.")
            set_job("needs_login", "Reconnect the assistant to process the pending changes.")
            request_check()
            return ""
    scout_state.update(state="delta", said=f"Updating what moved ({summary})")
    return "delta"


def refresh_db_state() -> dict:
    """Check the read-only database replica session quietly in the background."""
    has_db = bool(settings.database_mcp() or settings.section("database").get("conn"))
    if not has_db:
        with db_lock:
            db_state.update(configured=False, state="none", said="No replica configured", at="")
            return dict(db_state)
    chk = doctor.check_database()
    now_hm = datetime.now().strftime("%H:%M")
    ok = chk.get("status") == "ok"
    with db_lock:
        if db_state.get("state") == "running" and not ok:
            return dict(db_state)
        db_state.update(
            configured=True,
            state="ok" if ok else "expired",
            said="Connected" if ok else "Session expired",
            at=now_hm,
        )
        return dict(db_state)


def reconnect_database() -> None:
    start_db_login()
    run_check(deep=False)


def start_db_login() -> None:
    """Launch `kraken cloudfarer login` in the user's browser without opening Terminal."""
    env = dict(os.environ)
    extra_path = f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin"
    env["PATH"] = f"{extra_path}:{env.get('PATH', '')}"
    kraken = shutil.which("kraken", path=env["PATH"])
    now_hm = datetime.now().strftime("%H:%M")
    if not kraken:
        with db_lock:
            db_state.update(
                configured=True,
                state="expired",
                said="kraken CLI is not installed on this Mac",
                at=now_hm,
            )
        return
    if doctor.check_database().get("status") == "ok":
        with db_lock:
            db_state.update(configured=True, state="ok", said="Connected", at=now_hm)
        return
    with db_lock:
        if db_state.get("state") == "running":
            return
        db_state.update(
            configured=True,
            state="running",
            said="Approve Okta login in browser…",
            at=now_hm,
        )
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [kraken, "cloudfarer", "login"],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        deadline = time.time() + 180
        while time.time() < deadline:
            time.sleep(3)
            chk = doctor.check_database()
            if chk.get("status") == "ok":
                if settings.section("database").get("conn"):
                    subprocess.run(
                        [kraken, "cloudfarer", "generate-aws-config"],
                        cwd=ROOT,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=15,
                        check=False,
                        env=env,
                    )
                with db_lock:
                    db_state.update(
                        configured=True,
                        state="ok",
                        said="Connected",
                        at=datetime.now().strftime("%H:%M"),
                    )
                return
            if proc.poll() is not None:
                break
        with db_lock:
            db_state["state"] = "expired"
        refresh_db_state()
    except OSError as exc:
        with db_lock:
            db_state.update(
                configured=True,
                state="expired",
                said=f"Could not start login: {exc}",
                at=datetime.now().strftime("%H:%M"),
            )
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()


def connect_one(kind: agent.Kind, args: list[str], label: str, done, report=None) -> bool:
    """Run one auth command on a PTY, show the link it prints, wait for it to land."""
    report = report or login_say
    if os.name == "nt":
        report("needs_login", f"Complete {label} in the provider's CLI, then retry in Settings.")
        return False
    import pty

    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [kind.binary, *args],
            cwd=ROOT,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=kind.env(),
            start_new_session=True,
        )
    except OSError as exc:
        os.close(master)
        report("needs_login", f"could not start {label}: {exc}")
        return False
    finally:
        os.close(slave)

    report("signing_in", f"Starting {label}")
    said: list[str] = []

    def read() -> None:
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                return
            if not chunk:
                return
            said.append(chunk.decode("utf-8", "replace"))

    threading.Thread(target=read, daemon=True).start()

    try:
        url, deadline = "", time.time() + 18
        while time.time() < deadline and not url and proc.poll() is None:
            found = URL_IN.search(ANSI.sub("", "".join(said)))
            if found:
                url = found.group(0).rstrip('.,")')
            else:
                time.sleep(0.5)

        if not url and proc.poll() is not None:
            if done():
                return True
            last = [ln.strip() for ln in ANSI.sub("", "".join(said)).splitlines() if ln.strip()]
            report(
                "needs_login",
                f"{label} stopped: {(last[-1] if last else 'no output')[:200]}. "
                "Check Zscaler is connected, then press Sign in again.",
            )
            return False

        report(
            "signing_in",
            f"Approve {label} in your browser, then come back here."
            if url
            else f"Check your browser to approve {label}, then come back here.",
            url,
        )

        end = time.time() + 240
        while time.time() < end:
            if proc.poll() is not None:
                time.sleep(1.5)
                return done()
            time.sleep(6)
            if done():
                return True
        return False
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        try:
            os.close(master)
        except OSError:
            pass


def login_hint(left: list[str]) -> str:
    """What to press next, for a blocker the Log in button can actually clear."""
    if "account" in left:
        return " Then press Log in to fetch it again."
    if set(left) <= set(agent.NEEDED_MCPS) | {"tools"}:
        return " Press Log in and approve each one."
    return ""


def signing_in() -> bool:
    with job_lock:
        return job["state"] == "signing_in"


def login_say(state: str, message: str, url: str = "") -> None:
    """The header line from a sign-in walk, unless a sweep is live under it."""
    with cancel_lock:
        if "sweep" in procs:
            return
    with job_lock:
        if job["state"] == "running" and job.get("kind") == "sweep":
            return
    set_job(state, message, url)


def start_login(fresh_key: bool = False) -> None:
    """Walk everything that needs authorising, one browser approval at a time."""
    if not login_lock.acquire(blocking=False):
        return
    try:
        _walk_logins(fresh_key)
        run_check(deep=False)
        if not lock_held() and not unavailable().intersection({"account", *agent.NEEDED_MCPS}):
            sync_wake.set()
    finally:
        login_lock.release()


def _ensure_mcp_servers_added(kind: agent.Kind, missing_names: list[str]) -> None:
    """Automatically register missing AI Hub or replica MCP servers."""
    env = kind._base_env()
    for name in missing_names:
        if name in ("asana", "slack", "google", "notion"):
            subprocess.run(
                [
                    kind.binary,
                    "mcp",
                    "add",
                    "--transport",
                    "http",
                    "--scope",
                    "user",
                    name,
                    f"{HUB_MCP_BASE}/{name}",
                ],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                env=env,
            )
    db_name = settings.database_mcp()
    if db_name and db_name in missing_names:
        db_cmd = str(settings.section("database").get("command") or "~/.local/bin/ktdb-mcp")
        cmd_path = Path(db_cmd).expanduser()
        if cmd_path.exists():
            db_conn = str(settings.section("database").get("conn") or "")
            args = [kind.binary, "mcp", "add", "--scope", "user"]
            if db_conn:
                args += ["-e", f"KTDB_CONN={db_conn}"]
            args += [db_name, "--", str(cmd_path)]
            subprocess.run(
                args,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                env=env,
            )


def _walk_logins(fresh_key: bool = False) -> None:
    _set_last_cred_fetch_ts(0.0)
    kind = agent.pick()
    if kind is None:
        login_say("needs_login", agent.blockers(None)[1])
        return
    login_say("signing_in", "Fetching the model credential. 1Password may ask for Touch ID.")
    if not kind.wait_for_credential(
        say=lambda m: login_say("signing_in", m),
        fresh=fresh_key,
    ):
        login_say("needs_login", agent.blockers(kind)[1] + login_hint(["account"]))
        return
    login_say("signing_in", "Credential fetched. Checking which connections need approving")
    try:
        states = kind.mcp_states()
    except (OSError, subprocess.SubprocessError) as exc:
        login_say("needs_login", f"could not read the connections: {exc}")
        return
    wanted = agent._mcp_allow()
    absent = [n for n in wanted if n not in states]
    if absent:
        login_say("signing_in", f"Adding {', '.join(n.title() for n in absent)}…")
        _ensure_mcp_servers_added(kind, absent)
        try:
            states = kind.mcp_states()
        except (OSError, subprocess.SubprocessError):
            states = {}
    still_absent = [n for n in agent.NEEDED_MCPS if n not in states]
    if still_absent:
        names = " and ".join(n.title() for n in still_absent)
        login_say(
            "needs_login",
            f"{names} {'is' if len(still_absent) == 1 else 'are'} not enabled on your AI Hub yet. "
            "Turn them on at hub.ai.ktl.net, then press Sign in.",
        )
        return
    for name, state in states.items():
        if state != "needs-auth" or name not in wanted:
            continue
        if not connect_one(
            kind,
            kind.login_args(name),
            f"the {name.title()} connection",
            lambda n=name: kind.mcp_states().get(n) == "connected",
        ):
            login_say("needs_login", f"{name.title()} still needs approval. Try again in Settings.")
            return
    agent.forget_readiness()
    login_say("signing_in", "Checking that a run would have Asana and Slack")
    left, message = blockers()
    if left:
        login_say("needs_login", message)
    else:
        login_say("idle", last_refreshed() or "Signed in and connected.")


def _external_pid_alive(fd: int, lock_path: Path) -> bool:
    """Return True if `fd` holds a live external (non-flock) PID younger than MAX_LOCK_AGE_SECS."""
    try:
        st = os.fstat(fd)
        if st.st_size == 0:
            return False
        if time.time() - st.st_mtime > MAX_LOCK_AGE_SECS:
            return False
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 256).decode("utf-8", "ignore").strip()
        if not raw:
            return False
        pid = int(raw.split()[0])
        # os.kill(pid, 0) can terminate a process on Windows. Only legacy
        # Unix wrappers use PID-only locks. Windows always uses lock_fd.
        if os.name == "nt" or pid <= 0 or pid == os.getpid():
            return False
        os.kill(pid, 0)
        return True
    except (ValueError, IndexError, OSError):
        return False


def lock_held() -> bool:
    """True when a refresh or prep is genuinely running, here or in a terminal.

    Checks the kernel lock (for server sweeps) and a live external PID
    (for shell scripts like `run_post.sh` and `bin/DANDORI`). Never creates the
    lock file when it does not exist.
    """
    lock_path = _lock_path()
    if not lock_path.exists():
        return False
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except OSError:
        try:
            fd = os.open(str(lock_path), os.O_RDONLY)
        except OSError:
            return False
    acquired = False
    try:
        try:
            io_util.lock_fd(fd, blocking=False)
            acquired = True
        except BlockingIOError:
            return True
        if _external_pid_alive(fd, lock_path):
            return True
        # Clear any dead/stale PID bytes while we hold the lock so shell scripts
        # also see it as free without unlinking the inode under flock.
        try:
            if os.fstat(fd).st_size > 0:
                os.ftruncate(fd, 0)
        except OSError:
            pass
        return False
    finally:
        try:
            if acquired:
                io_util.unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


@contextlib.contextmanager
def acquire_sweep_lock(kind: str) -> Iterator[int]:
    """Acquire `refresh.lock` via non-blocking `io_util.file_lock`.

    Acquired BEFORE pre-flight in `run_agent()` so two concurrent sweeps cannot
    race through credential/OAuth/calendar/scout checks. Writes our PID metadata
    for shell callers (`run_post.sh`, `bin/DANDORI`) and truncates the file back
    to 0 bytes before releasing `flock` so those callers never see our live
    server PID as a stuck lock after the sweep finishes.
    """
    lock_path = _lock_path()
    io_util.ensure_private_dir(lock_path.parent)
    with io_util.file_lock(lock_path, blocking=False) as fd:
        if _external_pid_alive(fd, lock_path):
            raise BlockingIOError("refresh.lock is held by an external process")
        meta = f"{os.getpid()} desk-server {kind} {datetime.now():%H:%M}\n"
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, meta.encode("utf-8"))
        except OSError:
            pass
        try:
            yield fd
        finally:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass


JOBS = {
    "refresh": ("core/prompts/refresh.md", "Reading every open ticket and the threads behind them"),
    "delta": ("core/prompts/refresh.md", "Updating only what moved"),
    "prep": ("core/prompts/prep.md", "Sweeping everything, then writing your script"),
}

DELTA_PROMPT_TAIL = (
    "\n\n---\n\n"
    "## Delta refresh\n\n"
    "Stage 1 (`./core/scout.py`) saved changes and incomplete reads to `{delta_rel}`. "
    "Follow **Delta mode** in the prompt above:\n"
    "1. Turn 1: Run `./core/digest.py --delta` once (never plain `./core/digest.py` or `--full`).\n"
    "2. Fetch every source under `TO FETCH IN ONE PARALLEL TURN`, including RETRY entries "
    "and their follow-ups. Do not repeat successful reads. On MEETING REVIEW reconcile "
    "every open ticket, step and unsent draft against the notes and latest comments.\n"
    "3. Write `tmp/patch.json` with `\"swept\": true` only on complete coverage. "
    "Apply with `./core/apply.py tmp/patch.json`, "
    "run `./core/check.py`, fix anything it flags, and report concisely what moved.\n"
)

REFRESH_SCOUTED_TAIL = (
    "\n\n---\n\n"
    "## Scouted full refresh (Stage 1 scout already finished)\n\n"
    "Stage 1 (`./core/scout.py`) has just checked the Asana census, Asana gate, CE builds, "
    "every live Slack thread, your sends and mentions, active canvases, client email, and "
    "meeting notes, and saved the result to `{delta_rel}` ({summary}).\n"
    "1. Turn 1: Run `./core/digest.py --scouted` once (never plain `./core/digest.py` or `--full`). "
    "It shows `DELTA FINDINGS` plus EVERY open ticket expanded for full board hygiene.\n"
    "2. Turn 2: Fetch ONLY what `TO FETCH IN ONE PARALLEL TURN` lists (plus any unread meeting "
    "notes listed in `DELTA FINDINGS`). Do NOT re-run the Asana census, gate, Slack thread reads, "
    "or Slack searches already checked by Stage 1. Complete all RETRY reads and follow-ups. "
    "If a required read fails, report the gap and omit swept.\n"
    "3. Perform full board-wide hygiene across all open tickets (fix every `OUT OF DATE` audit "
    "finding, clean stale `where_it_stands` / `build.waiting_on` prose, retire resolved `news`, "
    "sync milestone phases/tickets, write today's `brief` if missing), write `tmp/patch.json` "
    "with `\"swept\": true` only on complete coverage, apply with `./core/apply.py tmp/patch.json`, and run `./core/check.py`.\n"
)

PREP_FRESH_MINS = 30

PREP_CURRENT_TAIL = (
    "\n\n---\n\n"
    "## The board is current (checked by the server before this run)\n\n"
    "{why} No meeting notes are waiting. **Skip half one entirely**: no census, no gate, "
    "no milestone search, no Slack, email or meeting-note reads, whatever the SWEEP PLAN "
    "lists. Call only `get_tasks(section=...)` for the running order where the profile "
    "names a section, then write the script. Leave `\"swept\"` out of the patch: nothing "
    "was swept.\n"
)

PREP_DELTA_TAIL = (
    "\n\n---\n\n"
    "## Only what moved (checked by the server before this run)\n\n"
    "Stage 1 (`./core/scout.py`) has just checked the Asana census and gates, every live "
    "Slack thread, your sends and mentions, canvases, client email and meeting notes, and "
    "found: {summary}. It saved that to `{delta_rel}`. So half one is only that:\n"
    "1. Turn 1: run `./core/digest.py --full` and `./core/digest.py --delta` in the same "
    "message. Those are the two reads of the board for this run.\n"
    "2. Turn 2: fetch only what `TO FETCH IN ONE PARALLEL TURN` lists, plus the meeting "
    "notes the full digest's steps D, N and R name. The census, the gate and the Slack "
    "reads are done: their results are in `DELTA FINDINGS`, so do not run them again.\n"
    "3. Complete all RETRY reads and follow-ups. Fold what moved into the patch the way half one says, "
    "include `\"swept\": true` only on complete coverage, then write the script in the same patch.\n"
)


def _age_mins(stamp: str) -> float | None:
    dt = scout._parse_iso(stamp)
    if dt is None:
        return None
    return (settings.now() - dt).total_seconds() / 60


def notes_waiting(b: dict) -> list[str]:
    """Meeting notes a sweep still has to fold in, as names for the log."""
    out = []
    st = calendar_sync.standup_notes(b)
    if st and st.get("ready"):
        out.append(st.get("title") or "the standup")
    taken = {d["url"] for d in (st or {}).get("docs") or []}
    out += [
        e["title"]
        for e in calendar_sync.unread_notes(b)
        if not {n["url"] for n in e.get("notes") or []} & taken
    ]
    out += [r["name"] for r in calendar_sync.unfolded_room_notes(b)]
    return out


def prep_plan(say: Callable[[str], None]) -> str:
    """How much of a sweep this prep needs, decided here rather than by the model."""
    if scout.daily_full_refresh_due():
        return ""
    b = board.load(_board_path(), track_base=False)
    seen = scout.load_seen()
    ages = [
        a
        for a in (
            _age_mins(b.get("checked_at") or ""),
            _age_mins(seen.get("verified_clean_at") or ""),
        )
        if a is not None
    ]
    age = min(ages) if ages else None
    waiting = notes_waiting(b)
    if (age is not None and age <= PREP_FRESH_MINS and not waiting
            and not scout.pending_sync(str(b.get("checked_at") or ""), seen)
            and not scout.posted_since_sweep(b)):
        return PREP_CURRENT_TAIL.format(
            why=f"The board was last swept or verified clean {int(age)} minutes ago."
        )
    since = str(b.get("checked_at") or "")[11:16] or "the last sweep"
    say(f"Checking what moved since {since}")
    try:
        got = scout.check(check_calendar=False)
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}
    if got.get("error"):
        return ""
    if not got.get("changed"):
        return PREP_CURRENT_TAIL.format(
            why="Stage 1 (`./core/scout.py`) has just checked every Asana and Slack source "
            "and found nothing new since the last sweep."
        )
    return PREP_DELTA_TAIL.format(
        summary=str(got.get("summary") or "changes"),
        delta_rel=settings.client_rel(scout.DELTA),
    )


def refresh_plan(say: Callable[[str], None]) -> str:
    """Reuse verified Stage 1 receipts before a full refresh."""
    b = board.load(_board_path(), track_base=False)
    since = str(b.get("checked_at") or "")[11:16] or "the last sweep"
    say(f"Scouting Asana and Slack since {since}")
    try:
        got = scout.check(always_write_delta=True, check_calendar=False)
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}
    if got.get("error"):
        return ""
    summary = (
        str(got.get("summary") or "zero external changes")
        if got.get("changed")
        else "zero external changes"
    )
    return REFRESH_SCOUTED_TAIL.format(
        summary=summary, delta_rel=settings.client_rel(scout.DELTA)
    )


def agent_model(kind: str) -> str:
    """Which model a refresh or a prep runs on."""
    return agent.model_for(kind)


def _handoff_prompt(kind: str, handoff: tuple | None) -> str:
    """Reuse an in-flight scout's complete findings, including any explicit RETRY reads."""
    if not handoff:
        return ""
    inputs, mtime, summary = handoff
    try:
        if inputs != scout._inputs() or scout.DELTA.stat().st_mtime_ns != mtime:
            return ""
    except OSError:
        return ""
    tail = PREP_DELTA_TAIL if kind == "prep" else REFRESH_SCOUTED_TAIL
    return tail.format(summary=summary, delta_rel=settings.client_rel(scout.DELTA))


def run_agent(kind: str, background: bool = False, handoff: tuple | None = None) -> None:
    """One agent pass over a prompt, then the page reconciles its changed sections.

    Acquires the file lock sweep lock BEFORE pre-flight (stale tmp cleanup,
    credential wait, OAuth login, calendar sync, scout) so two concurrent sweeps
    cannot race during pre-flight.
    """
    global blocked_delta
    prompt_name, running_note = JOBS[kind]
    with job_lock:
        job["background"] = background
        job["job"] = kind

    prompt = settings.resolve_prompt(prompt_name)
    if not prompt.exists():
        set_job("failed", f"{prompt_name} is missing")
        return
    runner = agent.pick()
    if runner is None:
        set_job("failed", agent.blockers(None)[1])
        return

    nxt = ""
    try:
        with acquire_sweep_lock(kind):
            if kind == "refresh" and not background:
                scout.record_full_attempt()
            checked_before = board_checked_at()
            before = notify.change_snapshot(board.load(_board_path(), track_base=False)) if _board_path().exists() else None
            # Clean unapplied patch files from any dead run only after acquiring the lock.
            for tmp_dir in {settings.TMP_DIR, settings.agent_directory() / "tmp"}:
                (tmp_dir / "patch.json").unlink(missing_ok=True)

            if not background:
                runner.wait_for_credential(say=lambda m: set_job("signing_in", m))
            left, message = blockers()
            if left and not background and set(left) <= set(agent.NEEDED_MCPS) | {"tools"}:
                set_job("signing_in", "Reconnecting before the run")
                start_login()
                left, message = blockers()
            if left:
                set_job("needs_login", message + login_hint(left))
                return

            if calendar_available() and (calendar_sync.due() or calendar_sync.stale_for_sweep()):
                set_job("running", "Reading the calendar for new meeting notes")
                read_calendar()
                for _ in range(120):
                    with cal_lock:
                        if cal["state"] != "running":
                            break
                    time.sleep(2)

            set_job("running", running_note, background=background)
            with job_lock:
                job["job"] = kind

            prep_tail = _handoff_prompt(kind, handoff)
            if kind in ("prep", "refresh") and not prep_tail:
                plan = prep_plan if kind == "prep" else refresh_plan
                prep_tail = plan(lambda m: set_job("running", m, background=background))
                set_job("running", running_note, background=background)
                with job_lock:
                    job["job"] = kind
            keep.keep(kind)
            log = settings.LOGS_DIR / f"{kind}-{datetime.now():%Y-%m-%d}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            model = agent_model(kind)
            cmd = runner.command(model, effort=agent.effort_for(kind), job=kind)

            timeout = PREP_TIMEOUT_SECS if kind == "prep" else TIMEOUT_SECS
            waits = list(RECONNECT_WAITS)
            resumes = MID_STREAM_RESUMES
            refetches = KEY_REFETCHES
            carry_on = ""
            lock_path = _lock_path()
            for attempt in range(1, 4 + MID_STREAM_RESUMES + KEY_REFETCHES):
                with log.open("a", encoding="utf-8") as fh:
                    fh.write(
                        f"\n=== {datetime.now():%H:%M:%S} {kind} on "
                        f"{runner.name}/{model}/{agent.effort_for(kind) or 'default'}"
                        f"{', resuming ' + carry_on if carry_on else ''} ===\n"
                    )
                    fh.flush()
                    if carry_on:
                        ran = run_stream(
                            cmd + runner.resume(carry_on),
                            RESUME_NOTE,
                            timeout,
                            fh,
                            kind=runner,
                        )
                    else:
                        full_prompt = settings.prompt(prompt)
                        if kind == "delta":
                            full_prompt += DELTA_PROMPT_TAIL.format(
                                delta_rel=settings.client_rel(scout.DELTA)
                            )
                        full_prompt += prep_tail
                        ran = run_stream(cmd, full_prompt, timeout, fh, kind=runner)
                    fh.write(
                        f"\n{ran.text}\n"
                        f"=== {kind} ended after {ran.took}s, {ran.calls} tool calls, "
                        f"exit {ran.code}{', stalled' if ran.stalled else ''} ===\n"
                    )
                if key_refused(ran):
                    fresh_start = not ran.calls and not carry_on
                    if refetches and (fresh_start or ran.session):
                        refetches -= 1
                        set_job(
                            "signing_in",
                            "The model gateway turned the key down. "
                            "Fetching it again: 1Password may ask for Touch ID",
                        )
                        if runner.wait_for_credential(
                            say=lambda m: set_job("signing_in", m),
                            fresh=True,
                        ):
                            if not fresh_start:
                                carry_on = ran.session
                            try:
                                lock_path.touch()
                            except OSError:
                                pass
                            set_job(
                                "running",
                                f"Fetched the key again after {ran.calls} "
                                "steps. Picking the same run up where it stopped"
                                if carry_on
                                else running_note,
                            )
                            time.sleep(RECONNECT_WAITS[0])
                            continue
                    done = (
                        f" The {kind} stopped after {ran.calls} steps without "
                        f"finishing; see {log.name}."
                        if ran.calls
                        else " Nothing was read or changed."
                    )
                    set_job("needs_login", KEY_NOTE.format(why=refused_why(ran)) + done)
                    return
                if resumes and resumable(ran, resumed=bool(carry_on)):
                    resumes -= 1
                    carry_on = ran.session
                    try:
                        lock_path.touch()
                    except OSError:
                        pass
                    set_job(
                        "running",
                        f"the connection to the model dropped after "
                        f"{ran.calls} steps. Picking the same run up "
                        "where it stopped",
                    )
                    time.sleep(10)
                    continue
                if ran.code is None:
                    if ran.stalled and ran.calls:
                        set_job(
                            "failed",
                            f"the {kind} stopped answering after {ran.calls} steps "
                            f"and was stopped. It may have written part of the "
                            f"board, so read {log.name} before pressing it again.",
                        )
                    elif ran.stalled:
                        set_job(
                            "failed",
                            f"the {kind} went quiet and was stopped, so a connection "
                            "has most likely lapsed. Open Settings -> Connections "
                            "and press Test connections, then try again.",
                        )
                    else:
                        set_job(
                            "failed",
                            f"the {kind} ran past {timeout // 60} minutes and was stopped",
                        )
                    return
                if ran.code == 0 and AUTH_STOP.search(ran.text) and len(ran.text) < 400:
                    if background:
                        agent.forget_readiness()
                        request_check()
                        set_job("needs_login", "Check connections in Settings to resume syncing.")
                        return
                    set_job("signing_in", "A connection dropped mid-run. Reconnecting")
                    start_login()
                    if not blockers()[0]:
                        set_job(
                            "failed",
                            f"{ran.text.strip()} Reconnected: press "
                            f"{'Refresh' if kind == 'refresh' else 'Write prep'} again.",
                        )
                    return
                if ran.code == 0 and ran.text and not ran.calls:
                    set_job("failed", f"{ran.text.strip()[:300]} Nothing on the board changed.")
                    return
                if ran.code == 0 and ran.text:
                    if not _board_path().exists():
                        set_job(
                            "failed",
                            f"the {kind} finished without writing {settings.client_rel(_board_path())}. "
                            f"Check {settings.client_rel(log)} or press it again.",
                        )
                        return
                    # apply.py removes the scout handoff only after a swept
                    # patch has been saved. A partial run must not say Updated.
                    if (scout.DELTA.exists() or
                            (kind in ("delta", "refresh") and board_checked_at() == checked_before)):
                        blocked_delta = blocked_fingerprint()
                        request_check()
                        set_job("failed", "Incomplete source checks. The next check will retry them.")
                        return
                    blocked_delta = ""
                    if kind == "refresh" and not scout.load_seen().get("link_gaps"):
                        scout.record_full_refresh()
                    if settings.auto_asana_status():
                        try:
                            asana_status.sync_owned_statuses()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        if _rebuild_hook is not None:
                            _rebuild_hook(True)
                        else:
                            import tick
                            tick.rebuild()
                    except Exception:
                        # The write was verified above. Repeating paid research cannot fix a render fault.
                        traceback.print_exc()
                        set_job("failed", "Changes saved. The display could not update. Retrying the local view.")
                        return
                    if before is not None:
                        try:
                            notify.record_changes(before, board.load(_board_path(), track_base=False))
                        except Exception:
                            traceback.print_exc()  # Notification failures never invalidate a sweep.
                    notify.sync_reminders_bg()
                    done_msg = {
                        "refresh": "Refreshed",
                        "delta": "Updated",
                        "prep": "Script written",
                    }.get(kind, "Refreshed")
                    set_job("done", done_msg)
                    return
                if connection_lost(ran) and waits and attempt < 3:
                    wait = waits.pop(0)
                    set_job(
                        "running",
                        f"the connection to the model dropped. Trying again in {wait}s",
                    )
                    time.sleep(wait)
                    set_job("running", running_note)
                    continue
                if attempt == 1 and not ran.text and not ran.calls:
                    set_job("running", f"the connection dropped before it started. {running_note}")
                    continue
                if connection_lost(ran):
                    set_job(
                        "failed",
                        f"the {kind} could not reach the model, so nothing was "
                        "read or changed. Check Zscaler shows connected, then "
                        "press it again.",
                    )
                    return
                set_job("failed", failure_note(kind, ran, log.name))
                return
    except BlockingIOError:
        set_job("failed", "a refresh or prep is already running. Let it finish.")
        return
    finally:
        clear_live("sweep")
        with job_lock:
            if _queued_sweep[0]:
                if job.get("state") != "needs_login":
                    nxt = _queued_sweep[0]
                _queued_sweep[0] = ""
                job.pop("queued", None)
        # Every exit above returns through finally. Dispatch here, after the
        # file lock is released, or the queued job silently disappears.
        if nxt:
            set_job("running", "Starting", background=False)
            run_agent(nxt, background=False)


AUTH_STOP = re.compile(
    r"\b(asana|slack)\b.{0,80}\b(missing|disconnected|not connected|authenticat|authori[sz]|"
    r"unavailable|no tools?|log ?in|sign ?in|re-?auth)",
    re.I | re.S,
)


def failure_note(kind: str, ran: Ran, log_name: str) -> str:
    """Why it stopped, in words, rather than an exit code and a filename."""
    said = f"{ran.text}\n{ran.noise}"
    if not ran.text and not ran.calls:
        return (
            "the connection to the agent dropped twice before it started, so nothing "
            "was read or changed. Press Refresh again, or type refresh in a chat on "
            "this folder."
        )
    if not ran.text:
        return (
            f"the {kind} stopped after {ran.calls} steps without reporting, so the board "
            f"may be half swept. Read {log_name} before pressing it again."
        )
    if re.search(r"not logged in|unauthori[sz]ed|401", said, re.I):
        return "the agent is signed out. Press Log in, then Refresh."
    if re.search(r"rate limit|quota|429", said, re.I):
        return "the agent hit a usage limit. Wait a few minutes, then Refresh."
    last = [ln for ln in ANSI.sub("", said).splitlines() if ln.strip()]
    if last:
        return f"the {kind} stopped: {last[-1][:160]} (exit {ran.code}, {log_name})"
    return (
        f"the agent exited {ran.code} without saying anything. The board is as it was. "
        f"See {log_name}"
    )
