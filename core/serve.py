#!/usr/bin/env python3
"""Serve the desk page locally, so the page can do things a file:// page cannot.

Two jobs. It renders the page fresh on every load, from the JSON and the state
file, so what you see is never a stale build. And it gives the Refresh button
somewhere to send its click: the button asks this server to run the agent, the
server reports progress, the page reloads itself when the work lands.

Local only. It binds to the loopback address and every call carries a key
generated at startup, so nothing else on the machine can start an agent run.

    python3 core/serve.py            start on 127.0.0.1 at the desk's port (8787 by default)
    python3 core/serve.py --port N   somewhere else
"""

from __future__ import annotations

import argparse
import base64
import copy
import gzip
import hashlib
import hmac
import importlib
import json
import os
import pty
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlparse

import agent
import asana_status
import board
import calendar_sync
import doctor
import handoff_hook
import ide
import io_util
import keep
import mcp_server
import notify
import plugins
import quick_edit
import render
import render_desk
import render_desk_md
import scout
import settings
import setup_page
import targets

ROOT = settings.REPO
KEY = secrets.token_urlsafe(16)
# Which server drew the page, without giving away the key: /api/status answers
# anyone, and in --lan mode that means anything on the wifi. A restart makes a new
# key, so a page drawn by the last server has every button refused with "bad key"
# while its status line looks perfectly healthy. The page compares this and
# reloads, which is how it picks up the new key.
BOOT = hashlib.blake2s(KEY.encode(), digest_size=4).hexdigest()
# The port the desk itself answers on, and the only one that gets to write
# state/serve.json. The terminal command (`desk.command`), the Dock icon and
# launchd all expect it here.
DESK_PORT = settings.port()
# A refresh is a sweep. A prep is that same sweep and then the script written on
# top of it, so it needs longer before the timeout counts it dead: a lean sweep
# that finishes in time only to have the script it set up killed is the worst
# outcome, because the page then shows yesterday's words on a board swept today.
#
# These are the runaway guard, not the liveness check: the stall watchdog below
# is what catches a dead run. A heavy day is what sized them: with a new ticket
# and an extra meeting to fold in, the sweep half of a prep alone once took
# sixteen minutes on Opus, three of its turns thinking for two to six minutes
# each, and the old twenty-minute cap stopped it before it wrote a word. The run
# that then got through took 34 minutes, so the cap sits well clear of that.
TIMEOUT_SECS = 1800
PREP_TIMEOUT_SECS = 2700
# A launched agent that streams nothing for this long is a dead session (a lapsed
# login, the MCP servers down), not slow work: a real sweep emits a tool call
# within seconds and keeps emitting. Stop it here with a re-auth message rather
# than making the owner watch the full timeout for a run that was never going to do
# anything. "0 tool calls in 900s" is the exact failure this catches.
#
# Claude Code takes its time coming up, though: a cold start spent 160 seconds
# before its first token on this gateway, and killing a run that was only still
# connecting is the worse mistake. So the clock does not start until the agent
# says something, and STARTUP_GRACE_SECS is how long it has to say anything.
#
# While a request to the model is in flight, silence means something else again.
# Thinking arrives whole rather than streamed, so a long think on a 300k-token
# context is minutes with nothing to show, and 150s is what once killed a prep
# 43 tool calls in with every server connected. MODEL_STALL_SECS is that
# case, and a request that truly hangs is still caught: the CLI's own request
# timeout is ten minutes and it reports its retries, which count as life.
STALL_SECS = 150
STARTUP_GRACE_SECS = 300
MODEL_STALL_SECS = 480

job = {"state": "idle", "message": "", "url": "", "at": ""}
job_lock = threading.Lock()

# What the agent is doing this second, for the card that is waiting on it. A
# question takes thirty seconds to two minutes, and a button that says "Sending"
# for all of it is indistinguishable from one that has broken. The agent prints
# as it goes, so the page can show the last thing it said and how long it has
# been going, which is the difference between waiting and wondering.
# One entry per run, keyed like `procs`: "sweep" for a refresh or prep, the ask id
# for a question. A single shared slot meant two questions at once showed each
# other's progress, and the first to finish blanked the line for the rest.
live: dict[str, dict] = {}
live_lock = threading.Lock()

# Questions wait in a line rather than being turned away. Asking about one job
# and then noticing something on the next card is the normal way to read the
# page, and "something is already running, ask again" makes the owner hold the
# second question in their head until the first lands.
ask_queue: "queue.Queue[tuple[str, str, str, str]]" = queue.Queue()

# Questions run a pool at a time, so asking on a second card does not wait out
# the first. Cancel needs the process per question, not one shared slot, or
# cancelling B would reach for A's process.
#
# Nothing here waits for anything else any more. A question used to wait up to
# five minutes for a sweep, and a sweep for every question, because each was a
# read-modify-write of the whole board and the later save erased the earlier.
# board.save() now merges under a lock, field by field, so a question answered
# mid-refresh and the refresh itself both land. Only two sweeps exclude each
# other, through state/refresh.lock, since two of them would both take the
# same event onto the same ticket.
ASK_WORKERS = 4
procs: dict[str, "subprocess.Popen[str]"] = {}   # ask_id (or "sweep") -> live process
asks_running = 0                                  # questions in their agent run right now
cancelled: set[str] = set()
cancel_lock = threading.Lock()


def cancel_ask(ask_id: str) -> str:
    """Stop a question, whether it is running or still in the line."""
    with cancel_lock:
        cancelled.add(ask_id)
        proc = procs.get(ask_id)
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass
        return "stopped"
    # Still in the line, so nothing will touch its row until the worker reaches
    # it. Say so on the row now, or the card redrawn a second later would draw
    # it as still waiting.
    row = next((r for r in load_asks() if r.get("id") == ask_id), None)
    if row and row.get("state") == "queued":
        row.update(state="cancelled", answer="You called this one off.")
        save_ask(row)
    return "dropped from the queue"


def ask_worker() -> None:
    """Drain the queue, one question at a time, for the life of the server."""
    while True:
        args = ask_queue.get()
        try:
            with cancel_lock:
                dead = args[0] in cancelled
            if dead:
                row = next((r for r in load_asks() if r.get("id") == args[0]), None)
                if row:
                    row.update(state="cancelled", answer="You called this one off.")
                    save_ask(row)
                continue
            run_ask(*args)
        except Exception as exc:  # a thread that dies takes the queue with it
            row = next((r for r in load_asks() if r.get("id") == args[0]), None)
            if row:
                row.update(state="failed", answer=f"Could not run the question: {exc}")
                save_ask(row)
            set_job("failed", f"could not run the question: {exc}")
        finally:
            ask_queue.task_done()


def pending_asks() -> dict[str, str]:
    """Every question not yet answered, by id, so a card can find its own.

    A card used to watch the one global job state, which is wrong the moment two
    things are in flight: an ask that finished while a refresh was starting left
    the card spinning on "Sending" with its answer already written to disk.
    """
    with cancel_lock:
        gone = set(cancelled)
    return {
        str(r.get("id")): str(r.get("state"))
        for r in load_asks()
        if r.get("state") in ("queued", "running") and str(r.get("id")) not in gone
    }


def set_live(key: str, last: str = "", add: int = 0, start: bool = False,
             step: bool = False) -> None:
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
            k: {"seconds": int(time.time() - v["since"]), "last": v["last"],
                "written": v["chars"], "steps": v.get("steps", 0)}
            for k, v in live.items()
        }


BOARD = settings.STATE_DIR / "board.json"
ASKS = settings.STATE_DIR / "asks.json"
asks_lock = threading.Lock()

def icon_src(name: str) -> str:
    """The icon path with the file's own timestamp on it.

    Chrome caches an installed app's icon against the URL it was fetched from,
    so an icon redrawn at the same path never reaches the Dock. Moving the URL
    whenever the file changes is what makes a redraw actually show up.
    """
    icon = settings.PACKAGING / name
    stamp = int(icon.stat().st_mtime) if icon.exists() else 0
    return f"/{name}?v={stamp}"


# Chrome reads this when you install the page as an app, and takes the Dock icon
# from it. Without it the installed app wears the Chrome logo. Built per request,
# so redrawing the icon is enough: nothing has to remember to restart the server.
def manifest() -> dict:
    return {
        "name": settings.desk_name(),
        "short_name": "DANDORI",
        "description": "Every open ticket of yours, what is left to do, and what to say.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f4f6fa",
        "theme_color": "#0d1524",
        "icons": [
            {"src": icon_src("icon-192.png"), "sizes": "192x192",
             "type": "image/png", "purpose": "any"},
            {"src": icon_src("icon-512.png"), "sizes": "512x512",
             "type": "image/png", "purpose": "any"},
        ],
    }


render_lock = threading.Lock()
# The board mtime the served desk.md was last rendered from, so a plain reload
# does not redraw a file the browser never sees.
_md_rendered_mtime: float | None = None
_renderer_sig: tuple | None = None
_RENDER_MODS = (
    "render",
    "render_dialogs",
    "render_milestone",
    "render_prioritize",
    "render_brief",
    "render_week",
    "render_path",
    "render_standup",
    "render_chat",
    "render_desk",
    "render_desk_md",
)


def _reload_renderers_if_changed() -> None:
    """Hot-reload `core/render*.py` in dependency order if any renderer file was
    edited on disk, keeping ~25ms in-process renders without stale code."""
    global _renderer_sig
    sig = tuple(
        (p.name, p.stat().st_mtime_ns)
        for p in sorted(settings.CORE.glob("render*.py"))
    )
    if _renderer_sig is None:
        _renderer_sig = sig
        return
    if sig == _renderer_sig:
        return
    for mname in _RENDER_MODS:
        mod = sys.modules.get(mname)
        if mod is not None:
            importlib.reload(mod)
    _renderer_sig = sig


def rebuild() -> str:
    """Render the desk in-process and hand back the HTML, so every load is fast
    (~25ms instead of spawning Python subprocesses) and always current."""
    global _md_rendered_mtime
    html_path = settings.OUTPUT_DIR / "desk.html"
    md_path = settings.OUTPUT_DIR / "desk.md"
    with render_lock:
        _reload_renderers_if_changed()
        data = board.load()
        settings.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        render_desk.load_asks(ASKS)
        glossed = render.apply_glossary(copy.deepcopy(data))
        html_text = render_desk.render(glossed)
        tmp_h = html_path.with_name(f"{html_path.name}.{os.getpid()}.tmp")
        tmp_h.write_text(html_text, encoding="utf-8")
        os.replace(tmp_h, html_path)

        try:
            bmtime: float | None = BOARD.stat().st_mtime
        except OSError:
            bmtime = None
        if bmtime is None or not md_path.exists() or _md_rendered_mtime != bmtime:
            render_desk_md.load_asks(ASKS)
            md_text = render_desk_md.render(glossed)
            tmp_m = md_path.with_name(f"{md_path.name}.{os.getpid()}.tmp")
            tmp_m.write_text(md_text, encoding="utf-8")
            os.replace(tmp_m, md_path)
            _md_rendered_mtime = bmtime
        return html_text


def sync_status_info() -> tuple[str, str]:
    """Return `(label, tone)` for the header sync pill, with honest staleness thresholds.

    - `< 45m`: green (`ok`), `"Up to date · checked HH:MM"` / `"Up to date · refreshed HH:MM"`
    - `45m .. 4h` (same day): amber (`warn`), `"Checked Xm ago · HH:MM"`
    - `>= 4h` (or previous day `>= 60m`): amber (`warn`), `"Stale · checked ..."`
    """
    b_raw = ""
    try:
        with BOARD.open("rb") as fh:
            head = fh.read(4096).decode("utf-8", "ignore")
        m = re.search(r'"checked_at"\s*:\s*"([^"]+)"', head)
        if m:
            b_raw = m.group(1)
    except OSError:
        pass
    seen = scout.load_seen()
    s_raw = str(seen.get("verified_clean_at") or "")
    try:
        b_at = datetime.fromisoformat(b_raw) if b_raw else None
    except ValueError:
        b_at = None
    try:
        s_at = datetime.fromisoformat(s_raw) if s_raw else None
    except ValueError:
        s_at = None

    candidates = [dt for dt in (b_at, s_at) if dt is not None]
    if not candidates:
        return "Never checked", "warn"
    latest = max(candidates)
    now = datetime.now(latest.tzinfo) if latest.tzinfo else datetime.now()
    age_mins = max(0.0, (now - latest).total_seconds() / 60.0)
    same_day = latest.date() == now.date()
    when = latest.strftime("%H:%M") if same_day else latest.strftime("%-d %b %H:%M")

    if age_mins >= 240 or (not same_day and age_mins >= 60):
        return f"Stale · checked {when}", "warn"
    if age_mins >= 45:
        if same_day and age_mins < 90:
            return f"Checked {int(age_mins)}m ago · {when}", "warn"
        return f"Checked {when}", "warn"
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
            state=state, message=message, url=url, kind=kind,
            at=datetime.now().strftime("%H:%M"),
        )
        if background is not None:
            job["background"] = background
        elif state in ("idle", "done", "failed", "needs_login"):
            job["background"] = False
            job.pop("queued", None)


def ask_job(state: str, message: str = "", url: str = "") -> None:
    """The header line, from a question, unless a sweep is using it.

    Each card shows its own question's progress, so the header is only a
    courtesy for asks. A refresh running beside them owns it: "Answered in 40s"
    over a sweep still going would read as the sweep being finished.
    """
    with job_lock:
        if job.get("kind") == "sweep" and job["state"] == "running":
            return
    set_job(state, message, url, kind="ask")


def guarded(work: Callable[[], None], what: str) -> Callable[[], None]:
    """Run a worker so that a crash in it reaches the page.

    The button sets "running" before the thread starts, so anything that escapes
    the worker leaves the spinner turning for ever: the page has been told work
    began and will never be told otherwise. That is exactly what happened to a
    server left running across this change, where `blockers()` raised
    `TimeoutExpired` on a `cursor-agent status` that never answered and Refresh
    read "Starting" until it was restarted. A stuck spinner is worse than a
    failure, because a failure says what to do next.
    """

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
            set_job("failed",
                    f"the {what} could not start, which is a fault in the desk rather "
                    f"than in your work. Nothing was changed. See {settings.client_rel(settings.LOGS_DIR / 'serve.log')}")

    return run


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
URL_IN = re.compile(r"https://[^\s\x07\x1b]+")


# The CLI holds its prose to the end in text mode, so a sweep printed nothing
# for as long as it ran and the page had a fixed sentence to show. Asking for
# events instead means every tool call arrives the moment it starts, which is
# what the wait actually consists of. Which flags turn streaming on, and how to
# read what comes back, is what the two CLIs disagree about most, so `agent.py`
# owns both and this file only ever sees ("call" | "said" | "result", text).

# The same step, said in the words the owner would use. The log keeps the raw phrase,
# because that is what a slow run is diagnosed from, but the line under the
# spinner is read by someone waiting rather than someone debugging, and
# "mcp asana: get_task_stories" tells them nothing they wanted to know. Tested
# against the raw phrase in order, so the specific cases come before the general.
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
    # The verb wins over the path, because "Editing docs/..." is a change they are
    # about to see and reporting it as reading would be a lie about the direction.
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


def read_events(stream, said: list[str], noise: list[str], calls: list[str],
                began: float, beat: list[float], fh=None,
                kind: agent.Kind | None = None,
                thinking: list[bool] | None = None, key: str = "sweep",
                session: list[str] | None = None) -> None:
    """Turn the agent's event stream into progress, and into a readable log.

    Three things come out of one pass: the final message, whatever the CLI said
    that was not an event (reconnect notices, warnings), and a timed list of the
    tool calls. The last of those is how a slow sweep is diagnosed later: the log
    shows where the minutes went rather than only what it concluded.

    Which events mean what is the CLI's business, so `kind.event` answers that
    and this only has to know the three things it can be told.

    `thinking`, when given, is kept true while a model request is in flight, so
    the watchdog can tell a model at work from a session that has gone.
    """
    reader = kind or agent.KINDS[0]
    thinking = thinking if thinking is not None else [False]
    try:
        for raw in stream:
            clean = ANSI.sub("", raw).strip()
            if not clean:
                continue
            beat[0] = time.monotonic()   # any line from the agent is a sign of life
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
            what, text = reader.event(event)
            if what == "session":
                if session is not None and text:
                    session[:] = [text]
            elif what in ("model", "idle"):
                thinking[0] = what == "model"
            elif what == "said":
                said.append(text)
                set_live(key, add=len(text))
                # A sweep narrates between calls ("Now let me check the..."), and
                # half a sentence of that is noise on the progress line. It shows
                # the step it is on instead; an ask, which makes few calls, keeps
                # the tail of what it is writing.
                tail = "".join(said)[-200:].replace("\n", " ").strip()
                if tail and key != "sweep":
                    set_live(key, last=tail)
            elif what == "call":
                # The tool runs now, not the model, so a hung MCP call gets
                # the ordinary stall window rather than the model's.
                thinking[0] = False
                calls.append(text)
                set_live(key, last=plain_phrase(text), step=True)
                if fh is not None:
                    fh.write(f"  [{mmss(time.monotonic() - began)}] {text}\n")
                    fh.flush()
            elif what == "result":
                # The whole final message, which is cleaner than the deltas: it
                # is the report without the narration between tool calls.
                said[:] = [text]
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


class Ran(NamedTuple):
    text: str      # the agent's final message
    noise: str     # what the CLI said that was not an event
    code: int | None  # None means it was still going at the timeout
    took: int
    calls: int
    stalled: bool = False  # killed for producing nothing, not for running long
    session: str = ""      # the CLI's session id, which is what a resume needs


# What the CLI says when it never reached the model. The case that taught it:
# Zscaler let its private-app session expire, an ask started seconds later, and
# every TLS handshake to the gateway failed for three minutes. The CLI's own
# retries gave up and the card read "API Error: Unable to connect to API
# (UNKNOWN_CERTIFICATE_VERIFICATION_ERROR)". Nothing was wrong with the question
# or the certificates; it only needed asking again once Zscaler settled.
CONNECTION_LOST = re.compile(
    r"Unable to connect to API|CERTIFICATE|Connection dropped|Can't reach the API"
    r"|ECONNRESET|ECONNREFUSED|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|socket hang up",
    re.I,
)

# How long to give the network before each further try. A Zscaler reconnect
# settles in under a minute; one that wants the owner to sign in again does not settle
# at all, and the message afterwards says so.
RECONNECT_WAITS = (30, 90)


def connection_lost(ran: Ran) -> bool:
    """Whether a run failed only because it never reached the model.

    No tool call is the safety half: nothing was read or written, so running it
    again cannot apply anything twice.
    """
    # An answer that only mentions ECONNRESET is still an answer, so the final
    # message counts only when it is the CLI's own "API Error" line.
    if ran.calls or (ran.text and not ran.text.startswith("API Error")):
        return False
    return bool(CONNECTION_LOST.search(f"{ran.text}\n{ran.noise}"))


# What the CLI says when a reply was cut off after the run had started work: its
# own stream watchdog fired, the server failed mid-reply, or the connection
# closed. 28 Oct is the case: a prep 53 tool calls in, thinking about its patch,
# ended "API Error: Response stalled mid-stream" with nothing written.
MID_STREAM = re.compile(
    r"API Error: (Response stalled|Server error|Connection closed) mid-(stream|response)",
    re.I,
)
# How many times one run is picked back up before it is reported.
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
    """Whether a run that started work and then died can be picked back up.

    Three ways a sweep has died part-way with the work itself fine, and all
    three now carry on in the same session rather than being reported:

    - the model's reply cut off (28 Oct prep: "Response stalled mid-stream");
    - the connection reset under it (two runs ended "read ECONNRESET");
    - nothing streamed for longer than the stall window, so the watchdog here
      stopped it (22 Oct refresh at 41 calls, 7 Oct prep at 21).

    Never on the full timeout, which is the runaway guard, and never without a
    session id, since then there is nothing to resume. A first run that made no
    call has done nothing worth keeping, and the retries below start it again;
    a resumed one has, whatever it managed this time.
    """
    if not ran.session or not (ran.calls or resumed):
        return False
    if ran.code is None:
        return ran.stalled
    if ran.code == 0:
        return False
    # The CLI's own error is its last line; the text before it is narration.
    lines = [ln for ln in f"{ran.text}\n{ran.noise}".splitlines() if ln.strip()]
    tail = "\n".join(lines[-3:])
    return bool(MID_STREAM.search(tail) or CONNECTION_LOST.search(tail))


# What the CLI says when the gateway turned the model key down, as opposed to
# never reaching it. The 4 Nov prep is the case: thirty calls in, "Failed to
# authenticate. API Error: 403 Forbidden", reported as a plain stop with no Log
# in button, when all it needed was the key fetched again and the same session
# carried on.
KEY_REFUSED = agent.KEY_REFUSED_RE
# How many times one run fetches the key again before it is reported. Once is
# enough to tell a stale key from one 1Password itself no longer has right.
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


def run_stream(cmd: list[str], payload: str, timeout: int, fh=None, key: str = "sweep",
               kind: agent.Kind | None = None) -> Ran:
    """One agent run, reported as it goes."""
    runner = kind or agent.KINDS[0]
    began = time.monotonic()
    set_live(key, start=True)
    # The CLI takes some seconds to come up before it says anything, and a blank
    # progress line in that gap reads as a hang.
    set_live(key, last="Starting the agent")
    # The prompt goes in on stdin rather than as an argument. A refresh prompt is
    # 30KB and a prep prompt 25KB, which is a large fraction of the shell's
    # argument limit and pointless to spend when the CLI reads stdin.
    proc = subprocess.Popen(
        cmd + runner.stream,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=runner.env(),
    )
    with cancel_lock:
        procs[key] = proc
    # Written and closed before the reader starts, so the agent sees end-of-input
    # and begins. A CLI still waiting on stdin never emits, which the stall check
    # would then report as a lapsed session.
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        pass
    said: list[str] = []
    noise: list[str] = []
    calls: list[str] = []
    beat = [began]   # last time the agent emitted anything; read_events bumps it
    thinking = [False]  # a model request is in flight; read_events keeps it
    session: list[str] = []
    reader = threading.Thread(
        target=read_events,
        args=(proc.stdout, said, noise, calls, began, beat, fh, runner, thinking, key,
              session),
        daemon=True,
    )
    reader.start()
    # Poll rather than one long wait, so a dead session (no output at all) is
    # caught after STALL_SECS instead of at the full timeout. A run that is
    # working keeps bumping beat; one that launched into nothing never does.
    code: int | None = None
    stalled = False
    while True:
        try:
            code = proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            # Before the first word, the grace period applies: a cold start on
            # this gateway has taken over two minutes to its first token, and
            # killing a run that was only still connecting is the worse error.
            # With a model request open, the model's window; otherwise the
            # tools', which are fast when they are alive at all.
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
    return Ran("".join(said).strip(), "\n".join(noise), code,
               round(time.monotonic() - began), len(calls), stalled,
               session[0] if session else "")


def blockers() -> tuple[list[str], str]:
    """Everything standing between the button and a real run, in one look.

    Which CLI is answering is decided here rather than held open, because it can
    change between one press and the next: a `claude` whose MCP grants lapse
    should fall through to Cursor without the server being restarted.
    """
    return agent.blockers(agent.pick())


# The last diagnostics run, for the Settings panel. Its own state rather than
# `job`, because pressing Test connections must not look like a sweep starting:
# the Refresh button stays live throughout and the board never moves.
health: dict = {"state": "cold", "at": "", "rows": [], "note": ""}
health_lock = threading.Lock()


def run_check() -> None:
    """Every connection a sweep needs, tested the way a sweep would test it.

    Three separate questions, and one failed prep is what proved they are
    separate. All four MCP servers reported Connected while the prep died six
    minutes in, because what had failed was the model credential, which nothing
    on this page had ever checked.

    So: the credential (can a run reach a model at all), the servers (has the
    owner approved the grants), and the tools (would a run starting now actually have
    Asana and Slack in context, which is the only one that predicts a working
    sweep). `agent.tools_ready` is the expensive one and it goes last.
    """
    started = datetime.now().strftime("%H:%M")
    with health_lock:
        health.update(state="running", at=started, rows=[], note="")

    rows: list[dict] = []

    def add(name: str, ok: bool | None, said: str, fix: str = "") -> None:
        rows.append({"name": name, "ok": ok, "said": said, "fix": fix})
        with health_lock:
            health["rows"] = list(rows)

    kind = agent.pick()
    if kind is None:
        message = agent.blockers(None)[1]
        add("Agent", False, message, "Install Claude Code or remove DANDORI_AGENT.")
        with health_lock:
            health.update(state="done", note="Nothing can run.")
        return
    add("Agent", True, f"{kind.name} is installed.")

    cred = bool(kind.signed_in())
    add(
        "Model credential",
        cred,
        "Reachable." if cred else "1Password did not return a key.",
        "" if cred else "Unlock the 1Password app, then press Sign in.",
    )

    try:
        states = kind.mcp_states()
    except (OSError, subprocess.SubprocessError) as exc:
        states = {}
        add("MCP servers", None, f"Could not ask: {exc}")
    for name in ("asana", "slack", "google", "notion") + ((agent.DB,) if agent.DB else ()):
        if name not in states:
            add(name, None, "Not configured.", "Press Sign in to add and connect it.")
            continue
        state = states[name]
        add(
            name,
            state == "connected",
            {"connected": "Connected.", "needs-auth": "Needs authorising."}.get(
                state, state.title() + "."
            ),
            "" if state == "connected" else "Press Sign in in the header.",
        )

    if settings.database_mcp():
        dbc = refresh_db_state()
        add(
            "Database session",
            dbc["state"] == "ok",
            dbc["said"],
            "" if dbc["state"] == "ok" else "Press Log in to database below.",
        )

    if not cred:
        with health_lock:
            health.update(state="done", note="No credential, so the tool check was skipped.")
        return
    agent.forget_readiness()
    ready, why = agent.tools_ready(kind)
    add(
        "Tools in a real run",
        ready,
        "Asana and Slack arrive with their tools." if ready else why,
        "" if ready else "Press Sign in in the header, then test again.",
    )
    bad = [r for r in rows if r["ok"] is False]
    with health_lock:
        health.update(
            state="done",
            note="Everything a sweep needs is there."
            if not bad
            else f"{len(bad)} thing{'s' if len(bad) != 1 else ''} to fix before a sweep.",
        )


# The calendar read, for the week strip. Its own state for the same reason as
# `health`: reading the calendar is not a sweep, and the Refresh button stays
# live while it runs.
cal: dict = {"state": "idle", "said": ""}
cal_lock = threading.Lock()


def read_calendar() -> None:
    """One calendar read, its outcome kept where /api/status can report it."""
    with cal_lock:
        if cal["state"] == "running":
            return
        cal.update(state="running", said="Reading the calendar")
    try:
        got = calendar_sync.fetch()
    except Exception as exc:  # noqa: BLE001  (a thread that raises says nothing)
        got = {"error": str(exc)}
    with cal_lock:
        if got.get("error"):
            cal.update(state="failed", said=str(got["error"])[:200])
        else:
            cal.update(state="done", said=f"{got['events']} meetings")


def calendar_loop() -> None:
    """Read the calendar when it is due: hourly, and just after a work meeting.

    Never dies: a lapsed Google grant or a locked credential is one failed read,
    reported on the page, and the next due read tries again.
    """
    time.sleep(20)
    while True:
        try:
            if _credential_ready_quiet(agent.pick(), allow_fetch=False) and calendar_sync.due():
                read_calendar()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


scout_state: dict = {"state": "idle", "said": "", "at": "", "finished_ts": 0.0}
scout_lock = threading.Lock()
scout_proc: list["subprocess.Popen[str] | None"] = [None]
_bg_cancel: list[threading.Event | None] = [None]
_queued_sweep: list[str] = [""]
SCOUT_MIN_GAP_SECS = 75


def _set_scout_proc(proc: "subprocess.Popen[str] | None") -> None:
    with scout_lock:
        scout_proc[0] = proc


def preempt_scout() -> None:
    """Stop any in-flight background scout immediately so a manual Refresh or
    Write prep button starts at once without waiting or returning 409."""
    with scout_lock:
        proc = scout_proc[0]
        scout_proc[0] = None
        if scout_state["state"] == "running":
            scout_state.update(state="idle", said="")
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass
    scout.LOCK.unlink(missing_ok=True)


def preempt_background_sweep() -> None:
    """Stop both Stage 1 scout and any Stage 2 background sweep (`delta` or
    automatic daily refresh) so a manual Refresh or Update prep press starts
    immediately instead of failing with HTTP 409."""
    preempt_scout()
    ev: threading.Event | None = None
    with job_lock:
        if job["state"] == "running" and job.get("kind") == "sweep" and job.get("background"):
            ev = _bg_cancel[0]
            if ev is not None:
                ev.set()
    if ev is None:
        return
    with cancel_lock:
        proc = procs.get("sweep")
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            pass
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        with job_lock:
            still_bg = job["state"] == "running" and bool(job.get("background"))
        if not still_bg and not LOCK.exists():
            break
        with cancel_lock:
            proc = procs.get("sweep")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        time.sleep(0.05)


_cred_fetch_lock = threading.Lock()
_last_cred_fetch_ts = 0.0
CRED_INTERACTIVE_BACKOFF_SECS = 300
CRED_TIMER_BACKOFF_SECS = 1800


def _credential_ready_quiet(
    kind: agent.Kind | None,
    allow_fetch: bool = False,
    force: bool = False,
) -> bool:
    """Check whether a model credential is available without nagging 1Password
    on a background timer.

    Reads the in-memory memo, env, `settings.json`, or macOS Login Keychain
    first (`credential_quiet()`, zero prompts). Only when none of those holds a
    key yet does it try `apiKeyHelper`, throttled on failure (immediate on
    `force`, 5m on browser tab return, 30m on background timers).
    """
    global _last_cred_fetch_ts
    if kind is None:
        return False
    if kind.credential_quiet():
        return True
    now_mono = time.monotonic()
    backoff = 0 if force else (CRED_INTERACTIVE_BACKOFF_SECS if allow_fetch else CRED_TIMER_BACKOFF_SECS)
    with _cred_fetch_lock:
        if kind.credential_quiet():
            return True
        if _last_cred_fetch_ts and (now_mono - _last_cred_fetch_ts) < backoff:
            return False
        _last_cred_fetch_ts = now_mono
    return bool(kind.credential())


def run_scout(force: bool = False, interactive: bool = False) -> None:
    """Run Stage 1 Haiku scout and launch Stage 2 delta refresh only if something moved,
    or promote directly to a Full Refresh when today's daily full sweep has not run yet."""
    if not BOARD.exists():
        return
    with job_lock:
        if job["state"] in ("running", "signing_in"):
            return
    if lock_held() or signing_in():
        return
    kind = agent.pick()
    if not _credential_ready_quiet(kind, allow_fetch=interactive, force=force):
        return
    if calendar_sync.due():
        threading.Thread(target=read_calendar, daemon=True).start()
    if scout.daily_full_refresh_due():
        scout.record_full_attempt()
        set_job("running", "Running daily full refresh…", background=True)
        threading.Thread(
            target=guarded(lambda: run_agent("refresh", background=True), "daily full refresh"),
            daemon=True,
        ).start()
        return
    with scout_lock:
        if scout_state["state"] == "running":
            return
        if not force and time.time() - float(scout_state.get("finished_ts") or 0) < SCOUT_MIN_GAP_SECS:
            return
        scout_state.update(
            state="running",
            said="Checking Asana and Slack…",
            at=datetime.now().strftime("%H:%M"),
        )
    try:
        got = scout.check(on_proc=_set_scout_proc)
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}

    now_hm = datetime.now().strftime("%H:%M")
    with scout_lock:
        if scout_state["state"] == "idle":
            # Preempted by a manual Refresh or Prep while running.
            return
        if got.get("error"):
            scout_state.update(state="failed", said=str(got["error"])[:160], at=now_hm, finished_ts=time.time())
            return
        if not got.get("changed"):
            scout_state.update(state="done", said="Up to date", at=now_hm, finished_ts=time.time())
            with job_lock:
                if job["state"] == "idle" or (
                    job["state"] in ("done", "failed") and job.get("job") == "delta"
                ):
                    job.update(state="idle", message=last_refreshed() or job["message"], url="")
            return
        summary = str(got.get("summary") or "changes found")
        scout_state.update(state="delta", said=summary, at=now_hm, finished_ts=time.time())

    # Something moved: start Stage 2 delta refresh if no manual sweep took the lock meanwhile.
    with job_lock:
        if job["state"] == "running" and job.get("kind") == "sweep":
            return
    if lock_held() or signing_in():
        return
    set_job("running", f"Updating what moved ({summary})", background=True)
    threading.Thread(
        target=guarded(lambda: run_agent("delta", background=True), "delta refresh"),
        daemon=True,
    ).start()


def scout_loop() -> None:
    """Run the Stage 1 scout every `auto_sweep_mins()` during weekday working hours."""
    time.sleep(45)
    while True:
        try:
            if scout.due():
                run_scout(force=False, interactive=False)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


GRANTS_EVERY_SECS = 600
HUB_MCP_BASE = "https://hub.ai.ktl.net/mcp"

db_state: dict = {"configured": False, "state": "idle", "said": "", "at": ""}
db_lock = threading.Lock()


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
    # Re-verify first: if Cloudfarer is already valid, report Connected at once
    # rather than holding the popover on "Approve Okta login" for 3 minutes.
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


_activity_cache: dict = {"sig": None, "runs": []}
ACTIVITY_START_RE = re.compile(r"^=== (\d\d:\d\d):\d\d (refresh|delta|prep) on ")
ACTIVITY_END_RE = re.compile(r"^=== (refresh|delta|prep) ended after (\d+)s, (\d+) tool calls, exit (\d+)")


def recent_activity(limit: int = 5) -> list[dict]:
    """Extract the last `limit` completed runs from recent log files, cached by mtime."""
    logs_dir = settings.LOGS_DIR
    if not logs_dir.exists():
        return []
    files = sorted(
        (
            p for p in logs_dir.glob("*.log")
            if p.name.startswith(("delta-20", "refresh-20", "prep-20"))
        ),
        key=lambda p: p.name[-14:],
        reverse=True,
    )[:6]
    sig = []
    for p in files:
        try:
            st = p.stat()
            sig.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    sig_t = tuple(sig)
    if _activity_cache["sig"] == sig_t:
        return list(_activity_cache["runs"][:limit])

    runs: list[dict] = []
    today_iso = settings.now().date().isoformat()
    for p in files:
        day_m = re.search(r"(\d{4}-\d{2}-\d{2})", p.name)
        day_str = day_m.group(1) if day_m else ""
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cur: dict | None = None
        body_lines: list[str] = []
        for raw_ln in text.splitlines():
            m_start = ACTIVITY_START_RE.match(raw_ln)
            if m_start:
                cur = {"hm": m_start.group(1), "kind": m_start.group(2), "day": day_str}
                body_lines = []
                continue
            if cur is None:
                continue
            m_end = ACTIVITY_END_RE.match(raw_ln)
            if m_end:
                if m_end.group(4) == "0":
                    bullets = []
                    lead = ""
                    for bl in body_lines:
                        s = bl.strip()
                        if not s or s.startswith(("[claude-code:", "`./core/check.py`", "check.py ")):
                            continue
                        if "check.py" in s and ("nothing broken" in s.lower() or "passes" in s.lower()):
                            continue
                        clean_s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
                        clean_s = re.sub(r"`([^`]+)`", r"\1", clean_s)
                        if clean_s.startswith(("- ", "* ")):
                            bullets.append(clean_s[2:].strip()[:160])
                        elif not lead and not clean_s.endswith(":"):
                            lead = clean_s[:160]
                    label_map = {"delta": "Delta", "refresh": "Refresh", "prep": "Prep"}
                    when_lbl = cur["hm"] if day_str == today_iso else f"{day_str[5:]} {cur['hm']}"
                    runs.append({
                        "sort_key": f"{day_str} {cur['hm']}",
                        "when": when_lbl,
                        "kind": label_map.get(cur["kind"], cur["kind"].title()),
                        "took": int(m_end.group(2)),
                        "calls": int(m_end.group(3)),
                        "lead": lead,
                        "bullets": bullets[:3],
                    })
                cur = None
                body_lines = []
                continue
            if not raw_ln.startswith("  ["):
                body_lines.append(raw_ln)

    runs.sort(key=lambda r: r["sort_key"], reverse=True)
    for r in runs:
        r.pop("sort_key", None)
    _activity_cache.update(sig=sig_t, runs=runs[:10])
    return list(runs[:limit])


def watch_grants() -> None:
    """Put Sign in on the page as soon as Asana or Slack lapses, and keep the
    database session badge current."""
    time.sleep(8)
    try:
        refresh_db_state()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(22)
    while True:
        try:
            refresh_db_state()
            if doctor.check_network().get("status") != "ok":
                time.sleep(GRANTS_EVERY_SECS)
                continue
            kind = agent.pick()
            if kind is not None and kind.credential_quiet():
                with job_lock:
                    quiet = job["state"] in ("idle", "needs_login") and not login_lock.locked()
                with cancel_lock:
                    quiet = quiet and "sweep" not in procs
                states = kind.mcp_states() if quiet else {}
                lapsed = [n for n in agent.NEEDED_MCPS if states.get(n) == "needs-auth"]
                with job_lock:
                    if job["state"] == "idle" and lapsed:
                        agent.forget_readiness()
                        job.update(state="needs_login", url="", kind="sweep",
                                   at=datetime.now().strftime("%H:%M"),
                                   message=f"{agent.human(lapsed)} "
                                           f"{'needs' if len(lapsed) == 1 else 'need'} "
                                           "signing in again." + login_hint(lapsed))
                    elif (job["state"] == "needs_login" and states
                          and all(states.get(n) == "connected" for n in agent.NEEDED_MCPS)):
                        job.update(state="idle", message=last_refreshed(), url="")
        except Exception:  # noqa: BLE001
            pass
        time.sleep(GRANTS_EVERY_SECS)


def connect_one(kind: agent.Kind, args: list[str], label: str, done) -> bool:
    """Run one auth command, show the link it prints, wait for it to land.

    Driving Terminal through AppleScript needs an automation permission this
    process does not have, so the command runs as a child here and the page
    shows the link. The owner approves it in the browser and this notices.

    It runs on a pseudo-terminal. `claude mcp login` refuses a stdin that is not
    a terminal ("authentication can't be completed here") and exits before it
    prints a link, which is how on 26 Oct Log in said "printed no link" for
    Slack and gave up. On a terminal it also opens the browser itself.
    """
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
        login_say("needs_login", f"could not start {label}: {exc}")
        return False
    finally:
        os.close(slave)

    login_say("signing_in", f"Starting {label}")
    said: list[str] = []

    def read() -> None:
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:      # EIO once the child has gone
                return
            if not chunk:
                return
            said.append(chunk.decode("utf-8", "replace"))

    threading.Thread(target=read, daemon=True).start()

    try:
        url, deadline = "", time.time() + 18
        while time.time() < deadline and not url and proc.poll() is None:
            # The link arrives as an OSC 8 hyperlink, so escapes are stripped
            # from the whole output rather than line by line. Never call `done()`
            # inside this tight loop: spawning `claude mcp list` every 0.5s
            # wedges on a 90s timeout while `claude mcp login` is starting.
            found = URL_IN.search(ANSI.sub("", "".join(said)))
            if found:
                url = found.group(0).rstrip('.,")')
            else:
                time.sleep(0.5)

        if not url and proc.poll() is not None:
            if done():
                return True
            last = [ln.strip() for ln in ANSI.sub("", "".join(said)).splitlines() if ln.strip()]
            login_say("needs_login",
                      f"{label} stopped: {(last[-1] if last else 'no output')[:200]}. "
                      "Check Zscaler is connected, then press Sign in again.")
            return False

        login_say(
            "signing_in",
            f"Approve {label} in your browser, then come back here." if url else
            f"Check your browser to approve {label}, then come back here.",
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
        # A login left waiting holds its callback port, and the next attempt
        # from a Terminal then times out on it.
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        try:
            os.close(master)
        except OSError:
            pass


def login_hint(left: list[str]) -> str:
    """What to press next, for a blocker the Log in button can actually clear.

    Log in walks MCP grants. A locked 1Password vault is not one, so telling
    the owner to "approve each one" after a credential failure sent them to a
    button that walked a grant nobody needed and then said "Connected". For the
    credential, Log in is only a retry of the vault, so it says that.
    """
    if "account" in left:
        return " Then press Log in to fetch it again."
    if set(left) <= set(agent.NEEDED_MCPS) | {"tools"}:
        return " Press Log in and approve each one."
    return ""


# Held for the whole of a sign-in walk. A second press of Log in while one is
# out used to start a second walk, and a sweep started mid-walk had its
# "running" overwritten by the walk's closing "Connected", so the page showed
# an idle desk over a live prep and Refresh answered 409 to nobody.
login_lock = threading.Lock()


def signing_in() -> bool:
    with job_lock:
        return job["state"] == "signing_in"


def login_say(state: str, message: str, url: str = "") -> None:
    """The header line from a sign-in walk, unless a sweep is live under it.

    A walk outlasts the press that started it by minutes, and its last word
    landing over a prep that had begun meanwhile is what left the page idle
    over a running sweep.
    """
    with cancel_lock:
        if "sweep" in procs:
            return
    with job_lock:
        if job["state"] == "running" and job.get("kind") == "sweep":
            return
    set_job(state, message, url)


def start_login(fresh_key: bool = False) -> None:
    """Walk everything that needs authorising, one browser approval at a time.

    The account sign-in is only half of it. Asana and Slack are separate grants,
    and a refresh without them reads nothing at all.

    A server nobody has configured cannot be logged in to, so that case is sent
    to `setup-mcp.sh` rather than attempted: `claude mcp login asana` on a
    machine with no Asana server would fail in a way that reads like a lapsed
    grant when it is really a missing one.

    Only the servers a run may call are walked. `claude mcp list` reports every
    server in the user's config, and a Glean grant this desk never uses held the
    page on "Approve Glean_Default" for minutes.

    Every phase says what it is doing as state `signing_in`, which the page
    shows as progress rather than as the red error it was pressed to fix.

    `fresh_key` is the Log in button: the owner pressing it is the one time the
    remembered model key is not to be trusted, because a refused key is the
    other thing it is pressed to fix.
    """
    if not login_lock.acquire(blocking=False):
        return
    try:
        _walk_logins(fresh_key)
    finally:
        login_lock.release()


def _ensure_mcp_servers_added(kind: agent.Kind, missing_names: list[str]) -> None:
    """Automatically register missing AI Hub or replica MCP servers so the Sign in
    button never requires opening Terminal to run `setup-mcp.sh`."""
    env = kind._base_env()
    for name in missing_names:
        if name in ("asana", "slack", "google", "notion"):
            subprocess.run(
                [kind.binary, "mcp", "add", "--transport", "http", "--scope", "user", name, f"{HUB_MCP_BASE}/{name}"],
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
                args, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=20, check=False, env=env,
            )


def _walk_logins(fresh_key: bool = False) -> None:
    global _last_cred_fetch_ts
    _last_cred_fetch_ts = 0.0
    kind = agent.pick()
    if kind is None:
        login_say("needs_login", agent.blockers(None)[1])
        return
    login_say("signing_in", "Fetching the model credential. 1Password may ask for Touch ID.")
    if not kind.wait_for_credential(say=lambda m: login_say("signing_in", m),
                                    fresh=fresh_key):
        # The credential comes from apiKeyHelper, not a browser flow, so there
        # is no link this could open.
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
        login_say("needs_login",
                  f"{names} {'is' if len(still_absent) == 1 else 'are'} not enabled on your AI Hub yet. "
                  "Turn them on at hub.ai.ktl.net, then press Sign in.")
        return
    for name, state in states.items():
        if state != "needs-auth" or name not in wanted:
            continue
        connect_one(
            kind,
            kind.login_args(name),
            f"the {name.title()} connection",
            lambda n=name: kind.mcp_states().get(n) == "connected",
        )
    # A grant has just changed, so any remembered readiness answer is about the
    # world before the login. Ask again from scratch, or the page reports the
    # problem the owner has this second finished fixing.
    agent.forget_readiness()
    login_say("signing_in", "Checking that a run would have Asana and Slack")
    left, message = blockers()
    if left:
        login_say("needs_login", message)
    else:
        login_say("idle", last_refreshed() or "Signed in and connected.")


LOCK = settings.STATE_DIR / "refresh.lock"


# A lock older than the longest job could ever run is stale by definition: the
# holder crashed, or the server was killed mid-ask and restarted. Age is the only
# honest test for an ask, which writes the server's own pid into the lock, so the
# pid stays alive long after the ask that wrote it has gone and the pid check
# alone would wedge the board for the life of the server.
MAX_LOCK_AGE_SECS = PREP_TIMEOUT_SECS + 120


def lock_held() -> bool:
    """True when a refresh, prep or ask is genuinely running, here or in a terminal."""
    if not LOCK.exists():
        return False
    try:
        if time.time() - LOCK.stat().st_mtime > MAX_LOCK_AGE_SECS:
            LOCK.unlink(missing_ok=True)  # stale: older than any job could run
            return False
        pid = int(LOCK.read_text().split()[0])
        os.kill(pid, 0)
    except (ValueError, IndexError, OSError):
        LOCK.unlink(missing_ok=True)  # stale: whoever held it is gone
        return False
    return True


JOBS = {
    # endpoint name -> prompt, what the page says while it runs
    "refresh": ("core/prompts/refresh.md", "Reading every open ticket and the threads behind them"),
    "delta": ("core/prompts/refresh.md", "Updating only what moved"),
    "prep": ("core/prompts/prep.md", "Sweeping everything, then writing your script"),
}

DELTA_PROMPT_TAIL = (
    "\n\n---\n\n"
    "## Delta refresh\n\n"
    "Stage 1 (`./core/scout.py`) has just checked every Asana and Slack source and "
    "saved only what moved to `{delta_rel}`. Follow **Delta mode** in the prompt above:\n"
    "1. Turn 1: Run `./core/digest.py --delta` once (never plain `./core/digest.py` or `--full`).\n"
    "2. Turn 2: Fetch ONLY what `TO FETCH IN ONE PARALLEL TURN` lists. Do NOT re-run the "
    "Asana census, Slack thread reads, or Slack searches already printed in `DELTA FINDINGS`.\n"
    "3. Write `tmp/patch.json` with `\"swept\": true`, apply with `./core/apply.py tmp/patch.json`, "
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
    "or Slack searches already checked by Stage 1.\n"
    "3. Perform full board-wide hygiene across all open tickets (fix every `OUT OF DATE` audit "
    "finding, clean stale `where_it_stands` / `build.waiting_on` prose, retire resolved `news`, "
    "sync milestone phases/tickets, write today's `brief` if missing), write `tmp/patch.json` "
    "with `\"swept\": true`, apply with `./core/apply.py tmp/patch.json`, and run `./core/check.py`.\n"
)

# A prep pressed this soon after a sweep, or after a scout found nothing, does
# not sweep again. The background scout runs every `auto_sweep_mins()`, so half
# an hour is a board that something has verified current within two scouts.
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
    "3. Fold what moved into the patch the way half one says, end it with "
    "`\"swept\": true`, then write the script in the same patch.\n"
)


def _age_mins(stamp: str) -> float | None:
    dt = scout._parse_iso(stamp)
    if dt is None:
        return None
    return (settings.now() - dt).total_seconds() / 60


def notes_waiting(b: dict) -> list[str]:
    """Meeting notes a sweep still has to fold in, as names for the log.

    The standup once its call has ended, every Gemini doc no record cites, and
    any room whose notes only Notion has. A prep that skips half one while one
    of these is waiting writes a script that misses the meeting.
    """
    out = []
    st = calendar_sync.standup_notes(b)
    if st and st.get("ready"):
        out.append(st.get("title") or "the standup")
    taken = {d["url"] for d in (st or {}).get("docs") or []}
    out += [e["title"] for e in calendar_sync.unread_notes(b)
            if not {n["url"] for n in e.get("notes") or []} & taken]
    out += [r["name"] for r in calendar_sync.unfolded_room_notes(b)]
    return out


def prep_plan(say: Callable[[str], None]) -> str:
    """How much of a sweep this prep needs, decided here rather than by the model.

    A full sweep only when none has run today (`scout.daily_full_refresh_due`).
    Otherwise, when the board was swept or verified clean within
    `PREP_FRESH_MINS` and no meeting notes are waiting, none at all. Otherwise
    the Stage 1 scout runs first, which is a minute of Haiku rather than five of
    the prep model: nothing moved means no sweep, and something moved means the
    prep folds in only that. Returns the note to append to the prompt, or ""
    to leave the prompt's own rules in charge (the scout could not run).
    """
    if scout.daily_full_refresh_due():
        return ""
    b = board.load()
    seen = scout.load_seen()
    ages = [a for a in (_age_mins(b.get("checked_at") or ""),
                        _age_mins(seen.get("verified_clean_at") or "")) if a is not None]
    age = min(ages) if ages else None
    waiting = notes_waiting(b)
    if age is not None and age <= PREP_FRESH_MINS and not waiting:
        return PREP_CURRENT_TAIL.format(
            why=f"The board was last swept or verified clean {int(age)} minutes ago.")
    since = str(b.get("checked_at") or "")[11:16] or "the last sweep"
    say(f"Checking what moved since {since}")
    try:
        got = scout.check(on_proc=_set_scout_proc)
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}
    finally:
        _set_scout_proc(None)
    if got.get("error"):
        return ""
    if not got.get("changed"):
        return PREP_CURRENT_TAIL.format(
            why="Stage 1 (`./core/scout.py`) has just checked every Asana and Slack source "
                "and found nothing new since the last sweep.")
    return PREP_DELTA_TAIL.format(summary=str(got.get("summary") or "changes"),
                                  delta_rel=settings.client_rel(scout.DELTA))


def refresh_plan(say: Callable[[str], None]) -> str:
    """Run Stage 1 Haiku scout before Full Refresh so Stage 2 never repeats ~60 polling calls.

    Always writes `tmp/delta.json` (even when zero external changes moved) so Stage 2 runs
    `./core/digest.py --scouted` and still performs full board-wide hygiene across every open
    ticket. Returns `""` on scout failure so Full Refresh gracefully falls back to a classic sweep.
    """
    b = board.load()
    since = str(b.get("checked_at") or "")[11:16] or "the last sweep"
    say(f"Scouting Asana and Slack since {since}")
    try:
        got = scout.check(on_proc=_set_scout_proc, always_write_delta=True)
    except Exception as exc:  # noqa: BLE001
        got = {"error": str(exc)}
    finally:
        _set_scout_proc(None)
    if got.get("error"):
        return ""
    summary = str(got.get("summary") or "zero external changes") if got.get("changed") else "zero external changes"
    return REFRESH_SCOUTED_TAIL.format(summary=summary, delta_rel=settings.client_rel(scout.DELTA))


ASK_TIMEOUT_SECS = 420


def ask_model() -> str:
    """Which model answers a question from a card.

    Opus 5.5, like every other run here. A question and a change arrive through
    the same box and half of what comes out of it is read by the client, so the
    answer is worth the wait.

    The wait divides in two, and the logs say where: an ask that only answers
    comes back in 11 to 34 seconds, and one that rewrites a draft takes 100 to
    200 with six to nine tool calls. Session startup is the floor of the first
    number, so it is a tenth of a rewrite rather than most of it, and the rest is
    the client-language text itself. A long draft can be 4.5KB across
    `body_ruby` and `body_en`, and asking for a simpler version means emitting all of it again.
    No model choice shortens that, which is why the lever worth pulling is in
    `prompts/ask.md`: edit the board by item number in one step, and never rebuild
    pages that a page load redraws anyway.

    `config.json` under `ask` pins one when speed matters more than the wording,
    and `DANDORI_ASK_MODEL` does it for a single question.
    """
    return agent.model_for("ask")


def ask_model_ids() -> set[str]:
    """What the picker may send. Anything else is ignored rather than passed to the
    CLI, so a stale page or a typed request can never name a model nobody chose."""
    return {m for m, _, _ in agent.ask_models()}


def load_asks() -> list[dict]:
    """Every question asked from a card, and what came back.

    Kept beside the board rather than in it. The board is the work; this is the
    conversation about the work, and an agent rewriting the board should never
    be able to lose it.
    """
    if not ASKS.exists():
        return []
    try:
        return json.loads(ASKS.read_text(encoding="utf-8")).get("asks", [])
    except (ValueError, OSError):
        return []


def save_ask(row: dict) -> None:
    """Write one question, or the answer that arrives minutes later."""
    with asks_lock:
        rows = [r for r in load_asks() if r.get("id") != row.get("id")]
        rows.append(row)
        io_util.ensure_private_dir(ASKS.parent)
        io_util.atomic_write_text(
            ASKS,
            json.dumps({"asks": rows[-200:]}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )


def forget_ask(ident: str) -> int:
    """Throw one exchange away, and anything asked off the back of it.

    The record is the owner's. A question they regret asking, or an answer that turned out
    to be about the wrong job, should not sit on the card forever, and a
    follow-up has no meaning once the thing it followed is gone.
    """
    with asks_lock:
        rows = load_asks()
        doomed = {ident}
        # A follow-up to a follow-up is possible, so keep pulling until nothing
        # new falls in.
        while True:
            more = {
                r.get("id") for r in rows if r.get("parent") in doomed and r.get("id")
            } - doomed
            if not more:
                break
            doomed |= more
        left = [r for r in rows if r.get("id") not in doomed]
        if len(left) == len(rows):
            return 0
        io_util.ensure_private_dir(ASKS.parent)
        io_util.atomic_write_text(
            ASKS,
            json.dumps({"asks": left}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        return len(rows) - len(left)


def clear_asks(ref: str = "") -> int:
    """Throw away one conversation, or every one when `ref` is empty.

    The panel's Clear. A question still queued or running stays, because its
    answer is on its way back to that row and would only land as an orphan.
    """
    with asks_lock:
        rows = load_asks()
        left = [
            r for r in rows
            if (ref and r.get("ref") != ref)
            or r.get("state") in ("queued", "running")
        ]
        if len(left) == len(rows):
            return 0
        io_util.ensure_private_dir(ASKS.parent)
        io_util.atomic_write_text(
            ASKS,
            json.dumps({"asks": left}, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        return len(rows) - len(left)


prefs_lock = threading.Lock()
PREF_KEY = re.compile(r"(desk|fold)-[\w@.:-]{1,80}")


def save_prefs(changes: dict) -> int:
    """Fold a batch of pref changes into state/prefs.json. None deletes one."""
    with prefs_lock:
        now_set = render.prefs()
        n = 0
        for k, v in changes.items():
            if not PREF_KEY.fullmatch(str(k)):
                continue
            if v is None:
                now_set.pop(k, None)
            else:
                now_set[str(k)] = str(v)[:200]
            n += 1
        # A fold is remembered by name, and names come and go with the board, so
        # the oldest go first once there are more than anyone could have opened.
        folds = [k for k in now_set if k.startswith("fold-")]
        for k in folds[:-400]:
            now_set.pop(k, None)
        io_util.ensure_private_dir(render.PREFS.parent)
        io_util.atomic_write_text(
            render.PREFS,
            json.dumps(now_set, ensure_ascii=False, indent=1) + "\n",
            mode=0o600,
        )
        return n


# What the status button on a job may do. The same moves tick.py already has, and
# nothing that takes free text other than a note and a name.
TICKS = {
    "done": lambda n, who, note: [n] + (["-n", note] if note else []),
    "sent": lambda n, who, note: [n, "--sent"] + (["-n", note] if note else []),
    "dropped": lambda n, who, note: [n, "--dropped"] + (["-n", note] if note else []),
    "waiting": lambda n, who, note: [n, "-w", who] + (["-n", note] if note else []),
    "mine": lambda n, who, note: [n, "--mine"],
    "undo": lambda n, who, note: [n, "--undo"],
    # One draft posted, from the bar under it. The draft's number is added
    # below. `who` is only there when the owner picked someone; otherwise tick.py reads
    # who answers off the drafts.
    "posted": lambda n, who, note: [n] + (["-w", who] if who else []),
    # One line of the job's own checklist ticked, or unticked with `off`. The
    # step's number is added below. The job itself does not move.
    "step": lambda n, who, note: [n],
}


def tick_from_page(body: dict) -> tuple[int, dict]:
    """The status button: move one job from the page, the way ./tick.py does.

    The owner presses it themselves, on the job they mean, so this is them saying
    it is done rather than an agent inferring it. Undo puts back exactly what was
    there before, from the copy keep.py took, rather than guessing.
    """
    n = str(body.get("n", "")).strip()
    verb = str(body.get("verb", "done"))
    who = str(body.get("who", "")).strip()[:80]
    note = str(body.get("note", "")).strip()[:300]
    if not n.isdigit():
        return 400, {"error": "say which job and what happened to it"}
    # The page's buttons come from static/ on every load, but this file only on
    # a restart, so a move it does not know is almost always a stale server.
    if verb not in TICKS:
        return 400, {"error": f"this desk server does not know '{verb}' yet; restart it "
                     "(launchctl kickstart -k gui/$UID/com.DANDORI.serve)"}
    if verb == "waiting" and not who:
        return 400, {"error": "say who it is with"}
    k = str(body.get("draft", "")).strip()
    if verb == "posted" and not k.isdigit():
        return 400, {"error": "say which draft went"}
    step = str(body.get("step", "")).strip()
    if verb == "step" and not step.isdigit():
        return 400, {"error": "say which step"}
    _, item = board.by_id(board.load(), n)
    if item is None:
        return 404, {"error": f"there is no job {n}"}
    if verb == "undo" and body.get("before"):
        return undo_tick(n, body["before"])
    before = {k: item.get(k) for k in TICK_FIELDS if k in item}
    args = TICKS[verb](n, who, note)
    if verb == "posted":
        # "Nothing comes back" from the bar's menu closes it as sent instead.
        args += ["--draft", k] + (["--sent"] if body.get("close") else [])
    if verb == "step":
        args += ["--step", step] + (["--undo"] if body.get("off") else [])
    done = subprocess.run(
        [sys.executable, str(settings.CORE / "tick.py"), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    if done.returncode:
        return 500, {"error": (done.stderr or done.stdout).strip()[-300:] or "tick.py failed"}
    said = {
        "done": f"{n} done", "sent": f"{n} sent", "dropped": f"{n} dropped",
        "waiting": f"{n} is with {who}", "mine": f"{n} is yours again",
        "undo": f"{n} is back with you",
        "step": f"Step {step} on {n} {'back to do' if body.get('off') else 'done'}",
    }.get(verb) or posted_said(n)
    reply = {"said": said, "before": before, **drawn()}
    if verb == "step":
        _, after_item = board.by_id(board.load(), n)
        if render.item_state(after_item or {})["closed"] and before.get("state", "todo") == "todo":
            reply["closed"] = True
            reply["said"] = f"All steps done. {n} closed"
    if verb == "posted":
        # The step that said to post it ticks with it. The page paints it, since
        # it does not reload to show its own move.
        reply["steps"] = ticked_steps(n, before.get("steps_done"))
        if settings.auto_asana_status():
            threading.Thread(target=sync_owned_asana_bg, daemon=True).start()
    return 200, reply


def sync_owned_asana_bg() -> None:
    """Sync Asana Status on any owned ticket whose Status fell behind."""
    if not settings.auto_asana_status():
        return
    try:
        moved = asana_status.sync_owned_statuses()
        if moved:
            subprocess.run(
                [sys.executable, str(settings.CORE / "tick.py"), "--rebuild"],
                cwd=ROOT, capture_output=True, timeout=60,
            )
    except Exception:  # noqa: BLE001
        pass


def ticked_steps(n: str, had) -> list[int]:
    """Which of job `n`'s steps are done now that were not in `had`, 1-based."""
    _, item = board.by_id(board.load(), n)
    had = had if isinstance(had, dict) else {}
    now = (item or {}).get("steps_done")
    now = now if isinstance(now, dict) else {}
    steps = [s for s in (item or {}).get("steps") or [] if isinstance(s, str)]
    return [k for k, text in enumerate(steps, 1) if text in now and text not in had]


def drawn() -> dict:
    """The stamps the board now has, for a page that has just moved it itself.

    The page already shows the move, so it takes these as what it was drawn
    from and does not reload to show the same thing again. A reload after every
    press was the flash that made the status look like it broke the page.
    """
    return {"stamp": render.stamp(), "board": render.stamp(False)}


def posted_said(n: str) -> str:
    """The toast after a Posted it press: where the job went, read back off the board."""
    _, item = board.by_id(board.load(), n)
    st = render.item_state(item or {})
    if st["state"] == "waiting":
        return f"Posted. {n} is waiting on {st['who'] or 'them'}"
    if st["closed"]:
        return f"Posted. {n} is closed"
    left = sum(1 for d in board.drafts(item or {}) if board.unsent(d))
    return f"Posted. {left} more to send on {n}"


# The fields a tick moves, so Undo can put exactly these back.
TICK_FIELDS = ("state", "state_at", "state_note", "waits_on", "hold", "closed_at",
               "sent_by_you", "draft", "drafts", "steps_done")


def undo_tick(n: str, before: dict) -> tuple[int, dict]:
    """Put a job back the way it was a moment ago, and say so in its history."""
    if not isinstance(before, dict):
        return 400, {"error": "nothing to put back"}
    b = board.load()
    _, item = board.by_id(b, n)
    if item is None:
        return 404, {"error": f"there is no job {n}"}
    for k in TICK_FIELDS:
        if k in before and before[k] is not None:
            item[k] = before[k]
        else:
            item.pop(k, None)
    if item.get("state") not in board.OPEN_STATES + board.CLOSED_STATES:
        item["state"] = "todo"
    item.setdefault("history", []).append(
        {"at": board.now(), "state": item.get("state", "todo"), "note": "undone from the page"}
    )
    keep.keep("undo")
    try:
        board.save(b)
    except ValueError as exc:
        return 409, {"error": str(exc)[:300]}
    # desk.md too, which a chat reads; the page itself redraws on its own.
    subprocess.run([sys.executable, str(settings.CORE / "tick.py"), "--rebuild"], cwd=ROOT,
                   capture_output=True, timeout=60)
    return 200, {"said": f"{n} put back", **drawn()}


def act_on(body: dict) -> tuple[int, dict]:
    """Make the move an answer proposed, now that the owner has pressed it.

    Only a move the answer actually wrote, on a job that card is about, in one
    of the four shapes `./tick.py` already knows. The button carries the words,
    but the server reads them again from the saved answer, so nothing the page
    sends can move an item the agent did not propose for this card.
    """
    ident = str(body.get("id", ""))
    n, verb, who = str(body.get("n", "")), str(body.get("verb", "")), str(body.get("who", ""))
    row = next((r for r in load_asks() if r.get("id") == ident), None)
    if not row or row.get("state") != "answered":
        return 404, {"error": "no such answer"}
    if row.get("acted_on"):
        return 409, {"error": row["acted_on"]}
    _, moves = render.proposed(row.get("answer", ""))
    if not any((m["n"], m["verb"], m["who"]) == (n, verb, who) for m in moves):
        return 400, {"error": "that answer did not propose this"}
    ticket, item = find_subject(row.get("ref", ""))
    mine = {str(item.get("id"))} if item else {
        str(i.get("id")) for i in ticket.get("items", [])
    }
    if n not in mine:
        return 400, {"error": f"{n} is not on this card"}
    args = {
        "done": [n],
        "mine": [n, "--mine"],
        "dropped": [n, "--dropped"] + (["-n", who] if who else []),
        "waiting": [n, "-w", who],
    }[verb]
    done = subprocess.run(
        [sys.executable, str(settings.CORE / "tick.py"), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    if done.returncode:
        return 500, {"error": (done.stderr or done.stdout).strip()[-300:] or "tick.py failed"}
    said = {
        "done": f"Marked {n} done",
        "mine": f"{n} is yours again",
        "dropped": f"Dropped {n}",
        "waiting": f"{n} is with {who}",
    }[verb]
    row["acted_on"] = f"{said}, {datetime.now().strftime('%H:%M')}"
    save_ask(row)
    return 200, {"acted_on": row["acted_on"]}


def find_subject(ref: str) -> tuple[dict, dict]:
    """The ticket and item a question is about, from `item:8` or `ticket:<ref>`.

    Resolved here rather than trusted from the page, so the prompt is built from
    the board itself and a question can never be asked about something that is
    not on it. `board` is the whole desk, for the questions that are not about
    any one job: what to start on, what tomorrow needs, what the owner is missing.
    """
    board = json.loads(BOARD.read_text(encoding="utf-8"))
    if ref == "board":
        return {"ref": "board", "title_en": "the whole desk", "items": []}, {}
    kind, _, which = ref.partition(":")
    for ticket in board.get("tickets", []):
        if kind == "ticket" and str(ticket.get("ref")) == which:
            return ticket, {}
        for item in ticket.get("items", []):
            if kind == "item" and str(item.get("id")) == which:
                return ticket, item
    return {}, {}


def board_context(question: str, extra: list[str] | None = None) -> str:
    """A question about the desk itself rather than one job on it.

    "What do I start on", "what does tomorrow need from me", "what am I
    missing": answering those means seeing everything open at once, so this is
    the shape of the whole board rather than one card, and the file itself is one
    read away when the shape is not enough.
    """
    board = json.loads(BOARD.read_text(encoding="utf-8"))
    lines = ["", "---", "", "The owner is asking about the desk as a whole, not one job."]
    for s in board.get("sessions", [])[:3]:
        lines.append(
            f"Session: {s.get('kind', '')} on {s.get('date', '')} at {s.get('at', '')}"
            f", {s.get('title') or s.get('name', '')}"
            + (" (not running)" if s.get("skipped") else "")
        )
    lines.append("")
    lines.append("Every open job, by ticket:")
    shut = {"done", "dropped"}
    for t in board.get("tickets", []):
        open_items = [i for i in t.get("items", []) if i.get("state") not in shut]
        if not open_items:
            continue
        lines.append(f"  {t.get('ref', '')} ({t.get('title_en', '')}):")
        for i in open_items:
            mins = i.get("est_minutes")
            waits = (i.get("waits_on") or {}).get("who", "")
            lines.append(
                f"    {i.get('id')}. [{i.get('state', 'todo')}] {i.get('title', '')}"
                + (f" ({mins} min)" if mins else "")
                + (f", waiting on {waits}" if waits else "")
                + (f", promised to {i['committed_to']}" if i.get("committed_to") else "")
            )
    for n in board.get("news", [])[:5]:
        lines.append(f"Around the owner: {n.get('topic', '')}, {n.get('what', '')}")
    lines += [
        "",
        f"`{settings.client_rel(BOARD)}` (via `./core/digest.py`) has all of it, including the drafts and prepared work,",
        "so read it rather than answering from these titles alone.",
    ]
    lines += extra or []
    lines += [
        "",
        "The owner's question:",
        "",
        question.strip(),
        "",
    ]
    return "\n".join(lines)


def chain_to(parent: str) -> list[dict]:
    """The exchange a follow-up is a follow-up to, and whatever it came off.

    Asked from inside an answer, the question is usually one word: "why", "is
    that in the thread". Those are whole questions there and nowhere else, so
    everything above them travels with it, oldest first.
    """
    rows = {r.get("id"): r for r in load_asks()}
    chain: list[dict] = []
    seen = set()
    at = parent
    while at and at in rows and at not in seen:
        seen.add(at)
        chain.append(rows[at])
        at = rows[at].get("parent")
    return list(reversed(chain))


# How much of a conversation travels with a follow-up. The side panel makes
# twenty-exchange conversations normal, and every earlier answer whole on every
# question is a long prompt for "and the second one?". The newest few are what
# "that" can mean; the rest are named as being there.
FOLLOW_KEEP = 6


def followed(chain: list[dict]) -> list[str]:
    if not chain:
        return []
    lines = [
        "",
        "The owner is following up on this, and the last exchange is the one they mean.",
        "Oldest first:",
    ]
    if len(chain) > FOLLOW_KEEP:
        lines.append(f"  ({len(chain) - FOLLOW_KEEP} earlier exchanges in this "
                     f"conversation are left out; they are in {settings.client_rel(ASKS)}.)")
        chain = chain[-FOLLOW_KEEP:]
    for r in chain:
        lines += [f"  Q: {r.get('question', '')}", f"  A: {r.get('answer', '')}"]
    return lines


ASK_NOTE_CAP = 220
EARLIER_CAP = 360


def trim_history(hist: list | None) -> list:
    """History with its note bodies capped.

    A history note now carries the full body of a draft once it was sent, so it
    is not lost when the item comes back to todo. That is the record, but it is
    also the least likely thing a live question needs, and left whole it puts a
    4KB client-language draft into every ask about the item forever. Cap it: the fact
    stays, the essay goes to board.json.
    """
    out = []
    for h in hist or []:
        note = h.get("note", "")
        if isinstance(note, str) and len(note) > ASK_NOTE_CAP:
            note = note[:ASK_NOTE_CAP] + f" …(full text in {settings.client_rel(BOARD)})"
        out.append({**h, "note": note})
    return out


PREPARED_KEEP = ("what", "conclusion", "built_at", "unanswered", "files")
PREPARED_SUMMARISE = ("table", "findings", "notes", "sources")


def slim_prepared(prep: dict | None) -> dict | None:
    """Prepared work with the bulky evidence summarised, not spelled out.

    The prepared block is the heaviest thing an item carries: one has run to 12KB
    across its table, findings, notes and sources, and a ticket ask dumps every
    open item's block whole, so one ticket alone once shipped 25KB before the
    question. At
    ticket level the specific row or source is rarely the point, and when it is
    the agent has the item number to read it. Keep the short, load-bearing keys
    (what it is, the conclusion, the honest-gaps list, the files it produced);
    replace the long evidence with a count so the shape is still visible.
    """
    if not prep:
        return prep
    slim = {k: v for k, v in prep.items() if k in PREPARED_KEEP}
    for k in PREPARED_SUMMARISE:
        v = prep.get(k)
        if isinstance(v, list) and v:
            slim[k] = f"{len(v)} {k} (run `./core/digest.py --item <id>` for full text)"
        elif isinstance(v, dict) and v:
            rows = v.get("rows")
            n = len(rows) if isinstance(rows, list) else len(v)
            slim[k] = f"{n}-row {k} (run `./core/digest.py --item <id>` for full text)"
    return slim


def ask_item(item: dict, full: bool) -> dict:
    """One item shaped for the prompt: whole for the job the owner clicked, summarised
    for the others on the ticket beside it."""
    out = dict(item)
    if item.get("history"):
        out["history"] = trim_history(item["history"])
    if not full and item.get("prepared"):
        out["prepared"] = slim_prepared(item["prepared"])
    elif isinstance(item.get("prepared"), dict) and item["prepared"].get("earlier"):
        # What a rewrite cut is the record, not the answer: on two cards it was
        # 15KB of every ask about the job. Named, so a "what did it say before"
        # still knows where to look.
        earlier = item["prepared"]["earlier"]
        out["prepared"] = dict(item["prepared"], earlier=(
            f"{len(earlier)} earlier entries cut by past rewrites "
            f"(full text in {settings.client_rel(BOARD)} under this item id)"))
    return out


def ask_context(ref: str, question: str, parent: str = "") -> str:
    """Everything the owner can see about the job, so they do not have to type it.

    This is the whole point of asking from the card rather than from a fresh
    chat: "is that true about refinement" is a complete question when the draft
    that says it is attached to it.
    """
    ticket, item = find_subject(ref)
    chain = chain_to(parent)
    if ref == "board":
        return board_context(question, followed(chain))
    lines = [
        "",
        "---",
        "",
        f"Ticket: {ticket.get('ref', '')}, {ticket.get('title_en', '')}",
        f"Asana: {ticket.get('asana_url') or 'no ticket raised yet'}",
        f"Where it stands: {ticket.get('where_it_stands', '')}",
    ]
    if ticket.get("threads"):
        lines.append("Threads on this ticket:")
        for th in ticket["threads"]:
            lines.append(
                f"  - {th.get('label', '')} ({th.get('where', '')}): {th.get('url', '')}"
            )
    if item:
        lines += [
            "",
            f"The owner is asking about item {item.get('id')}: {item.get('title', '')}",
            "",
            "The item, verbatim from the board:",
            "```json",
            json.dumps(ask_item(item, full=True), ensure_ascii=False, indent=2),
            "```",
        ]
    else:
        # Open items in full, closed ones as a line each. A finished job's draft
        # and prepared work can be most of a ticket by weight and none of it by
        # relevance, and everything sent costs the owner time waiting for the answer.
        shut = {"done", "dropped"}
        items = ticket.get("items", [])
        live_items = [ask_item(i, full=False) for i in items if i.get("state") not in shut]
        lines += [
            "",
            "The owner is asking about the ticket as a whole. Its open items "
            "(prepared findings summarised; run `./core/digest.py --item <id>` for the full text):",
            "```json",
            json.dumps(live_items, ensure_ascii=False, indent=2),
            "```",
        ]
        closed = [i for i in items if i.get("state") in shut]
        if closed:
            lines.append("")
            lines.append("Already closed on this ticket, for context only:")
            for i in closed:
                lines.append(
                    f"  {i.get('id')}. [{i.get('state')}] {i.get('title', '')}"
                )
        # The same box sits on the speaking view, where what is on the card is
        # the words rather than the work, so the words travel with the question.
        # Without this, "rewrite what I say here" arrives with nothing to rewrite.
        if ticket.get("prep"):
            board = json.loads(BOARD.read_text(encoding="utf-8"))
            script = board.get("script") or {}
            for s in board.get("sessions", []):
                if s.get("date") == script.get("for_date"):
                    lines.append(
                        f"The script on the board is for the {s.get('kind', '')} on "
                        f"{s.get('date', '')}, {s.get('title') or s.get('name', '')}."
                    )
                    break
            lines += [
                "",
                "What the owner says about it at that session, the `prep` block verbatim:",
                "```json",
                json.dumps(ticket["prep"], ensure_ascii=False, indent=2),
                "```",
            ]
    above = {r.get("id") for r in chain}
    earlier = [
        r
        for r in load_asks()
        if r.get("ref") == ref and r.get("answer") and r.get("id") not in above
    ]
    if earlier:
        # Only the gist of what was asked before. The follow-up chain below goes
        # whole, because that is the exchange the owner is replying to; these are the
        # card's other questions, and a 2KB draft answer from last week repeated
        # in every new question is weight the model reads and the owner waits for.
        lines += ["", "Already asked about this, oldest first (answers cut short):"]
        for r in earlier[-3:]:
            a = " ".join(str(r.get("answer", "")).split())
            if len(a) > EARLIER_CAP:
                a = a[:EARLIER_CAP] + " …"
            lines += [f"  Q: {r.get('question', '')}", f"  A: {a}"]
    lines += followed(chain)

    # Optional local client account-diagnostic hook (zero proprietary SQL in core/).
    acct_pat = plugins.account_pattern()
    scan_blob = f"{question} " + (
        json.dumps({"title": item.get("title"), "where_it_stands": item.get("where_it_stands"), "steps": item.get("steps")}, ensure_ascii=False)
        if item
        else f"{ticket.get('title_en', '')} {ticket.get('where_it_stands', '')}"
    )
    accts = list(dict.fromkeys(m.group(0).upper() for m in acct_pat.finditer(scan_blob)))[:3]
    if accts:
        is_test = bool(re.search(r"\btest\b|テスト環境", question, re.I))
        diag = plugins.account_context(accts, test=is_test)
        if diag:
            lines += [
                "",
                "Automatic account diagnostic from the local client plugin (all billing layers + live code rules):",
                "",
                diag,
            ]

    if question.strip():
        lines += ["", "The owner's question:", "", question.strip(), ""]
    return "\n".join(lines)


def _cursor_is_running() -> bool:
    """Check whether Cursor (Grok Build Desktop) is already running without
    spawning `bin/cursor`, which runs `open -n` and makes a duplicate Dock icon."""
    app = ide.info()
    lock_file = ide.data_dir(app["app"]) / "code.lock"
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            pass
    try:
        res = subprocess.run(
            ["pgrep", "-f", f"{Path(app['app'] or 'Cursor.app').name}/Contents/MacOS/{app['exe']}"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_cursor_app() -> str:
    """Locate Cursor, or Grok Build Desktop as it is called since 30 Nov 2026."""
    return ide.find()


def _cursor_has_folder_open(folder: Path) -> bool:
    """True when a Cursor window has `folder` open as its workspace.

    Cursor keeps each open window's `workspaceStorage/<hash>/state.vscdb` open,
    and `workspace.json` beside it names the folder, so a file handle on that
    database is a window on that folder. Nothing else says so without asking
    for Accessibility or Screen Recording.
    """
    store = ide.data_dir() / "User/workspaceStorage"
    want = unquote(folder.resolve().as_uri()).rstrip("/")
    dbs = []
    try:
        for ws in store.glob("*/workspace.json"):
            try:
                uri = str(json.loads(ws.read_text(encoding="utf-8")).get("folder") or "")
            except (OSError, ValueError):
                continue
            if unquote(uri).rstrip("/") == want:
                dbs.append(str(ws.parent / "state.vscdb"))
    except OSError:
        return False
    if not dbs:
        return False
    try:
        res = subprocess.run(["lsof", "-t", *dbs], stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=3, check=False)
        return bool(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _cursor_open_folder(cursor_app: str, exe: str, folder: Path) -> None:
    """Open `folder` the way the app's own `cursor <folder>` command does.

    Since Cursor 3 a folder opened from the command line goes to the Agents
    window, which switches to that project, instead of the classic editor
    window, unless the owner chose to restore their last windows. That is the
    chat they use every day. A `/prompt` link landing in the classic window
    opens as an editor tab instead, which looks like a different app. `open -a`
    is the Finder route and always picks the classic window, so it is only the
    fallback for a build without its command-line script.
    """
    contents = Path(cursor_app) / "Contents"
    electron, cli = contents / "MacOS" / exe, contents / "Resources/app/out/cli.js"
    if not (electron.is_file() and cli.is_file()):
        subprocess.run(["open", "-a", cursor_app, str(folder)], timeout=5, check=False)
        return
    env = {k: v for k, v in os.environ.items()
           if k not in ("NODE_OPTIONS", "VSCODE_IPC_HOOK_CLI") and not k.startswith("ELECTRON_")}
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        subprocess.run([str(electron), str(cli), str(folder)], env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        pass  # a cold start can keep the script waiting; the window opens anyway


def _cursor_focus_folder(cursor_app: str, folder: Path, exe: str = "Cursor") -> None:
    """Bring Cursor's chat on `folder` to the front, opening a window if needed.

    A `/prompt` link lands in whichever window is focused, so without this the
    chat opens in another project. Opening the folder from the command line
    focuses the Agents window on it, or the classic window that already has
    it, rather than opening a second one. A new window has to finish loading
    before it can take the link, so wait for it to claim its storage.
    """
    was_running = _cursor_is_running()
    already = was_running and _cursor_has_folder_open(folder)
    _cursor_open_folder(cursor_app, exe, folder)
    if already:
        time.sleep(1.0)  # the Agents window switches project before it takes the link
        return
    deadline = time.time() + (15 if not was_running else 10)
    while time.time() < deadline:
        time.sleep(0.5)
        if _cursor_has_folder_open(folder):
            break
    time.sleep(1.5)  # the window's extension host starts after its storage


def _cursor_prompt_ok(text: str) -> bool:
    """Cursor refuses a `/prompt` link over 10,000 encoded characters or one
    that mentions a `.env` file, and says nothing to the page when it does."""
    return 21 + len(quote(text, safe="")) <= 10000 and not re.search(r"\.env(\b|\W)", text.lower())


def _find_claude_app() -> str:
    """Locate Claude.app (Claude Desktop) on macOS."""
    for app in (Path("/Applications/Claude.app"), Path.home() / "Applications/Claude.app"):
        if app.exists():
            return str(app)
    return ""


def _claude_links_blocked() -> bool:
    """True when device management tells Claude.app to drop `claude://` links.

    Kandji and friends can set `disableDeepLinkRegistration` in
    `com.anthropic.claudefordesktop`. Claude.app then logs "dropping deep link"
    and does nothing, so `open claude://...` succeeds and nothing opens. Reading
    the managed plist is the only way to know beforehand.
    """
    import plistlib

    user = os.environ.get("USER") or Path.home().name
    managed = Path("/Library/Managed Preferences")
    for plist in (managed / user / "com.anthropic.claudefordesktop.plist",
                  managed / "com.anthropic.claudefordesktop.plist"):
        try:
            value = plistlib.loads(plist.read_bytes()).get("disableDeepLinkRegistration")
        except (OSError, ValueError, AttributeError):
            continue
        if value is True or str(value).strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _find_cli(name: str, *extra: Path) -> str:
    """A CLI on PATH, also where launchd's short PATH would not find it: the
    usual install spots, then the owner's login shell (npm and nvm installs)."""
    found = shutil.which(name)
    if found:
        return found
    for cand in (*extra, Path.home() / ".local/bin" / name, Path("/opt/homebrew/bin") / name,
                 Path("/usr/local/bin") / name):
        if cand.exists():
            return str(cand)
    try:
        out = subprocess.run(["/bin/zsh", "-lc", f"command -v {shlex.quote(name)}"], capture_output=True,
                             text=True, timeout=4, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return out if out.startswith("/") else ""


def _find_claude_cli() -> str:
    return _find_cli("claude")


def _to_clipboard(text: str) -> bool:
    """Copy on the server side: the page's own clipboard write can lapse while
    it waits for this request, and then nothing is copied."""
    try:
        return subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _launch_in_terminal(tag: str, argv: list, prompt_text: str) -> None:
    """Start an attended agent in Terminal, in this folder, with the prompt as
    its first message: `argv` then the prompt as the last argument.

    The prompt goes through a file rather than the script so no quoting can
    break it. `DANDORI_PROMPT_SENT` tells `handoff_hook.py` that this session
    already has its prompt, so the hook does not hand it the same one twice.
    """
    io_util.ensure_private_dir(settings.TMP_DIR)
    p_file = settings.TMP_DIR / f"{tag}-launch-prompt.txt"
    io_util.atomic_write_text(p_file, prompt_text, mode=0o600)
    cmd_script = settings.TMP_DIR / f"launch-{tag}.command"
    io_util.atomic_write_text(
        cmd_script,
        "#!/bin/zsh\n"
        f"cd {shlex.quote(str(ROOT))} || exit 1\n"
        "export DANDORI_PROMPT_SENT=1\n"
        f"exec {' '.join(shlex.quote(str(a)) for a in argv)} \"$(cat {shlex.quote(str(p_file))})\"\n",
        mode=0o700,
    )
    subprocess.run(["open", str(cmd_script)], timeout=5, check=False)


PENDING_HANDOFF = "ai-pending.json"


def _set_pending_handoff(data: "dict | None") -> None:
    """Leave the prompt for the next Claude session started in this folder
    (`handoff_hook.py` claims it), or clear a stale one with `None`."""
    path = settings.TMP_DIR / PENDING_HANDOFF
    try:
        if data is None:
            path.unlink(missing_ok=True)
        else:
            io_util.ensure_private_dir(path.parent)
            io_util.atomic_write_text(
                path,
                json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                mode=0o600,
            )
    except OSError:
        pass


AI_TARGETS = ("cursor", "claude-code", "claude-desktop")


def open_in_ai(body: dict) -> tuple[int, dict]:
    """Hand one job to Cursor (Grok Build Desktop), Claude Code or Claude Desktop, always on this folder.

    Everything the session needs goes in one file, `tmp/ai-<ref>.md`: what the
    session is for, then the job's bundle (ticket, jobs, steps, drafts,
    timeline). The prompt is three lines that name the job and point at that
    file. One Read brings the bundle in, where it is prompt-cached behind
    AGENTS.md for every later turn, and a short prompt is one Cursor's
    confirmation dialog can show whole and a link can always carry.

    - cursor: Cursor, or Grok Build Desktop after the rename (`ide.py`): focus
      its window on this folder (opening one if none is), then a new agent chat
      there with the prompt, through the app's own URL scheme.
    - claude-code: `claude` in Terminal, in this folder, prompt already sent,
      the session named after the job. A job keeps its session: the next press
      on it within `handoff_hook.RESUME_FOR` resumes it (`--resume`), or forks
      it (`--fork-session`) while it is still open somewhere, so the earlier
      work and its prompt cache carry over rather than being read again.
    - claude-desktop: the Claude app's Code tab on this folder. Where MDM drops
      `claude://` links the app is brought forward with the prompt on the
      clipboard, and `handoff_hook.py` hands the next session started here the
      same prompt, so it is not lost if the paste is, and records that session
      as the job's.
    """
    ref = str(body.get("ref") or "board").strip() or "board"
    mode = str(body.get("mode") or "default").strip()
    target = str(body.get("target") or "").strip().lower()
    if target not in AI_TARGETS:
        target = str(render.prefs().get("desk-ai-target") or "cursor")
        if target not in AI_TARGETS:
            target = "cursor"
    try:
        draft_num = int(body.get("draft") or 0)
    except (TypeError, ValueError):
        draft_num = 0
    question = str(body.get("question") or "").strip()
    follow_up = str(body.get("follow_up") or "").strip()
    raw_images = body.get("images") if isinstance(body.get("images"), list) else []

    stamp = f"ai-{int(time.time())}-{secrets.token_hex(2)}"
    saved_imgs = _save_ask_images(stamp, raw_images)

    ticket, item = find_subject(ref)
    t_ref = str(ticket.get("ref") or ticket.get("id") or "")
    t_gid = str(ticket.get("id") or "")
    internal_url = str((ticket.get("internal_ticket") or {}).get("url") or "")
    internal_gid_m = re.search(r"/task/(\d{10,})", internal_url)
    internal_gid = internal_gid_m.group(1) if internal_gid_m else ""
    thread_urls = [
        str(th.get("url") or "")
        for th in (ticket.get("threads") or [])
        if str(th.get("url") or "").startswith("https://") and "slack.com" in str(th.get("url") or "")
    ][:3]

    is_board = ref in ("board", "day", "desk") or not (item or ticket)
    if item:
        subj = f"Job {item.get('id')}"
        head = f"DANDORI Job {item.get('id')} ({t_ref}): {item.get('title', '')}"
        if draft_num:
            head += f", Draft {draft_num}"
        session_key = f"item:{item.get('id')}"
        session_name = f"DANDORI Job {item.get('id')}: {item.get('title', '')}"
    elif ticket and not is_board:
        subj = f"ticket {t_ref}"
        t_title = ticket.get("title_en") or ticket.get("title_ja") or ""
        head = f"DANDORI ticket {t_ref}: {t_title}"
        session_key = f"ticket:{t_ref}"
        session_name = f"DANDORI {t_ref}: {t_title}"
    else:
        subj = "the board"
        head = f"The {settings.client_short()} DANDORI board."
        session_key = ""  # the board is a fresh look every time
        session_name = f"DANDORI board {time.strftime('%d %b')}"
    session_name = re.sub(r"\s+", " ", session_name).strip()
    if len(session_name) > 60:
        session_name = session_name[:59].rstrip() + "…"

    fetch_bits = []
    if ticket:
        if re.fullmatch(r"\d+", t_gid):
            fetch_bits.append(f"Asana task `{t_gid}` (and `get_attachments` if a file was added)")
        if internal_gid:
            fetch_bits.append(f"internal Asana build `{internal_gid}`")
        if thread_urls:
            fetch_bits.append("Slack thread(s) " + ", ".join(thread_urls))
    sources_txt = "; ".join(fetch_bits) if fetch_bits else "the linked Asana task and Slack threads"

    # What the session is for lives in the file, not the prompt, so the
    # prompt stays short and this detail is cached with the bundle.
    if question:
        task = [
            "Answer the question in my first message. Use this file first, and fetch only what it does not hold.",
        ]
    elif mode == "catchup" and ticket:
        task = [
            f"Check only what arrived on {sources_txt} after the latest timestamp recorded below.",
            "Tell me what changed and what I should do next, and update this ticket's open jobs (steps, drafts) on the board if it moved them.",
        ]
    elif mode == "work" and not is_board and not draft_num:
        task = [f"Help me finish {subj} step by step:"]
        n = 1
        if ticket and fetch_bits:
            task.append(f"{n}. **Freshness**: check {sources_txt} for anything after the latest timestamp below, and say what is new.")
            n += 1
        task += [
            f"{n}. **Done vs remaining**: a short checklist of what is done and each step left, marked as yours (AI) or mine (browser, judgement, a person, approval).",
            f"{n + 1}. **Do every safe step now**: read-only checks (replica, Asana, Slack, local files), exact values, links and drafts, so nothing is left unverified.",
            f"{n + 2}. **Walk me through the first step that needs me**: the link, the values or draft, and what to drop back here (a confirmation, a screenshot) so we can finish it and tick the board.",
        ]
    elif item and draft_num:
        task = [f"Summarize Draft {draft_num} in one line, check its facts and links against this file, and wait for my edit or approval."]
    elif item:
        task = [f"Show a done-vs-remaining checklist for {subj}, run any safe read-only check you can, and tee up the next step."]
    elif not is_board:
        task = [f"Show where {subj} stands and tee up the next step."]
    else:
        task = ["Wait for my instruction. The board digest is below."]

    prof_rel = settings.client_rel(settings.PROFILE)
    session_md = "\n".join([
        f"# This session: {head}",
        "",
        f"Opened from the DANDORI page at {time.strftime('%H:%M')}.",
        "",
        *task,
        "",
        "This file already holds the workspace paths and this spot's board context, so skip "
        f"`settings.py`, `board.json`, `desk.md` and `config.json`; read `{prof_rel}` only when "
        "drafting a message or checking a client rule.",
        "Write board changes through `./core/apply.py` (one patch) or `./core/tick.py`, or the "
        "`dandori_apply_patch` / `dandori_tick` tools. Never send anything, or write to PROD, "
        "without my explicit approval.",
    ])
    if saved_imgs:
        session_md += "\n\nI attached screenshot(s); look at them before answering:\n" + "\n".join(
            f"- `{ROOT / p}`" for p in saved_imgs
        )
    md = mcp_server.build_context_bundle(
        ref, draft_num=draft_num, include_db=bool(body.get("include_db")),
        include_prep=mode not in ("work", "catchup"),
    )
    if follow_up:
        md += f"\n\n## Earlier Ask Exchange on Card\n\n{follow_up}\n"

    slug = re.sub(
        r"[^A-Za-z0-9._-]+", "-",
        f"{ref}" + (f"-draft-{draft_num}" if draft_num else ""),
    ).strip("-")[:64] or "board"
    if not ref.isascii():
        # A Japanese ref strips to "ticket", so every ticket would share one
        # file and two open sessions would read each other's context.
        slug += "-" + hashlib.sha1(ref.encode("utf-8")).hexdigest()[:8]
    ctx_file = settings.TMP_DIR / f"ai-{slug}.md"
    io_util.ensure_private_dir(ctx_file.parent)
    io_util.atomic_write_text(ctx_file, session_md + "\n\n---\n\n" + md + "\n", mode=0o600)
    abs_ctx = str(ctx_file.resolve())
    try:
        rel_ctx = str(ctx_file.relative_to(ROOT))
    except ValueError:
        rel_ctx = abs_ctx

    if question:
        ask_line = question
    elif mode == "catchup" and ticket:
        ask_line = f"What is new on {subj} since the last recorded reply?"
    elif mode == "work" and not is_board and not draft_num:
        ask_line = f"Help me finish {subj} step by step."
    elif item and draft_num:
        ask_line = f"Check Draft {draft_num} and wait for my edit or approval."
    elif not is_board:
        ask_line = f"Where does {subj} stand, and what is next?"
    else:
        ask_line = "Read it and wait for my instruction."
    prompt_text = (
        f"{head}\n"
        f"Read `{abs_ctx}` first: it holds this job's context and what this session is for.\n\n"
        f"{ask_line}"
    )
    pending = {
        "created_at": time.time(), "subject": head, "ref": ref, "key": session_key,
        "draft": draft_num, "context_file": abs_ctx, "prompt": prompt_text,
    }
    base = {"target": target, "context_file": rel_ctx}

    if target == "claude-code":
        found = _find_claude_cli()
        if not found:
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base, "opened": False, "fallback_copy": "" if copied else prompt_text,
                "message": "Claude Code CLI not found; prompt copied",
            }
        # Terminal is the one route where the prompt is really sent, in this
        # folder, whatever an app's link policy is. The job keeps one session,
        # so its earlier work and cache carry over.
        argv, text, message = [found], prompt_text, "Claude Code started in Terminal"
        prev, live = handoff_hook.recall_session(session_key)
        if prev:
            argv += ["--resume", prev]
            if live:  # never two writers on one session
                argv.append("--fork-session")
            argv += ["-n", session_name]
            text = (
                f"{head}\nBack on this from the DANDORI page at {time.strftime('%H:%M')}. "
                f"Re-read `{abs_ctx}`: it has been rewritten with the board as it is now, "
                "so trust it over what this session read earlier.\n\n" + ask_line
            )
            message = (f"Forked {subj}'s open session in Terminal" if live
                       else f"Continued {subj}'s session in Terminal")
        else:
            new_id = str(uuid.uuid4())
            argv += ["--session-id", new_id, "-n", session_name]
            handoff_hook.remember_session(session_key, new_id, "terminal")
        try:
            _set_pending_handoff(None)
            _launch_in_terminal(target, argv, text)
        except (OSError, subprocess.SubprocessError) as exc:
            return 500, {"error": f"could not launch Claude Code: {exc}"}
        return 200, {**base, "opened": True, "message": message}

    if target == "claude-desktop":
        claude_app = _find_claude_app()
        if not claude_app:
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base, "opened": False, "fallback_copy": "" if copied else prompt_text,
                "message": "Claude app not found; prompt copied",
            }
        # The app may seed the prompt without sending it, keep an older draft
        # instead, or (under MDM) drop the link outright, so the next session
        # started in this folder is also handed the prompt by the hook.
        _set_pending_handoff(pending)
        try:
            if not _claude_links_blocked():
                deeplink = (
                    "claude://code/new?folder=" + quote(str(ROOT), safe="")
                    + "&q=" + quote(prompt_text, safe="")
                )
                subprocess.run(["open", deeplink], timeout=5, check=False)
                return 200, {**base, "opened": True, "message": "Opened in Claude's Code tab"}
            # MDM drops every claude:// link, and a folder handed to the app
            # opens in Cowork rather than Code, so nothing can open the Code
            # tab for the owner. Bring the app forward with the prompt ready.
            copied = _to_clipboard(prompt_text)
            subprocess.run(["open", "-a", claude_app], timeout=5, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return 500, {"error": f"could not launch Claude: {exc}"}
        return 200, {
            **base, "opened": True, "fallback_copy": "" if copied else prompt_text,
            "message": "Code tab: ⌘N on DANDORI, then ⌘V",
        }

    cursor_app = _find_cursor_app()
    if not cursor_app:
        copied = _to_clipboard(prompt_text)
        return 200, {
            **base, "opened": False, "fallback_copy": "" if copied else prompt_text,
            "message": "Cursor / Grok Build not found; prompt copied",
        }
    app = ide.info(cursor_app)
    try:
        # A `/prompt` link lands in the focused window, so put the Agents window
        # on this folder first. `workspace=` routes it if the classic window
        # takes it instead; the Agents window ignores it.
        _cursor_focus_folder(cursor_app, ROOT, app["exe"])
        if not _cursor_prompt_ok(prompt_text):
            copied = _to_clipboard(prompt_text)
            return 200, {
                **base, "opened": True, "fallback_copy": "" if copied else prompt_text,
                "message": "Too long for a link: paste in a new chat",
            }
        deeplink = (
            f"{app['scheme']}://anysphere.cursor-deeplink/prompt?workspace=" + quote(ROOT.name, safe="")
            + "&mode=agent&text=" + quote(prompt_text, safe="")
        )
        subprocess.run(["open", deeplink], timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 500, {"error": f"could not launch {app['name']}: {exc}"}
    return 200, {**base, "opened": True, "message": f"Opened in {app['name']} on DANDORI"}


def _save_ask_images(ask_id: str, raw_images: list) -> list[str]:
    """Decode up to 4 pasted/dropped images into `tmp/ask-images/` and return relative paths."""
    saved: list[str] = []
    if not isinstance(raw_images, list):
        return saved
    out_dir = io_util.ensure_private_dir(settings.TMP_DIR / "ask-images")
    allowed_exts = {"png": ".png", "jpeg": ".jpg", "jpg": ".jpg", "webp": ".webp", "gif": ".gif"}
    for idx, entry in enumerate(raw_images[:4], 1):
        if not isinstance(entry, dict):
            continue
        data_url = str(entry.get("data") or "")
        m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$", data_url)
        if not m:
            continue
        ext = allowed_exts.get(m.group(1), ".png")
        try:
            raw = base64.b64decode(m.group(2), validate=False)
        except Exception:  # noqa: BLE001
            continue
        if not raw or len(raw) > 5 * 1024 * 1024:
            continue
        dest = out_dir / f"{ask_id}-{idx}{ext}"
        io_util.atomic_write_bytes(dest, raw, mode=0o600)
        try:
            saved.append(str(dest.relative_to(ROOT)))
        except ValueError:
            saved.append(str(dest))
    return saved


def run_ask(ask_id: str, ref: str, question: str, parent: str = "",
            chosen: str = "") -> None:
    """One question, answered against the board and pinned back onto the card."""
    global asks_running
    # The row already exists: the request handler wrote it as `queued` so the card
    # could find itself immediately. Keep its asked_at, which is when the owner asked
    # rather than when the queue got round to it.
    row = next((r for r in load_asks() if r.get("id") == ask_id), None) or {
        "id": ask_id,
        "ref": ref,
        "question": question.strip(),
        "asked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    if parent:
        row["parent"] = parent
    row["state"] = "running"
    save_ask(row)
    # An ask may rewrite the item it was asked about, so it gets a copy too.
    keep.keep("ask")
    prompt = settings.PROMPTS / "ask.md"
    if not prompt.exists():
        row.update(state="failed", answer="core/prompts/ask.md is missing.")
        save_ask(row)
        ask_job("failed", "core/prompts/ask.md is missing")
        return
    left, message = blockers()
    if left:
        row.update(state="failed", answer=message)
        save_ask(row)
        ask_job("needs_login", message + login_hint(left))
        return
    # No waiting on a sweep: board.save() merges, so this answer and a refresh
    # running beside it both land. See ASK_WORKERS.
    with cancel_lock:
        if ask_id in cancelled:
            row.update(state="cancelled", answer="You called this one off.")
            save_ask(row)
            return
        asks_running += 1

    which = ref.replace("item:", "job ").replace("ticket:", "")
    ask_job("running", f"Thinking about {which}")
    # The model the owner picked in the composer, when it is one this desk offers.
    model = chosen if chosen in ask_model_ids() else ask_model()
    row["model"] = model
    save_ask(row)
    kind = agent.pick()
    if kind is None:
        message = agent.blockers(None)[1]
        row.update(state="failed", answer=message)
        save_ask(row)
        ask_job("failed", message)
        with cancel_lock:
            asks_running -= 1
        return
    cmd = kind.command(model, effort=agent.effort_for("ask"), job="ask")
    log = settings.LOGS_DIR / f"ask-{datetime.now():%Y-%m-%d}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Streamed rather than collected, so the card can say what it is doing
        # rather than only that it is doing something. The answer is the final
        # message, which keeps the CLI's own chatter off the card.
        img_note = ""
        if row.get("images"):
            img_lines = [f"- `{ROOT / p}`" for p in row["images"]]
            img_note = (
                "\n\nAttached screenshot(s) from the owner (inspect with `Read` before answering):\n"
                + "\n".join(img_lines) + "\n"
            )
        payload = settings.prompt(prompt) + ask_context(ref, question + img_note, parent)
        waits = list(RECONNECT_WAITS)
        refetches = KEY_REFETCHES
        while True:
            ran = run_stream(cmd, payload, ASK_TIMEOUT_SECS, key=ask_id, kind=kind)
            with cancel_lock:
                called_off = ask_id in cancelled
            # A refused key on a question that has not touched anything yet is
            # asked again on a key fetched fresh. One that had made calls may
            # already have moved its item, so it is reported rather than repeated.
            if (not called_off and refetches and not ran.calls and key_refused(ran)
                    and kind.wait_for_credential(say=lambda m: ask_job("signing_in", m),
                                                 fresh=True)):
                refetches -= 1
                ask_job("running", f"Fetched the model key again. Asking {which} again")
                continue
            if called_off or not waits or not connection_lost(ran):
                break
            wait = waits.pop(0)
            ask_job("running", f"The connection to the model dropped. Trying {which} "
                               f"again in {wait}s")
            for _ in range(wait):
                with cancel_lock:
                    if ask_id in cancelled:
                        break
                time.sleep(1)
        if called_off:
            # Terminated on purpose, so the non-zero exit below is not a fault
            # and must not be reported to the owner as one.
            row.update(state="cancelled", answer="You called this one off.")
            save_ask(row)
            ask_job("idle", "Cancelled")
            return
        if ran.code is None:
            if ran.stalled:
                msg = ("The agent started but produced nothing, so its session has "
                       "most likely lapsed. Press Log in to re-authenticate, then "
                       "press Send to try again.")
            else:
                msg = "The question ran past seven minutes and was stopped."
            row.update(state="failed", answer=msg)
            save_ask(row)
            ask_job("failed", msg)
            return
        answer, took = ran.text, ran.took
        # Logged with the model, the wait and the number of steps, so "this is
        # slow" is a number that can be compared rather than a feeling.
        with log.open("a", encoding="utf-8") as fh:
            fh.write(
                f"\n=== {datetime.now():%H:%M:%S} {ref} on {kind.name}/{model}, "
                f"{took}s, {ran.calls} tool calls ===\n{question}\n\n{answer}\n"
            )
        if connection_lost(ran):
            row.update(state="failed", answer=CONNECTION_NOTE)
            save_ask(row)
            ask_job("failed", "could not reach the model; check Zscaler, then press Send")
            return
        if key_refused(ran):
            msg = KEY_NOTE.format(why=refused_why(ran)) + " Then press Send again."
            row.update(state="failed", answer=msg)
            save_ask(row)
            ask_job("needs_login", msg)
            return
        if ran.code != 0 or not answer:
            # The CLI's own last words, when it said any, are the reason: "exited
            # 1" alone hid a fallback refusing the model id for a whole afternoon.
            why = ran.noise.strip().splitlines()[-1][:300] if ran.noise.strip() else ""
            row.update(
                state="failed",
                answer=answer or (f"{kind.name} exited {ran.code} without answering"
                                  + (f": {why}" if why else ".")),
            )
            save_ask(row)
            ask_job("failed", f"the question came back empty. See {log.name}")
            return
        row.update(state="answered", answer=answer, took_secs=took, model=model)
        save_ask(row)
        ask_job("done", f"Answered in {took}s")
    except (OSError, ValueError) as exc:
        # ValueError covers a JSONDecodeError from reading the board mid-write:
        # without it the exception escapes the thread and the card spins on
        # "running" for good.
        row.update(state="failed", answer=f"Could not run the question: {exc}")
        save_ask(row)
        ask_job("failed", f"could not run the question: {exc}")
    finally:
        with cancel_lock:
            asks_running -= 1
        clear_live(ask_id)


def agent_model(kind: str) -> str:
    """Which model a refresh or a prep runs on.

    Opus 5.5 by default, the same as everything else here: a sweep decides where
    every item stands and which drafts the threads have overtaken, and being
    wrong about that is expensive in a way a cheaper model does not repay.
    `config.json` names one per kind, `DANDORI_MODEL` overrides either for a single
    run, and `DANDORI_REFRESH_MODEL` or `DANDORI_PREP_MODEL` does it for one of them.
    """
    return agent.model_for(kind)


def run_agent(kind: str, background: bool = False) -> None:
    """One agent pass over a prompt, then the page reloads itself."""
    prompt_name, running_note = JOBS[kind]
    cancel_ev = threading.Event() if background else None
    with job_lock:
        _bg_cancel[0] = cancel_ev
        job["background"] = background
        # Named from the start, not only once the run proper begins, so a prep
        # pressed while this one reads the calendar knows what it would wait on.
        job["job"] = kind
    # A patch left by a run that died before applying it would block this run's
    # Write (the tool will not overwrite a file it has not read) and could be
    # applied by mistake. It is unapplied work from a dead run, so it goes.
    # The Work on this files (`ai-sessions.json`, `ai-pending.json`) are not a
    # run's: losing them makes the next press on a job start over.
    for tmp_dir in (settings.TMP_DIR, ROOT / "tmp"):
        for stale in tmp_dir.glob("*.json"):
            if (kind == "delta" and stale.name == "delta.json") or stale.name.startswith("ai-"):
                continue
            stale.unlink(missing_ok=True)
    prompt = settings.resolve_prompt(prompt_name)
    if not prompt.exists():
        set_job("failed", f"{prompt_name} is missing")
        return
    runner = agent.pick()
    if runner is None:
        set_job("failed", agent.blockers(None)[1])
        return
    if cancel_ev is not None and cancel_ev.is_set():
        set_job("idle", last_refreshed())
        return
    if lock_held():
        set_job("failed", "a refresh or prep is already running. Let it finish.")
        return

    # A missed Touch ID prompt is not a lapsed login. Ask 1Password again for a
    # few minutes before the preflight below calls it one and stops the run.
    runner.wait_for_credential(say=lambda m: set_job("signing_in", m))
    left, message = blockers()
    if left and set(left) <= set(agent.NEEDED_MCPS) | {"tools"}:
        # A lapsed grant is the one blocker this can walk the owner through, so it
        # does, rather than stopping on a message telling them to press Log in.
        # start_login shows each browser link on the page and waits for it.
        set_job("signing_in", "Reconnecting before the run")
        start_login()
        left, message = blockers()
    if left:
        set_job("needs_login", message + login_hint(left))
        return

    # The sweep finds a meeting's notes through the calendar, so a meeting that
    # ended since the last read is read for first. A failed read is not a reason
    # to stop: the sweep still runs on what the calendar said before.
    if calendar_sync.stale_for_sweep():
        set_job("running", "Reading the calendar for new meeting notes")
        read_calendar()
        # The hourly read may have been under way already, and read_calendar
        # then returns at once. Wait for that one rather than racing it.
        for _ in range(120):
            with cal_lock:
                if cal["state"] != "running":
                    break
            time.sleep(2)

    set_job("running", running_note, background=background)
    # Which button is running, so the progress line can say "Refresh" or
    # "Prep" as a title rather than repeating the long running note.
    with job_lock:
        job["job"] = kind
    if cancel_ev is not None and cancel_ev.is_set():
        set_job("idle", last_refreshed())
        return
    # How much sweeping a prep needs is the server's call, made from timestamps
    # and a Haiku scout, not the prep model's: left to the model, a prep pressed
    # ten minutes after a sweep spent five minutes sweeping again.
    prep_tail = ""
    if kind == "prep":
        prep_tail = prep_plan(lambda m: set_job("running", m, background=background))
        set_job("running", running_note, background=background)
        with job_lock:
            job["job"] = kind
    elif kind == "refresh":
        prep_tail = refresh_plan(lambda m: set_job("running", m, background=background))
        set_job("running", running_note, background=background)
        with job_lock:
            job["job"] = kind
    keep.keep(kind)
    log = settings.LOGS_DIR / f"{kind}-{datetime.now():%Y-%m-%d}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    model = agent_model(kind)
    cmd = runner.command(model, effort=agent.effort_for(kind), job=kind)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(f"{os.getpid()} desk-server {kind} {datetime.now():%H:%M}\n")

    timeout = PREP_TIMEOUT_SECS if kind == "prep" else TIMEOUT_SECS
    waits = list(RECONNECT_WAITS)
    resumes = MID_STREAM_RESUMES
    refetches = KEY_REFETCHES
    carry_on = ""   # the session to resume after a reply was cut off
    try:
        for attempt in range(1, 4 + MID_STREAM_RESUMES + KEY_REFETCHES):
            if cancel_ev is not None and cancel_ev.is_set():
                return
            with log.open("a", encoding="utf-8") as fh:
                fh.write(
                    f"\n=== {datetime.now():%H:%M:%S} {kind} on "
                    f"{runner.name}/{model}/{agent.effort_for(kind) or 'default'}"
                    f"{', resuming ' + carry_on if carry_on else ''} ===\n"
                )
                fh.flush()
                if carry_on:
                    ran = run_stream(cmd + runner.resume(carry_on), RESUME_NOTE,
                                     timeout, fh, kind=runner)
                else:
                    full_prompt = settings.prompt(prompt)
                    if kind == "delta":
                        full_prompt += DELTA_PROMPT_TAIL.format(
                            delta_rel=settings.client_rel(scout.DELTA)
                        )
                    full_prompt += prep_tail
                    ran = run_stream(cmd, full_prompt, timeout, fh,
                                     kind=runner)
                preempted_tag = ", preempted" if (cancel_ev is not None and cancel_ev.is_set()) else ""
                fh.write(
                    f"\n{ran.text}\n"
                    f"=== {kind} ended after {ran.took}s, {ran.calls} tool calls, "
                    f"exit {ran.code}{', stalled' if ran.stalled else ''}{preempted_tag} ===\n"
                )
            if cancel_ev is not None and cancel_ev.is_set():
                return
            # The gateway would not take the key. The one the server remembers
            # can be days old, so ask 1Password for it again and carry the same
            # session on: every call before the refusal ran and is in it. A run
            # that had done nothing simply starts again.
            if key_refused(ran):
                fresh_start = not ran.calls and not carry_on
                if refetches and (fresh_start or ran.session):
                    refetches -= 1
                    set_job("signing_in", "The model gateway turned the key down. "
                                          "Fetching it again: 1Password may ask for Touch ID")
                    if runner.wait_for_credential(say=lambda m: set_job("signing_in", m),
                                                  fresh=True):
                        if not fresh_start:
                            carry_on = ran.session
                        LOCK.touch()
                        set_job("running", f"Fetched the key again after {ran.calls} "
                                           "steps. Picking the same run up where it stopped"
                                           if carry_on else running_note)
                        time.sleep(RECONNECT_WAITS[0])
                        continue
                # A Log in button rather than a dead end: it fetches the key fresh.
                done = (f" The {kind} stopped after {ran.calls} steps without "
                        f"finishing; see {log.name}." if ran.calls else
                        " Nothing was read or changed.")
                set_job("needs_login", KEY_NOTE.format(why=refused_why(ran)) + done)
                return
            # The run died part-way, but not its work: every tool call before it
            # finished and is in the session, so the same session carries on from
            # there. Starting over would redo twenty minutes of reading, and a
            # sweep that had already applied its patch would apply it twice.
            if resumes and resumable(ran, resumed=bool(carry_on)):
                resumes -= 1
                carry_on = ran.session
                # Its age is how a crashed holder is told apart from a live one,
                # so a run that is carrying on is a run that has just started.
                LOCK.touch()
                set_job("running", f"the connection to the model dropped after "
                                   f"{ran.calls} steps. Picking the same run up "
                                   "where it stopped")
                time.sleep(10)
                continue
            if ran.code is None:
                if ran.stalled and ran.calls:
                    # It was working and then stopped answering, which is a
                    # hung request or tool, not a lapsed login: pointing the owner
                    # at setup-mcp.sh then sent them to check servers that were
                    # all connected.
                    set_job("failed",
                            f"the {kind} stopped answering after {ran.calls} steps "
                            f"and was stopped. It may have written part of the "
                            f"board, so read {log.name} before pressing it again.")
                elif ran.stalled:
                    set_job("failed",
                            f"the {kind} went quiet and was stopped, so a connection "
                            "has most likely lapsed. Open Settings -> Connections "
                            "and press Test connections, then try again.")
                else:
                    set_job("failed", f"the {kind} ran past {timeout // 60} minutes and was stopped")
                return
            # A clean exit is not the same as work done. A run whose connection
            # drops can still exit nought having read nothing, and reporting that
            # as "Refreshed" is the worst of the outcomes: the owner walks into the room
            # on a board that nobody swept.
            # The run found a connection dead mid-sweep and stopped, as
            # prompts/refresh.md tells it to. Its grants were fine at preflight,
            # so this is a lapse since: start the reconnect rather than calling
            # a one-line stop "Refreshed".
            if ran.code == 0 and AUTH_STOP.search(ran.text) and len(ran.text) < 400:
                set_job("signing_in", "A connection dropped mid-run. Reconnecting")
                start_login()
                if not blockers()[0]:
                    set_job("failed", f"{ran.text.strip()} Reconnected: press "
                                      f"{'Refresh' if kind == 'refresh' else 'Write prep'} again.")
                return
            # No tool call means nothing was read and nothing written, whatever
            # the closing line says. It is the run's own explanation, not a
            # "Script written" over a board nobody touched.
            if ran.code == 0 and ran.text and not ran.calls:
                set_job("failed", f"{ran.text.strip()[:300]} Nothing on the board changed.")
                return
            if ran.code == 0 and ran.text:
                if not BOARD.exists():
                    set_job("failed", f"the {kind} finished without writing {settings.client_rel(BOARD)}. "
                                      f"Check {settings.client_rel(log)} or press it again.")
                    return
                # The run writes the board and nothing else; desk.md, which a
                # chat reads, is redrawn here so a run never spends a turn on it.
                if kind == "refresh":
                    scout.record_full_refresh()
                if settings.auto_asana_status():
                    try:
                        asana_status.sync_owned_statuses()
                    except Exception:  # noqa: BLE001
                        pass
                subprocess.run([sys.executable, str(settings.CORE / "tick.py"), "--rebuild"],
                               cwd=ROOT, capture_output=True, timeout=60)
                notify.sync_reminders_bg()
                done_msg = {"refresh": "Refreshed", "delta": "Updated", "prep": "Script written"}.get(kind, "Refreshed")
                set_job("done", done_msg)
                return
            # Worth running again only when it cannot have changed anything. No
            # tool call means no edit, so nothing can be applied twice; a sweep
            # that stopped halfway must not be repeated, because the board would
            # take the same event on two numbers.
            if connection_lost(ran) and waits and attempt < 3:
                wait = waits.pop(0)
                set_job("running", f"the connection to the model dropped. Trying again in {wait}s")
                time.sleep(wait)
                set_job("running", running_note)
                continue
            if attempt == 1 and not ran.text and not ran.calls:
                set_job("running", f"the connection dropped before it started. {running_note}")
                continue
            if connection_lost(ran):
                set_job("failed", f"the {kind} could not reach the model, so nothing was "
                                  "read or changed. Check Zscaler shows connected, then "
                                  "press it again.")
                return
            set_job("failed", failure_note(kind, ran, log.name))
            return
    finally:
        clear_live("sweep")
        LOCK.unlink(missing_ok=True)
        nxt = ""
        with job_lock:
            if _bg_cancel[0] is cancel_ev:
                _bg_cancel[0] = None
            if cancel_ev is not None and cancel_ev.is_set():
                if job.get("background"):
                    job.update(state="idle", message=last_refreshed(), background=False)
                    job.pop("queued", None)
            elif job.get("state") != "needs_login" and _queued_sweep[0]:
                nxt = _queued_sweep[0]
                _queued_sweep[0] = ""
                job.pop("queued", None)
        if nxt:
            set_job("running", "Starting", background=False)
            run_agent(nxt, background=False)


# How a run says it stopped on a dead connection, per "Stop rather than improvise".
AUTH_STOP = re.compile(
    r"\b(asana|slack)\b.{0,80}\b(missing|disconnected|not connected|authenticat|authori[sz]|"
    r"unavailable|no tools?|log ?in|sign ?in|re-?auth)",
    re.I | re.S,
)


def failure_note(kind: str, ran: Ran, log_name: str) -> str:
    """Why it stopped, in words, rather than an exit code and a filename.

    The message is read on the page by someone about to walk into a standup, so
    it has to say whether the board was touched and whether pressing the button
    again is worth anything.
    """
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


MAX_JSON_BODY = 256 * 1024
MAX_MEDIA_BODY = 25 * 1024 * 1024
DOC_SANDBOX_CSP = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # quiet: this runs behind an app icon
        pass

    def _send_security_headers(self, extra_headers: dict[str, str] | None = None) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)

    def send(
        self,
        code: int,
        body: bytes,
        ctype: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        # The desk page is a megabyte of markup: ten tickets, both views, every
        # fold and a hundred composers, all drawn on every load because that is
        # what makes the page never stale. It compresses to about a fifth of
        # that, and gzip costs 13ms against a 9ms render, which is worth it on
        # anything but the loopback where it is free anyway.
        #
        # Only text, only above the size where the header costs more than the
        # saving, and only when the browser said it would take it.
        if (
            len(body) > 1400
            and ("text/" in ctype or "json" in ctype or "javascript" in ctype)
            and "gzip" in (self.headers.get("Accept-Encoding") or "")
        ):
            # Level 1, not 6. On this page 6 spends 15ms to save 233KB and 1
            # spends 5ms to save 293KB: the extra 10ms of latency buys 60KB
            # that loopback will never notice.
            packed = gzip.compress(body, 1)
            if len(packed) < len(body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(packed)))
                self.send_header("Vary", "Accept-Encoding")
                self._send_security_headers(extra_headers)
                self.end_headers()
                self.wfile.write(packed)
                return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(extra_headers)
        self.end_headers()
        self.wfile.write(body)

    def json_out(self, code: int, payload: dict) -> None:
        self.send(code, json.dumps(payload).encode(), "application/json")

    def keyed(self) -> bool:
        header_key = (self.headers.get("X-Desk-Key") or "").strip()
        if header_key:
            return hmac.compare_digest(header_key, KEY)
        qs = urlparse(self.path).query
        if not qs:
            return False
        vals = parse_qs(qs, keep_blank_values=False).get("k")
        if not vals:
            return False
        return hmac.compare_digest(vals[0], KEY)

    def local(self) -> bool:
        client = self.client_address[0] if self.client_address else ""
        return client in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def own_hosts(self) -> tuple[str, ...]:
        port = self.server.server_address[1]
        return (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

    def host_ok(self) -> bool:
        # A loopback connection is not enough: a page on another domain that
        # rebinds its name to 127.0.0.1 arrives from loopback too, still as
        # that domain, and could read the page and the key in it. Its Host
        # header names that domain, so only this Mac's own names get through.
        return (self.headers.get("Host") or "").strip().lower() in self.own_hosts()

    def fetch_site_ok(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return site != "cross-site"

    def origin_ok(self) -> bool:
        # A browser sends Origin and Sec-Fetch-Site on every cross-site POST.
        # The terminal's curl sends neither, so absent headers are allowed,
        # while any foreign Origin, Referer, or cross-site fetch metadata is rejected.
        if not self.fetch_site_ok():
            return False
        own = self.own_hosts()
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            return origin in tuple(f"http://{h}" for h in own)
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            parsed = urlparse(referer)
            return parsed.scheme.lower() == "http" and parsed.netloc.lower() in own
        return True

    def _read_json_body(
        self,
        max_bytes: int = MAX_JSON_BODY,
        *,
        require_dict: bool = False,
        bad_msg: str = "unreadable",
    ) -> tuple[object | None, int, dict | None]:
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len:
            try:
                length = int(raw_len)
            except ValueError:
                return None, 400, {"error": "invalid content-length"}
            if length < 0:
                return None, 400, {"error": "invalid content-length"}
            if length > max_bytes:
                return None, 413, {"error": "request too large"}
        else:
            length = 0
        try:
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
        except (ValueError, OSError):
            return None, 400, {"error": bad_msg}
        if require_dict and not isinstance(body, dict):
            return None, 400, {"error": "expected a map"}
        return body, 0, None

    def do_GET(self) -> None:
        if not self.host_ok():
            self.send(421, b"misdirected", "text/plain")
            return
        path = self.path.split("?", 1)[0]
        if path.startswith(("/api/", "/doc/")) and not self.fetch_site_ok():
            self.json_out(403, {"error": "cross-site request blocked"})
            return
        if path == "/health":
            # No key here: the terminal reads it from state/serve.json.
            self.json_out(
                200,
                {
                    "ok": True,
                    "version": settings.version(),
                    "version_name": settings.version_name(),
                },
            )
            return
        if path == "/api/events":
            # The earlier half of one ticket's timeline, as HTML, for the button
            # the card draws when there is more history than it carries. A GET
            # with no key: it is the same board the page is already showing, it
            # writes nothing, and keying it would mean handing the key to a
            # page that may have been opened from disk.
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = ""
            for bit in query.split("&"):
                if bit.startswith("ref="):
                    want = unquote(bit[4:])
            try:
                data = board.load()
            except (OSError, ValueError) as exc:
                print(f"/api/events board.load failed: {exc}", file=sys.stderr, flush=True)
                self.json_out(500, {"error": "could not load board"})
                return
            row = next(
                (t for t in data.get("tickets", []) if t.get("ref") == want), None
            )
            if row is None:
                self.json_out(404, {"error": "no such ticket"})
                return
            self.send(
                200,
                render_desk.earlier_events(row.get("events", [])).encode("utf-8"),
                "text/html; charset=utf-8",
            )
            return
        if path == "/api/week":
            # Another week on the strip, for the arrows. Unkeyed like
            # /api/thread: it writes nothing and shows what the page shows.
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            try:
                offset = int(next(
                    (b[7:] for b in query.split("&") if b.startswith("offset=")), "0"
                ))
                data = board.load()
            except ValueError:
                self.json_out(400, {"error": "which week?"})
                return
            except OSError as exc:
                print(f"/api/week board.load failed: {exc}", file=sys.stderr, flush=True)
                self.json_out(500, {"error": "could not load board"})
                return
            self.send(
                200, render_desk.week_html(data, offset).encode("utf-8"),
                "text/html; charset=utf-8",
            )
            return
        if path == "/api/thread":
            # One card's conversation, redrawn. When an answer lands the page
            # swaps this in where the old one was, rather than reloading and
            # putting the owner somewhere else on the board. Unkeyed for the same
            # reason as /api/events: it is what the page already shows.
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = next(
                (unquote(b[4:]) for b in query.split("&") if b.startswith("ref=")), ""
            )
            # The side panel draws the same record as a chat, with nothing folded.
            chat = "chat=1" in query.split("&")
            render.load_asks(ASKS)
            self.send(
                200, render.thread_html(want, chat).encode("utf-8"),
                "text/html; charset=utf-8",
            )
            return
        if path == "/api/status":
            with job_lock:
                state = dict(job)
            runs = live_view()
            sweep = runs.pop("sweep", None)
            if sweep and state.get("kind") == "sweep":
                state.update(sweep)
                # A live sweep is running whatever the last message said, so the
                # page never offers Refresh over one it would refuse with a 409.
                if state.get("state") not in ("running", "done", "failed"):
                    state["state"] = "running"
            sync_lbl, sync_tone = sync_status_info()
            if state.get("state") == "idle" and (state.get("message") or "Last refreshed").startswith(
                ("Last refreshed", "Up to date", "Checked ", "Stale ", "Never checked")
            ):
                state["message"] = sync_lbl or state["message"]
            state["sync_tone"] = sync_tone
            seen_cal = calendar_sync.seen_at()
            state["cal_ago"] = calendar_sync.ago(seen_cal) if seen_cal else ""
            # Each question's own progress, so two cards thinking at once each
            # say what they are doing rather than sharing one line.
            state["live"] = runs
            state["asks"] = pending_asks()
            with health_lock:
                if health["state"] != "cold":
                    state["health"] = dict(health, rows=list(health["rows"]))
            with cal_lock:
                state["calendar"] = dict(cal)
            with scout_lock:
                state["scout"] = dict(scout_state)
            with db_lock:
                state["db"] = dict(db_state)
            state["auto_mins"] = settings.auto_sweep_mins()
            checked_dt = scout._parse_iso(scout.last_checked_at())
            state["checked_epoch"] = int(checked_dt.timestamp()) if checked_dt else 0
            # What the board looks like now. The page holds the one it was drawn
            # from, so a `./tick.py <n>` in a terminal reloads the browser rather
            # than sitting there being quietly wrong.
            state["stamp"] = render.stamp()
            state["board"] = render.stamp(False)
            state["boot"] = BOOT
            state["version"] = settings.version_label()
            self.json_out(200, state)
            return
        if path == "/api/context":
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            qparts = {
                b.split("=", 1)[0]: unquote(b.split("=", 1)[1])
                for b in query.split("&") if "=" in b
            }
            ref = qparts.get("ref") or "board"
            try:
                draft_num = int(qparts.get("draft") or "0")
            except ValueError:
                draft_num = 0
            include_db = qparts.get("db") in ("1", "true", "yes")
            if include_db and not self.keyed():
                self.json_out(403, {"error": "bad key"})
                return
            md = mcp_server.build_context_bundle(ref, draft_num=draft_num, include_db=include_db)
            self.json_out(200, {"markdown": md, "ref": ref})
            return
        if path == "/api/activity":
            seen_cal = calendar_sync.seen_at()
            last_full = scout.last_full_refresh_at()
            full_dt = scout._parse_iso(last_full)
            full_lbl = ""
            if full_dt is not None:
                now_dt = settings.now()
                full_lbl = full_dt.strftime("today %H:%M") if full_dt.date() == now_dt.date() else full_dt.strftime("%-d %b %H:%M")
            with db_lock:
                cur_db_state = db_state.get("state")
            if cur_db_state not in ("ok", "running", "none"):
                dbc = refresh_db_state()
            else:
                with db_lock:
                    dbc = dict(db_state)
            self.json_out(
                200,
                {
                    "runs": recent_activity(5),
                    "last_full": full_lbl,
                    "db": dbc,
                    "cal_ago": calendar_sync.ago(seen_cal) if seen_cal else "not read yet",
                    "auto_mins": settings.auto_sweep_mins(),
                },
            )
            return
        if path == "/api/targets":
            with db_lock:
                dbc = dict(db_state)
            try:
                snap = targets.snapshot(db_info=dbc)
            except Exception as exc:  # noqa: BLE001
                print(f"/api/targets failed: {exc}", file=sys.stderr, flush=True)
                self.json_out(500, {"error": "could not load targets"})
                return
            self.json_out(200, snap)
            return
        if path == "/manifest.webmanifest":
            self.send(200, json.dumps(manifest()).encode(), "application/manifest+json")
            return
        if path.startswith("/doc/"):
            # Serve only client documents under docs/, never state/, logs/,
            # config.json, or scripts/. Active document types (.html/.svg) are
            # sandboxed so they cannot read the page origin or invoke POST APIs.
            rel = unquote(path[len("/doc/"):]).lstrip("/")
            doc = None
            if rel and "\x00" not in rel and ".." not in Path(rel).parts:
                base = settings.DOCS_DIR
                if base.exists():
                    base_resolved = base.resolve()
                    raw_cand = base / rel
                    try:
                        if not raw_cand.is_symlink():
                            cand = raw_cand.resolve()
                            if cand.is_relative_to(base_resolved) and cand.is_file():
                                doc = cand
                    except (OSError, ValueError):
                        doc = None
            if doc is None:
                self.send(404, b"no such document", "text/plain")
                return
            kinds = {".pdf": "application/pdf",
                     ".html": "text/html; charset=utf-8",
                     ".htm": "text/html; charset=utf-8",
                     ".md": "text/markdown; charset=utf-8",
                     ".txt": "text/plain; charset=utf-8",
                     ".csv": "text/csv; charset=utf-8",
                     ".json": "application/json; charset=utf-8",
                     ".py": "text/plain; charset=utf-8",
                     ".svg": "image/svg+xml",
                     # Evidence attached to a draft: shown in the box, dragged into the post.
                     ".png": "image/png",
                     ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg",
                     ".gif": "image/gif",
                     ".webp": "image/webp"}
            suffix = doc.suffix.lower()
            ctype = kinds.get(suffix, "application/octet-stream")
            extra = {"Content-Security-Policy": DOC_SANDBOX_CSP} if suffix in (".html", ".htm", ".svg") else None
            self.send(200, doc.read_bytes(), ctype, extra_headers=extra)
            return
        if path in ("/icon-192.png", "/icon-512.png", "/favicon.ico"):
            name = {"/favicon.ico": "icon-192.png"}.get(path, path.lstrip("/"))
            icon = settings.PACKAGING / name
            if not icon.exists():
                icon = settings.PACKAGING / "icon.png"
            if not icon.exists():
                self.send(404, b"no icon built", "text/plain")
                return
            self.send(200, icon.read_bytes(), "image/png")
            return
        if path == "/setup":
            # The first-run page, and the one Settings links to for changing an
            # answer. Drawn fresh like the desk, so it always shows the file.
            # Loopback only, even in --lan mode: its buttons install software.
            if not self.local():
                self.send(403, b"setup is only open on this Mac", "text/plain")
                return
            import render_setup

            html = render_setup.render(states=setup_page.steps())
            html = html.replace("__DESK_KEY__", KEY).replace("__DESK_BOOT__", BOOT)
            self.send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/setup/state":
            if not self.keyed():
                self.json_out(403, {"error": "bad key"})
                return
            self.json_out(200, setup_page.state())
            return
        if path == "/api/setup/profile":
            if not self.local() or not self.keyed():
                self.json_out(403, {"error": "bad key"})
                return
            self.json_out(200, setup_page.get_profile())
            return
        if path in ("/", "/index.html"):
            if not BOARD.exists() or not setup_page.setup.CONFIG.exists():
                # A desk nobody has set up, or set up and never swept, has no
                # page to show. The setup page is the next thing either way.
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                html = rebuild()
            except Exception as exc:  # noqa: BLE001
                print(f"GET / render failed: {exc}", file=sys.stderr, flush=True)
                self.send(500, b"render failed", "text/plain")
                return
            # A finished run has been collected by this load, so clear it.
            # Otherwise the page reloads, sees "done" again, and reloads forever.
            with job_lock:
                if job["state"] == "done":
                    job.update(state="idle", message=last_refreshed() or f"Last refreshed {job['at']}")
            html = html.replace("__DESK_KEY__", KEY).replace("__DESK_BOOT__", BOOT)
            self.send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        self.send(404, b"not here", "text/plain")

    def do_POST(self) -> None:
        if not self.host_ok():
            self.send(421, b"misdirected", "text/plain")
            return
        if not self.origin_ok():
            self.json_out(403, {"error": "bad origin"})
            return
        path = self.path.split("?", 1)[0]
        if not self.keyed():
            self.json_out(403, {"error": "bad key"})
            return
        if path in ("/api/refresh", "/api/prep"):
            kind = path.rsplit("/", 1)[1]
            # A prep waits for a sweep already under way, background or not, and
            # starts on the board it leaves: killing it threw away its reading
            # and made the prep do the whole sweep again itself.
            if kind == "prep":
                preempt_scout()
            else:
                preempt_background_sweep()
            with job_lock:
                if job["state"] == "running" and job.get("kind") == "sweep":
                    if kind == "prep" and (job.get("job") in ("refresh", "delta")
                                           or (job.get("background") and job.get("job") != "prep")):
                        _queued_sweep[0] = "prep"
                        job["queued"] = "prep"
                        self.json_out(202, {"state": "running", "queued": "prep"})
                        return
                    self.json_out(409, dict(job))
                    return
            if lock_held():
                self.json_out(409, {"state": "running",
                                    "message": "a refresh or prep is already running"})
                return
            if signing_in():
                self.json_out(409, {"state": "signing_in",
                                    "message": "The sign-in is still going. Finish it "
                                               "first; the buttons come back when it is done."})
                return
            set_job("running", "Starting", background=False)
            threading.Thread(
                target=guarded(lambda: run_agent(kind, background=False), kind), daemon=True
            ).start()
            self.json_out(202, {"state": "running"})
            return
        if path == "/api/ask":
            body, err_code, err_payload = self._read_json_body(
                MAX_MEDIA_BODY, require_dict=True, bad_msg="unreadable question"
            )
            if err_code:
                self.json_out(err_code, err_payload)
                return
            ref = str(body.get("ref", ""))
            question = str(body.get("question", "")).strip()
            raw_images = body.get("images") if isinstance(body.get("images"), list) else []
            if not question and not raw_images:
                self.json_out(400, {"error": "no question"})
                return
            if not question and raw_images:
                question = "Inspect the attached screenshot(s) against this item."
            ticket, _ = find_subject(ref)
            if not ticket:
                self.json_out(404, {"error": f"nothing on the board matches {ref}"})
                return
            parent = str(body.get("parent", "")).strip()
            chosen = str(body.get("model", "")).strip()
            chosen = chosen if chosen in ask_model_ids() else ""
            ask_id = f"{int(time.time())}-{secrets.token_hex(3)}"
            saved_imgs = _save_ask_images(ask_id, raw_images)
            # Written before the reply goes back, so the card can find itself on
            # the very next poll rather than racing the worker for it.
            save_ask(
                {
                    "id": ask_id,
                    "ref": ref,
                    "question": question + (f" [+{len(saved_imgs)} image{'s' if len(saved_imgs) != 1 else ''}]" if saved_imgs else ""),
                    "asked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "state": "queued",
                    "model": chosen or ask_model(),
                }
                | ({"parent": parent} if parent else {})
                | ({"images": saved_imgs} if saved_imgs else {})
            )
            ahead = ask_queue.qsize()
            ask_queue.put((ask_id, ref, question, parent, chosen))
            if not ahead:
                ask_job("running", "Starting")
            self.json_out(202, {"state": "queued", "id": ask_id, "ahead": ahead})
            return
        if path == "/api/cancel":
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            ask_id = str(body.get("id", "")).strip()
            if not ask_id:
                self.json_out(400, {"error": "no question named"})
                return
            self.json_out(200, {"state": "cancelled", "how": cancel_ask(ask_id)})
            return
        if path == "/api/prefs":
            body, err_code, err_payload = self._read_json_body()
            if err_code:
                self.json_out(err_code, err_payload)
                return
            if not isinstance(body, dict):
                self.json_out(400, {"error": "prefs are a map"})
                return
            self.json_out(200, {"saved": save_prefs(body)})
            return
        if path == "/api/tick":
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            code, reply = tick_from_page(body)
            self.json_out(code, reply)
            return
        if path == "/api/act":
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            code, reply = act_on(body)
            self.json_out(code, reply)
            return
        if path == "/api/forget":
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            ident = str(body.get("id", ""))
            # Clear: one conversation by its ref, or all of them.
            if body.get("ref") or body.get("all") is True:
                self.json_out(200, {"forgot": clear_asks(str(body.get("ref") or ""))})
                return
            if not ident:
                self.json_out(400, {"error": "nothing named"})
                return
            gone = forget_ask(ident)
            if not gone:
                self.json_out(404, {"error": "no such question"})
                return
            self.json_out(200, {"forgot": gone})
            return
        if path == "/api/login":
            with job_lock:
                busy = dict(job) if (login_lock.locked() or (
                    job["state"] == "running" and job.get("kind") == "sweep")) else None
            if busy:
                self.json_out(202, busy)
                return
            set_job("signing_in", "Starting the sign-in")
            threading.Thread(
                target=guarded(lambda: start_login(fresh_key=True), "sign-in"), daemon=True
            ).start()
            self.json_out(202, {"state": "signing_in", "message": "Starting the sign-in"})
            return
        if path == "/api/check":
            # What Settings shows when the owner presses Test connections. Started in a
            # thread and collected from /api/status, because the real check
            # spends about 16 seconds starting a headless run to count its
            # tools, and holding the request open for that is how a page ends up
            # looking hung.
            threading.Thread(target=guarded(run_check, "check"), daemon=True).start()
            self.json_out(202, {"state": "checking"})
            return
        if path in ("/api/setup/run", "/api/setup/save", "/api/setup/gateway", "/api/setup/profile"):
            if not self.local():
                self.json_out(403, {"error": "setup is only open on this Mac"})
                return
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            if path.endswith("/run"):
                code, reply = setup_page.run(str(body.get("action", "")))
            elif path.endswith("/gateway"):
                code, reply = setup_page.connect_gateway(body)
            elif path.endswith("/profile"):
                code, reply = setup_page.save_profile(body)
            else:
                code, reply = setup_page.save_answers(body)
            self.json_out(code, reply)
            return
        if path == "/api/quick-edit":
            body, err_code, err_payload = self._read_json_body(MAX_MEDIA_BODY, require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            code, reply = quick_edit.run(body)
            if code == 200 and (reply.get("action") == "edit" or reply.get("undone")) and not reply.get("reload"):
                reply = {**reply, **drawn()}
            self.json_out(code, reply)
            return
        if path in ("/api/open-ai", "/api/open-cursor"):
            if not self.local():
                self.json_out(403, {"error": "opening external AI apps is only available on this Mac"})
                return
            body, err_code, err_payload = self._read_json_body(MAX_MEDIA_BODY, require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            code, reply = open_in_ai(body)
            self.json_out(code, reply)
            return
        if path == "/api/db-login":
            threading.Thread(
                target=guarded(start_db_login, "database sign-in"), daemon=True
            ).start()
            self.json_out(202, {"state": "running"})
            return
        if path == "/api/asana-status":
            # Set in Asana, pressed by the owner on one ticket. The only write to
            # Asana the desk makes, and asana_status.py is shaped so it can make
            # no other. Answered when Asana has, in twenty seconds or so; the
            # board moves with it and the page reloads on its own.
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            ref = str(body.get("ticket", "")).strip()
            if not ref:
                self.json_out(400, {"error": "say which ticket"})
                return
            try:
                got = asana_status.set_status(ref)
            except Exception as exc:  # noqa: BLE001
                print(f"/api/asana-status failed: {exc}", file=sys.stderr, flush=True)
                got = {"error": "could not update Asana status"}
            self.json_out(502 if got.get("error") else 200, got)
            return
        if path == "/api/calendar":
            # Read the calendar now. Collected from /api/status like the check,
            # since a read is a headless run of about forty seconds. A read that
            # finds something new rewrites state/calendar.json and the page
            # reloads on its own.
            with cal_lock:
                busy = cal["state"] == "running"
            if not busy:
                threading.Thread(target=read_calendar, daemon=True).start()
            self.json_out(202, {"state": "running"})
            return
        if path == "/api/scout":
            # Stage 1 delta check when the owner returns from copying a draft or
            # opening an Asana/Slack link, after an idle gap, or from Check now.
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            force = "force=1" in query.split("&")
            with scout_lock:
                busy = scout_state["state"] == "running"
            if not busy and (force or settings.auto_sweep_mins() > 0):
                threading.Thread(
                    target=lambda f=force: run_scout(force=f, interactive=True),
                    daemon=True,
                ).start()
            self.json_out(202, {"state": "checking"})
            return
        self.json_out(404, {"error": "not here"})


def local_server(port: int) -> ThreadingHTTPServer:
    """A page server reachable only from this Mac."""
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DESK_PORT)
    parser.add_argument(
        "--no-claim",
        action="store_true",
        help=f"do not write state/serve.json, so `{settings.command()} open` keeps "
        "pointing at the real desk. Implied on any port but the default.",
    )
    args = parser.parse_args()

    io_util.ensure_private_dir(settings.STATE_DIR)
    io_util.ensure_private_dir(settings.TMP_DIR)
    io_util.ensure_private_dir(settings.LOGS_DIR)
    for _ in range(ASK_WORKERS):
        threading.Thread(target=ask_worker, daemon=True).start()
    # Only the real desk reads the calendar on a timer. A preview on another
    # port would spend a run an hour for a page nobody is looking at.
    if args.port == DESK_PORT or settings.env("CALENDAR_LOOP"):
        threading.Thread(target=calendar_loop, daemon=True).start()
        threading.Thread(target=watch_grants, daemon=True).start()
        threading.Thread(target=scout_loop, daemon=True).start()

    # Claim the port before announcing the key. `serve.json` is how the terminal
    # command and the browser find this server, so a second copy started by hand
    # while launchd already holds the desk's port used to write its key there and then die on the bind,
    # leaving every URL in the file rejected by the server that is actually up.
    # Failing here says the real thing: one is already running.
    try:
        server = local_server(args.port)
    except OSError as exc:
        print(f"port {args.port} is taken, so this one stopped: {exc}", file=sys.stderr)
        print(f"{settings.desk_name()} is already being served. Open it with: {settings.command()} open",
              file=sys.stderr)
        return 1

    # `serve.json` is how the terminal command and the Dock icon find the desk,
    # so only the desk writes it. A second copy on another port (a preview while
    # working on the page, two of them side by side) used to overwrite the file
    # and point every `open` at itself, which outlives it: the file stays behind
    # when the spare is stopped and the command then holds a key no running server accepts.
    # `--no-claim` is for a spare that should be reachable but not findable.
    if args.port == DESK_PORT and not args.no_claim:
        io_util.atomic_write_text(
            settings.STATE_DIR / "serve.json",
            json.dumps({"port": args.port, "key": KEY, "started": time.time()}) + "\n",
            mode=0o600,
        )
    print(f"http://127.0.0.1:{args.port}/", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
