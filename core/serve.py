#!/usr/bin/env python3
"""Serve the desk page locally, so the page can do things a file:// page cannot.

Two jobs. It renders the page fresh whenever anything changes (serving cached
HTML + pre-compressed gzip bytes in <1ms when nothing moved), and it gives the
Refresh, Prep, Tick, and Ask buttons a local loopback server.

Local only. It binds to the loopback address and every call carries a key
generated at startup, so nothing else on the machine can start an agent run.

    python3 core/serve.py            start on 127.0.0.1 at the desk's port (8787 by default)
    python3 core/serve.py --port N   somewhere else
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import hmac
import importlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import agent
import asana_status
import board
import calendar_sync
from desk_watch import DeskWatch
import io_util
import keep
import mcp_server
import notify
import people
import quick_edit
import render
import render_desk
import render_desk_md
import scout
import serve_agent
import serve_ai
import serve_asks
import settings
import setup_page
import targets
import workspace_app
import release_updates
import tick

# Re-export symbols from the split modules so existing imports and tests keep working.
from serve_agent import (  # noqa: F401
    ANSI,
    AUTH_STOP,
    CONNECTION_LOST,
    CONNECTION_NOTE,
    CRED_INTERACTIVE_BACKOFF_SECS,
    CRED_TIMER_BACKOFF_SECS,
    DELTA_PROMPT_TAIL,
    GRANTS_EVERY_SECS,
    HUB_MCP_BASE,
    JOBS,
    KEY_NOTE,
    KEY_REFETCHES,
    KEY_REFUSED,
    MAX_LOCK_AGE_SECS,
    MID_STREAM,
    MID_STREAM_RESUMES,
    MODEL_STALL_SECS,
    PLAIN,
    PREP_CURRENT_TAIL,
    PREP_DELTA_TAIL,
    PREP_FRESH_MINS,
    PREP_TIMEOUT_SECS,
    RECONNECT_WAITS,
    REFRESH_SCOUTED_TAIL,
    RESUME_NOTE,
    SCOUT_MIN_GAP_SECS,
    STALL_SECS,
    STARTUP_GRACE_SECS,
    TIMEOUT_SECS,
    URL_IN,
    Ran,
    _age_mins,
    _cred_fetch_lock,
    _credential_ready_quiet,
    _ensure_mcp_servers_added,
    _last_cred_fetch_ts,
    _walk_logins,
    acquire_sweep_lock,
    agent_model,
    ask_job,
    asks_running,
    blockers,
    board_checked_at,
    cal,
    cal_lock,
    cancel_lock,
    cancelled,
    clear_live,
    connect_one,
    connection_lost,
    db_lock,
    db_state,
    failure_note,
    guarded,
    health,
    health_lock,
    job,
    job_lock,
    key_refused,
    last_refreshed,
    live,
    live_lock,
    live_view,
    lock_held,
    login_hint,
    login_lock,
    login_say,
    mmss,
    notes_waiting,
    plain_phrase,
    prep_plan,
    procs,
    read_calendar,
    read_events,
    refresh_db_state,
    refresh_plan,
    refused_why,
    resumable,
    run_agent,
    run_check,
    run_scout,
    run_stream,
    scout_lock,
    scout_state,
    set_job,
    set_live,
    signing_in,
    start_db_login,
    start_login,
    sync_status_info,
)
from serve_ai import AI_TARGETS, _launch_in_terminal, open_in_ai  # noqa: F401
from serve_asks import (  # noqa: F401
    ASK_NOTE_CAP,
    ASK_TIMEOUT_SECS,
    ASK_WORKERS,
    EARLIER_CAP,
    FOLLOW_KEEP,
    PREPARED_KEEP,
    PREPARED_SUMMARISE,
    _save_ask_images,
    act_on,
    ask_context,
    ask_item,
    ask_model,
    ask_model_ids,
    ask_queue,
    ask_worker,
    asks_lock,
    board_context,
    cancel_ask,
    chain_to,
    clear_asks,
    find_subject,
    followed,
    forget_ask,
    invalidate_asks_cache,
    load_asks,
    pending_asks,
    run_ask,
    save_ask,
    slim_prepared,
    trim_history,
)

ROOT = settings.REPO
KEY = secrets.token_urlsafe(16)
# Which server drew the page, without giving away the key.
BOOT = hashlib.blake2s(KEY.encode(), digest_size=4).hexdigest()
DESK_PORT = settings.port()
DESKTOP_MODE = hasattr(sys, "_dandori_home")

BOARD = settings.STATE_DIR / "board.json"
ASKS = settings.STATE_DIR / "asks.json"
LOCK = settings.STATE_DIR / "refresh.lock"


def icon_src(name: str) -> str:
    """The icon path with the file's own timestamp on it."""
    icon = settings.PACKAGING / name
    stamp = int(icon.stat().st_mtime) if icon.exists() else 0
    return f"/{name}?v={stamp}"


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
            {
                "src": icon_src("icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": icon_src("icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
        ],
    }


render_lock = threading.Lock()
_md_rendered_sig: tuple | None = None
_pending_rebuild: threading.Timer | None = None
_post_undo: dict[str, tuple] = {}
_renderer_sig: tuple | None = None
_html_cache: dict = {
    "key": None,
    "auth": None,
    "raw": "",
    "served": b"",
    "gzip": b"",
}
_RENDER_MODS = (
    "render",
    "render_dialogs",
    "render_milestone",
    "render_prioritize",
    "render_brief",
    "render_week",
    "render_path",
    "render_standup",
    "render_desk",
    "render_desk_md",
)


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def invalidate_render_cache() -> None:
    """Drop the in-memory HTML + gzip cache so the next load re-renders."""
    _html_cache["key"] = None
    _html_cache["auth"] = None
    _html_cache.pop("live", None)
    _html_cache.pop("live_key", None)
    _html_cache.pop("cards", None)


def _engine_sources() -> tuple:
    # Renderers import long-lived modules. Cross-version hot reload can break
    # every page until restart, even if the new files pass tests together.
    return tuple((p.name, _file_sig(p)) for p in sorted(settings.CORE.glob("*.py"))
                 if not p.name.startswith("render"))


_ENGINE_AT_BOOT = _engine_sources()


def _reload_renderers_if_changed() -> tuple[tuple[str, int, int], ...]:
    """Hot-reload `core/render*.py` in dependency order if any renderer file was
    edited on disk, returning the current renderer signature."""
    global _renderer_sig
    sig_items: list[tuple[str, int, int]] = []
    for p in sorted(settings.CORE.glob("render*.py")):
        try:
            st = p.stat()
            sig_items.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    sig = tuple(sig_items)
    if _renderer_sig is None:
        _renderer_sig = sig
        return sig
    if sig == _renderer_sig:
        return sig
    if _engine_sources() != _ENGINE_AT_BOOT:
        return _renderer_sig
    for mname in _RENDER_MODS:
        mod = sys.modules.get(mname)
        if mod is not None:
            importlib.reload(mod)
    _renderer_sig = sig
    invalidate_render_cache()
    return sig


def _render_cache_key(renderer_sig: tuple) -> tuple:
    return (
        render.revisions()[0],
        _file_sig(render.PREFS),
        _file_sig(settings.CONFIG),
        _file_sig(scout.SEEN),
        renderer_sig,
        settings.today().isoformat(),
        str(BOARD),
        str(ASKS),
        str(settings.OUTPUT_DIR),
    )


def _live_key(key: tuple) -> tuple:
    # Scout check timestamps drive the header in the exported HTML, but are
    # already delivered by /api/status and never change live card contents.
    return key[:3] + key[4:]


def _draw_snapshot(key: tuple, *, fragments_only: bool, force: bool = False) -> tuple[dict, str]:
    """Build the same parts for the initial page and any number of live tabs.

    Caller holds render_lock. Only reuse cards within a single workspace, day,
    rendering code version and settings generation. A later full-page request
    still writes the offline exports, even if the live snapshot is newer.
    """
    live_key = _live_key(key)
    prior = _html_cache.get("live_key")
    reuse = not force and prior and prior[1:] == live_key[1:]
    cards = render.CardCache(_html_cache.get("cards") if reuse else None)
    previous = _html_cache["live"]["parts"] if reuse else None
    data = board.load(BOARD, track_base=False)
    render_desk.load_asks(ASKS)
    glossed = render.apply_glossary(data, cache=cards)
    live: dict = {"stamp": key[0]}
    html = render_desk.render(glossed, live=live, fragments_only=fragments_only,
                              cache=cards, previous=previous)
    _html_cache.update(live_key=live_key, live=live, cards=cards, weeks={})
    return glossed, html


def _rebuild_unlocked(force: bool = False) -> tuple[str, bytes, bytes]:
    """Render desk.html + desk.md on cache miss and cache raw + served + gzip bytes.

    Caller must hold `render_lock`.
    """
    global _md_rendered_sig
    renderer_sig = _reload_renderers_if_changed()
    html_path = settings.OUTPUT_DIR / "desk.html"
    md_path = settings.OUTPUT_DIR / "desk.md"
    cache_key = _render_cache_key(renderer_sig)
    auth = (KEY, BOOT)

    if not force and _html_cache["key"] == cache_key and html_path.exists() and md_path.exists():
        if _html_cache["auth"] != auth:
            served = (
                _html_cache["raw"]
                .replace("__DESK_KEY__", KEY)
                .replace("__DESK_BOOT__", BOOT)
                .encode("utf-8")
            )
            packed = gzip.compress(served, 1) if len(served) > 1400 else b""
            _html_cache["auth"] = auth
            _html_cache["served"] = served
            _html_cache["gzip"] = packed if packed and len(packed) < len(served) else b""
        return _html_cache["raw"], _html_cache["served"], _html_cache["gzip"]

    io_util.ensure_private_dir(settings.OUTPUT_DIR)
    glossed, html_text = _draw_snapshot(cache_key, fragments_only=False, force=force)
    # The template may have sampled a newer stamp while rendering an older board.
    html_text = re.sub(r'data-stamp="[a-f0-9]+"', f'data-stamp="{cache_key[0]}"', html_text, count=1)
    io_util.atomic_write_text(html_path, html_text, mode=0o600)

    # Use the inputs from before the read. A concurrent write must invalidate
    # both pages, including an answer or calendar update without a board edit.
    md_sig = (cache_key[0], cache_key[2], *cache_key[4:])
    if force or not md_path.exists() or _md_rendered_sig != md_sig:
        render_desk_md.load_asks(ASKS)
        md_text = render_desk_md.render(glossed, people_loaded=True)
        io_util.atomic_write_text(md_path, md_text, mode=0o600)
        _md_rendered_sig = md_sig

    served = (
        html_text.replace("__DESK_KEY__", KEY)
        .replace("__DESK_BOOT__", BOOT)
        .encode("utf-8")
    )
    packed = gzip.compress(served, 1) if len(served) > 1400 else b""
    served_gzip = packed if packed and len(packed) < len(served) else b""
    _html_cache.update(
        key=cache_key,
        auth=auth,
        raw=html_text,
        served=served,
        gzip=served_gzip,
    )
    return html_text, served, served_gzip


def rebuild(force: bool = False) -> str:
    """Render the desk in-process (or serve from memory cache) and return raw HTML."""
    with render_lock, settings.render_session():
        raw, _, _ = _rebuild_unlocked(force=force)
        return raw


def rebuild_response(force: bool = False) -> tuple[bytes, bytes]:
    """Return `(served_html_bytes, precompressed_gzip_bytes)` under `render_lock`."""
    with render_lock, settings.render_session():
        _, served, served_gzip = _rebuild_unlocked(force=force)
        return served, served_gzip


def board_changes(known: dict) -> dict:
    """Compare against the browser's actual DOM, even after a missed response."""
    with render_lock, settings.render_session():
        key = _render_cache_key(_reload_renderers_if_changed())
        if _html_cache.get("live_key") != _live_key(key):
            _draw_snapshot(key, fragments_only=True)
        live = _html_cache["live"]
        parts = live["parts"]
        # Compare the week actually on screen. An attachment added next week
        # need not change a single byte in the default week. Never mutate the
        # shared snapshot used by other tabs.
        offset = known.get("_weekOffset")
        if type(offset) is int and offset and -52 <= offset <= 52:
            weeks = _html_cache["weeks"]
            if offset not in weeks:
                week = render_desk.week_html(board.load(BOARD, track_base=False), offset)
                rev = hashlib.blake2s(week.encode(), digest_size=10).hexdigest()
                if len(weeks) >= 4:
                    weeks.pop(next(iter(weeks)))
                weeks[offset] = (rev, week)
            parts = {**parts, "week": weeks[offset]}
        else:
            offset = 0
        stamp, board_stamp = render.stamps()
        if (stamp != live["stamp"] or key[2] != _file_sig(settings.CONFIG)
                or key[1] != _file_sig(render.PREFS)):
            # A concurrent writer won. Never acknowledge its version with older HTML.
            return {"retry": True}
        return {**live, "board": board_stamp, "order": list(parts), "weekOffset": offset,
                "parts": {k: pair for k, pair in parts.items() if known.get(k) != pair[0]}}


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
        folds = [k for k in now_set if k.startswith("fold-")]
        for k in folds[:-400]:
            now_set.pop(k, None)
        io_util.ensure_private_dir(render.PREFS.parent)
        io_util.atomic_write_text(
            render.PREFS,
            json.dumps(now_set, ensure_ascii=False, indent=1) + "\n",
            mode=0o600,
        )
        render.invalidate_prefs_cache()
        settings.invalidate_prefs_cache()
        with render_lock:
            invalidate_render_cache()
        return n


# What the status button on a job may do.
TICKS = {
    "done": lambda n, who, note: [n] + (["-n", note] if note else []),
    "sent": lambda n, who, note: [n, "--sent"] + (["-n", note] if note else []),
    "dropped": lambda n, who, note: [n, "--dropped"] + (["-n", note] if note else []),
    "waiting": lambda n, who, note: [n, "-w", who] + (["-n", note] if note else []),
    "mine": lambda n, who, note: [n, "--mine"],
    "undo": lambda n, who, note: [n, "--undo"],
    "posted": lambda n, who, note: [n] + (["-w", who] if who else []),
    "step": lambda n, who, note: [n],
}

# The fields a tick moves, so Undo can put exactly these back.
TICK_FIELDS = (
    "state",
    "state_at",
    "state_note",
    "waits_on",
    "hold",
    "closed_at",
    "sent_by_you",
    "draft",
    "drafts",
    "steps_done",
)


def _queue_rebuild() -> None:
    """Coalesce rapid clicks. A page load before the timer fires also fills the cache."""
    global _pending_rebuild
    if _pending_rebuild:
        _pending_rebuild.cancel()
    _pending_rebuild = threading.Timer(0.35, rebuild)
    _pending_rebuild.daemon = True
    _pending_rebuild.start()


def _move_reply(data: dict, ticket: dict, offset: int, previous: str) -> dict:
    reply = {"previous": previous, **drawn()}
    _queue_rebuild()
    try:
        render_desk.load_asks(ASKS)
        reply["views"] = render_desk.move_views(data, ticket, offset)
    except Exception as exc:
        # The save already succeeded. Never prompt the owner to post again.
        print(f"Could not redraw move: {exc}", file=sys.stderr, flush=True)
        reply["redraw"] = True
    return reply


def _move_number(value: str) -> bool:
    return len(value) <= 18 and value.isascii() and value.isdecimal()


def _page_job(number, compact):
    """Give Today one job and a guarded writer. Full desk needs the entire board."""
    if not compact or not getattr(sys, "_dandori_store", None):
        return board.load(BOARD), None
    owner = workspace_app.store()
    if owner.path.with_name("board.json") != BOARD:
        raise workspace_app.Conflict("Reopen the current workspace.")
    signature, data = owner.job_target(number)
    ticket, item = board.by_id(data, number)
    history = len(item.get("history") or [])

    def proposed():
        asana = ticket.get("asana") or {}
        return {k: asana[k] for k in ("status_should", "status_why") if k in asana}

    original = proposed()

    def save(reason):
        # The closure only accepts state from this verified job. No draft
        # contents, other ticket records or filenames cross back to the worker.
        board.prune_ticked(data)
        fields = {k: item[k] for k in TICK_FIELDS if k in item and k not in ("draft", "drafts")}
        receipts = [{k: d[k] for k in ("sent", "sent_at", "pending_reply") if k in d}
                    for d in board.drafts(item)]
        with board.locked():
            if owner._board_signature() != signature:
                raise workspace_app.Conflict("Board changed. Review the latest ticket.")
            status = proposed()
            owner.commit_job(signature, number, reason=reason, fields=fields, receipts=receipts,
                             append=(item.get("history") or [])[history:],
                             status=status if status != original else None)
    return data, save


def tick_from_page(body: dict) -> tuple[int, dict]:
    """Move one job from the page in-process under `render_lock`, matching `./core/tick.py`."""
    n = str(body.get("n", "")).strip()
    verb = str(body.get("verb", "done"))
    who = str(body.get("who", "")).strip()[:80]
    note = str(body.get("note", "")).strip()[:300]
    if not _move_number(n):
        return 400, {"error": "say which job and what happened to it"}
    if verb not in TICKS:
        return 400, {
            "error": f"this desk server does not know '{verb}' yet; restart it "
            "(launchctl kickstart -k gui/$UID/com.DANDORI.serve)"
        }
    if verb == "waiting" and not who:
        return 400, {"error": "say who it is with"}
    k = str(body.get("draft", "")).strip()
    if verb == "posted" and not _move_number(k):
        return 400, {"error": "say which draft went"}
    step_str = str(body.get("step", "")).strip()
    if verb == "step" and not _move_number(step_str):
        return 400, {"error": "say which step"}
    try:
        offset = max(-52, min(52, int(body.get("week", 0))))
    except (ValueError, TypeError):
        return 400, {"error": "which week?"}
    if verb == "undo" and body.get("before") is not None:
        return undo_tick(n, body["before"], offset, compact=body.get("compact") is True)

    with render_lock, settings.render_session():
        previous = render.stamp()
        compact = body.get("compact") is True
        if compact:
            expected = body.get("deliveryRevision")
            if not expected or expected != workspace_app.delivery_revision():
                return 409, {"error": "The board changed. Review the latest ticket first."}
        try:
            current, save = _page_job(n, compact)
        except ValueError as exc:
            return 409, {"error": str(exc)[:300]}
        if compact and expected != workspace_app.delivery_revision():
            return 409, {"error": "The board changed. Review the updated ticket."}
        ticket, item = board.by_id(current, n)
        if item is None:
            return 404, {"error": f"there is no job {n}"}
        if verb == "step":
            steps = [v for v in item.get("steps") or [] if isinstance(v, str)]
            position = int(step_str)
            if (not 1 <= position <= len(steps) or
                    ("stepRevision" in body and body["stepRevision"] != render.step_revision(steps[position-1]))):
                return 409, {"error": "The checklist changed. Review the updated step."}
        prior_status = posted_status = None
        before = {fld: copy.deepcopy(item.get(fld)) for fld in TICK_FIELDS if fld in item}
        if verb == "posted":
            if item.get("state") == "hold":
                return 409, {"error": "This job is on hold. Review the hold before recording a message."}
            drafts = board.drafts(item)
            if not 1 <= int(k) <= len(drafts) or not board.unsent(drafts[int(k) - 1]):
                return 409, {"error": "that draft is no longer open. Reload to see the latest ticket."}
            if body.get("board") and body["board"] != render.stamp(False):
                return 409, {"error": "the board changed. Reload before marking this draft."}
            asana = ticket.get("asana") or {}
            prior_status = (asana.get("status_should"), asana.get("status_why"))
        ok, err, after_data = tick.apply_move(
            [n],
            note=note if verb in ("done", "sent", "dropped", "waiting") else "",
            waiting=who if verb in ("waiting", "posted") else "",
            mine=(verb == "mine"),
            sent=(verb == "sent") or (verb == "posted" and bool(body.get("close"))),
            dropped=(verb == "dropped"),
            undo=(verb == "undo") or (verb == "step" and bool(body.get("off"))),
            draft=int(k) if verb == "posted" else None,
            step_num=int(step_str) if verb == "step" else None,
            data=current, save_job=save,
            native=workspace_app.store() if getattr(sys, "_dandori_store", None) else None,
            rebuild_fn=lambda: None,
            remind=True,
        )
        if not ok:
            return (409 if save else 500), {"error": err[-300:] or "tick failed"}

        ticket, after_item = board.by_id(after_data, n)
        said = {
            "done": f"{n} done",
            "sent": f"{n} sent",
            "dropped": f"{n} dropped",
            "waiting": f"{n} is with {who}",
            "mine": f"{n} is yours again",
            "undo": f"{n} is back with you",
            "step": f"Step {step_str} on {n} {'back to do' if body.get('off') else 'done'}",
        }.get(verb) or posted_said(n, item=after_item)
        reply: dict = {"said": said}
        if compact or (verb == "step" and before.get("state", "todo") == after_item.get("state", "todo")):
            if not compact:
                _queue_rebuild()
            reply.update(previous=previous, **drawn())
        else:
            reply.update(_move_reply(after_data, ticket, offset, previous))
        if verb == "step":
            if (
                render.item_state(after_item or {})["closed"]
                and before.get("state", "todo") == "todo"
            ):
                reply["closed"] = True
                reply["said"] = f"All steps done. {n} closed"
        if verb == "posted":
            reply["steps"] = ticked_steps(n, before.get("steps_done"), item=after_item)
            reply["status"] = render.item_state(after_item)
            asana = ticket.get("asana") or {}
            posted_status = (asana.get("status_should"), asana.get("status_why"))
            if (settings.auto_asana_status() and posted_status != prior_status
                    and asana_status.desired_owned_status(ticket)):
                # Let the six-second Undo expire before syncing this ticket.
                sync = threading.Timer(7, sync_owned_asana_bg, args=(str(ticket["id"]), posted_status))
                sync.daemon = True
                sync.start()
        # All moves use single-use server snapshots. Never echo a draft body
        # into the undo payload or let a stale tab overwrite a newer job.
        token = secrets.token_hex(16)
        _post_undo[n] = (token, before, prior_status, posted_status, _job_revision(after_item))
        if len(_post_undo) > 128:
            _post_undo.pop(next(iter(_post_undo)))
        reply["before"] = {"move": token}
    return 200, reply


def sync_owned_asana_bg(gid: str, posted_status: tuple) -> None:
    """A posted draft can only change its own ticket's status."""
    if not settings.auto_asana_status():
        return
    try:
        ticket = asana_status.find(board.load(BOARD, track_base=False), gid)
        asana = (ticket or {}).get("asana") or {}
        if posted_status != (asana.get("status_should"), asana.get("status_why")):
            return  # Undo or another edit superseded the request.
        if ticket and asana_status.desired_owned_status(ticket) == posted_status[0]:
            result = asana_status.set_status(gid)
            if result.get("error"):
                print(f"Asana status sync: {result['error']}", file=sys.stderr, flush=True)
            else:
                rebuild()
    except Exception as exc:
        print(f"Asana status sync: {exc}", file=sys.stderr, flush=True)


def ticked_steps(n: str, had, item: dict | None = None) -> list[int]:
    """Which of job `n`'s steps are done now that were not in `had`, 1-based."""
    if item is None:
        _, item = board.by_id(board.load(BOARD, track_base=False), n)
    had = had if isinstance(had, dict) else {}
    now = (item or {}).get("steps_done")
    now = now if isinstance(now, dict) else {}
    steps = [s for s in (item or {}).get("steps") or [] if isinstance(s, str)]
    return [k for k, text in enumerate(steps, 1) if text in now and text not in had]


def drawn() -> dict:
    """The stamps the board now has, computed in a single `stat()` pass."""
    full_stamp, board_stamp = render.stamps()
    return {"stamp": full_stamp, "board": board_stamp}


def posted_said(n: str, item: dict | None = None) -> str:
    """The toast after a Posted it press: where the job went, read back off the board."""
    if item is None:
        _, item = board.by_id(board.load(BOARD, track_base=False), n)
    st = render.item_state(item or {})
    if st["state"] == "waiting":
        return f"Posted. {n} is waiting on {st['who'] or 'them'}"
    if st["closed"]:
        return f"Posted. {n} is closed"
    left = sum(1 for d in board.drafts(item or {}) if board.unsent(d))
    return f"Posted. {left} more to send on {n}"


def _job_revision(item: dict) -> bytes:
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).digest()


def undo_tick(n: str, before: dict, offset: int = 0, *, compact=False) -> tuple[int, dict]:
    """Put a job back the way it was a moment ago in-process under `render_lock`."""
    if not isinstance(before, dict):
        return 400, {"error": "nothing to put back"}
    with render_lock, settings.render_session():
        previous = render.stamp()
        try:
            b, save = _page_job(n, compact)
        except ValueError as exc:
            return 409, {"error": str(exc)[:300]}
        ticket, item = board.by_id(b, n)
        if item is None:
            return 404, {"error": f"there is no job {n}"}
        saved = _post_undo.get(n)
        if (not saved or before != {"move": saved[0]}
                or _job_revision(item) != saved[4]):
            return 409, {"error": "This job has changed. Review the latest version before editing."}
        _, before, prior_status, posted_status, _ = saved
        if posted_status is not None:
            asana = ticket.get("asana") or {}
            keys = ("status_should", "status_why")
            if posted_status == tuple(asana.get(k) for k in keys):
                for key, value in zip(keys, prior_status):
                    if value is None:
                        asana.pop(key, None)
                    else:
                        asana[key] = value
        for fld in TICK_FIELDS:
            if fld in before:
                item[fld] = copy.deepcopy(before[fld])
            else:
                item.pop(fld, None)
        if item.get("state") not in board.OPEN_STATES + board.CLOSED_STATES:
            item["state"] = "todo"
        item.setdefault("history", []).append(
            {
                "at": board.now(),
                "state": item.get("state", "todo"),
                "note": "undone from the page",
            }
        )
        try:
            if save:
                save("undo")
            else:
                keep.keep("undo")
                board.save(b, BOARD)
        except ValueError as exc:
            return 409, {"error": str(exc)[:300]}
        _post_undo.pop(n, None)
        if not save:
            people.load(b)
        reply = {"said": f"{n} put back"}
        if compact:
            _queue_rebuild()
        else:
            reply.update(_move_reply(b, ticket, offset, previous))
    notify.sync_reminders_bg()
    return 200, reply


_activity_cache: dict = {"sig": None, "runs": []}
ACTIVITY_START_RE = re.compile(r"^=== (\d\d:\d\d):\d\d (refresh|delta|prep) on ")
ACTIVITY_END_RE = re.compile(
    r"^=== (refresh|delta|prep) ended after (\d+)s, (\d+) tool calls, exit (\d+)"
)


def recent_activity(limit: int = 5) -> list[dict]:
    """Extract the last `limit` completed runs from recent log files, cached by mtime."""
    logs_dir = settings.LOGS_DIR
    if not logs_dir.exists():
        return []
    files = sorted(
        (
            p
            for p in logs_dir.glob("*.log")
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
                        if not s or s.startswith(("[usage]", "[claude-code:", "`./core/check.py`", "check.py ")):
                            continue
                        if "check.py" in s and (
                            "nothing broken" in s.lower() or "passes" in s.lower()
                        ):
                            continue
                        clean_s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
                        clean_s = re.sub(r"`([^`]+)`", r"\1", clean_s)
                        if clean_s.startswith(("- ", "* ")):
                            bullets.append(clean_s[2:].strip()[:160])
                        elif not lead and not clean_s.endswith(":"):
                            lead = clean_s[:160]
                    label_map = {"delta": "Delta", "refresh": "Refresh", "prep": "Prep"}
                    when_lbl = cur["hm"] if day_str == today_iso else f"{day_str[5:]} {cur['hm']}"
                    runs.append(
                        {
                            "sort_key": f"{day_str} {cur['hm']}",
                            "when": when_lbl,
                            "kind": label_map.get(cur["kind"], cur["kind"].title()),
                            "took": int(m_end.group(2)),
                            "calls": int(m_end.group(3)),
                            "lead": lead,
                            "bullets": bullets[:3],
                        }
                    )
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


def calendar_loop() -> None:
    """Share the same single-flight reader as manual and preflight checks."""
    time.sleep(20)
    while True:
        try:
            if (not release_updates.draining() and workspace_app.legacy() and settings.auto_sweep_mins() > 0 and calendar_sync.due() and serve_agent.calendar_available()
                    and (scout.direct_calendar() or _credential_ready_quiet(agent.pick(), allow_fetch=False))):
                read_calendar()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


def scout_loop() -> None:
    """Catch up after approval even if a job was running when it landed."""
    wake = serve_agent.sync_wake
    while True:
        wake.wait(30)
        if release_updates.draining() or not workspace_app.legacy():
            wake.clear()
            continue
        try:
            if wake.is_set():
                if settings.auto_sweep_mins() <= 0:
                    wake.clear()
                    continue
                with job_lock:
                    busy = job["state"] in ("running", "signing_in")
                with scout_lock:
                    busy = busy or scout_state["state"] == "running"
                if busy or login_lock.locked() or lock_held():
                    time.sleep(3)
                    continue
                wake.clear()
                if serve_agent.calendar_available():
                    read_calendar(force=True)
                run_scout(force=True)
            elif scout.due(allow_full=serve_agent.can_reconcile()):
                run_scout()
        except Exception:
            traceback.print_exc()
            time.sleep(15)


def watch_grants() -> None:
    """Share the passive probe with Settings, even after a failed or finished job."""
    time.sleep(5)
    while True:
        if workspace_app.legacy():
            serve_agent.request_check()
        time.sleep(GRANTS_EVERY_SECS)


# Wire in-process callbacks into the split worker modules.
serve_agent.register_rebuild(rebuild)
serve_asks.register_tick_handler(tick_from_page)

MAX_JSON_BODY = 256 * 1024
MAX_MEDIA_BODY = 25 * 1024 * 1024
DOC_SANDBOX_CSP = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args) -> None:  # quiet: this runs behind an app icon
        pass

    def parse_request(self) -> bool:
        self._pending_body = False
        if not super().parse_request():
            return False
        # Reject ambiguous framing before dispatch. The desk accepts only
        # fixed-length JSON over loopback, never chunked request bodies.
        single = ("Host", "Origin", "Referer", "Sec-Fetch-Site", "X-Desk-Key", "Content-Length")
        length = self.headers.get("Content-Length", "0").strip()
        if (not self.local() or "Transfer-Encoding" in self.headers
                or any(len(self.headers.get_all(k, [])) > 1 for k in single)
                or not re.fullmatch(r"[0-9]{1,16}", length)
                or (self.command == "GET" and int(length))):
            self.send_header_error()
            return False
        self._pending_body = bool(int(length))
        return True

    def send_header_error(self) -> None:
        self.close_connection = True
        self.send(400, b"invalid request headers", "text/plain", extra_headers={"Connection": "close"})

    def _send_security_headers(self, extra_headers: dict[str, str] | None = None) -> None:
        if getattr(self, "_pending_body", False):
            # Never interpret a rejected request's unread body as the next request.
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if not extra_headers or "Content-Security-Policy" not in extra_headers:
            self.send_header("Content-Security-Policy",
                             "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; connect-src 'self'")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)

    def send_precompressed(
        self,
        code: int,
        body: bytes,
        gzip_body: bytes,
        ctype: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """Serve pre-compressed gzip bytes directly from the render cache when accepted."""
        if gzip_body and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gzip_body)))
            self.send_header("Vary", "Accept-Encoding")
            self._send_security_headers(extra_headers)
            self.end_headers()
            self.wfile.write(gzip_body)
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Vary", "Accept-Encoding")
        self._send_security_headers(extra_headers)
        self.end_headers()
        self.wfile.write(body)

    def send(
        self,
        code: int,
        body: bytes,
        ctype: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if (
            len(body) > 1400
            and ("text/" in ctype or "json" in ctype or "javascript" in ctype)
            and "gzip" in (self.headers.get("Accept-Encoding") or "")
        ):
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
        key = self.headers.get("X-Desk-Key")
        if key is None:
            # Legacy clients used the query string. Accept a single exact key.
            vals = parse_qs(self.path.partition("?")[2], keep_blank_values=True).get("k", [])
            if len(vals) != 1:
                return False
            key = vals[0]
        else:
            key = key.strip()
        return key.isascii() and hmac.compare_digest(key, KEY)

    def local(self) -> bool:
        client = self.client_address[0] if self.client_address else ""
        return client in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def own_hosts(self) -> tuple[str, ...]:
        port = self.server.server_address[1]
        return (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

    def host_ok(self) -> bool:
        return (self.headers.get("Host") or "").strip().lower() in self.own_hosts()

    def fetch_site_ok(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return site in ("", "none", "same-origin")

    def origin_ok(self) -> bool:
        if not self.fetch_site_ok():
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            return origin == f"http://{host}"
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            try:
                parsed = urlparse(referer)
            except ValueError:
                return False
            return parsed.scheme.lower() == "http" and parsed.netloc.lower() == host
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
            if length and len(raw) != length:
                return None, 400, {"error": bad_msg}
            self._pending_body = False
            body = json.loads(raw)
        except (ValueError, OSError, RecursionError):
            return None, 400, {"error": bad_msg}
        if require_dict and not isinstance(body, dict):
            return None, 400, {"error": "expected a map"}
        return body, 0, None

    def do_GET(self) -> None:
        if not self.host_ok():
            self.send(421, b"misdirected", "text/plain")
            return
        path = self.path.split("?", 1)[0]
        if path.startswith(("/api/", "/doc/")) and not self.origin_ok():
            self.json_out(403, {"error": "cross-site request blocked"})
            return
        artwork = re.fullmatch(r"/workspace-art/(kraken|ukiyoe|sakura|christmas)\.css", path)
        if artwork or path in ("/workspace", "/workspace.css", "/workspace.js", "/workspace-themes.css", "/ticket.js", "/ticket.css"):
            if not self.local() or not self.origin_ok():
                self.json_out(403, {"error": "Open the local app directly."})
                return
            suffix = path.partition(".")[2] or "html"
            types = {"html": "text/html", "css": "text/css", "js": "text/javascript"}
            if artwork:
                # Reuse only the original local image definitions. No font downloads
                # or delivery-specific page styles in Today.
                raw = (settings.STATIC / (artwork[1]+".css")).read_bytes()
                blob = b":root{" + raw.split(b":root{", 1)[1].split(b"}", 1)[0] + b"}"
            else:
                name = "workspace.html" if path == "/workspace" else path[1:]
                blob = (settings.STATIC / name).read_bytes()
            if suffix == "html":
                blob = blob.replace(b"__DESK_KEY__", KEY.encode())
                try:
                    identity = workspace_app.store().identity
                    if not re.fullmatch("[0-9a-f]{48}", identity):
                        raise ValueError("Invalid workspace identity")
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    self.json_out(503, {"error": "Workspace unavailable. Check local storage."})
                    return
                blob = blob.replace(b"__WORKSPACE_ID__", identity.encode())
            csp = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; "
                   "frame-ancestors 'none'; form-action 'none'; object-src 'none'")
            self.send(200, blob, types[suffix] + "; charset=utf-8", {"Content-Security-Policy": csp})
            return
        if path == "/health":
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
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = ""
            for bit in query.split("&"):
                if bit.startswith("ref="):
                    want = unquote(bit[4:])
            try:
                data = board.load(BOARD, track_base=False)
            except (OSError, ValueError) as exc:
                print(f"/api/events board.load failed: {exc}", file=sys.stderr, flush=True)
                self.json_out(500, {"error": "could not load board"})
                return
            row = next((t for t in data.get("tickets", []) if t.get("ref") == want), None)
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
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            try:
                offset = int(
                    next(
                        (b[7:] for b in query.split("&") if b.startswith("offset=")),
                        "0",
                    )
                )
                data = board.load(BOARD, track_base=False)
            except ValueError:
                self.json_out(400, {"error": "which week?"})
                return
            except OSError as exc:
                print(f"/api/week board.load failed: {exc}", file=sys.stderr, flush=True)
                self.json_out(500, {"error": "could not load board"})
                return
            # The selected week and the desk resolve names through the same
            # directory. Do not swap it in the middle of drawing a ticket.
            with render_lock, settings.render_session():
                week = render_desk.week_html(data, offset)
            self.send(200, week.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/thread":
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = next(
                (unquote(b[4:]) for b in query.split("&") if b.startswith("ref=")), ""
            )
            render.load_asks(ASKS)
            self.send(
                200,
                render.thread_html(want).encode("utf-8"),
                "text/html; charset=utf-8",
            )
            return
        if path == "/api/status":
            # Sample before reading status so a concurrent write cannot be
            # acknowledged with a cursor newer than the data on screen.
            observer = getattr(self.server, "desk_watch", None)
            cursor = observer.generation if observer and observer.thread.is_alive() else None
            with job_lock:
                state = dict(job)
            runs = live_view()
            sweep = runs.pop("sweep", None)
            if sweep and state.get("kind") == "sweep":
                state.update(sweep)
                if state.get("state") not in ("running", "done", "failed"):
                    state["state"] = "running"
            seen = scout.load_seen(status_only=True)
            sync_lbl, sync_tone = sync_status_info(seen=seen)
            if state.get("state") == "idle" and (
                state.get("message") or "Last refreshed"
            ).startswith(
                ("Last refreshed", "Up to date", "Checked ", "Stale ", "Never checked")
            ):
                state["message"] = sync_lbl or state["message"]
            state["sync_tone"] = sync_tone
            state["sync_label"] = sync_lbl
            seen_cal = calendar_sync.seen_at()
            state["cal_checked_at"] = seen_cal
            state["cal_ago"] = calendar_sync.ago(seen_cal) if seen_cal else ""
            state["live"] = runs
            state["asks"] = pending_asks()
            with health_lock:
                state["repair"] = dict(serve_agent.repair)
                if health["state"] != "cold":
                    state["health"] = dict(health, rows=list(health["rows"]))
            with cal_lock:
                state["calendar"] = dict(cal)
            with scout_lock:
                state["scout"] = dict(scout_state)
            with db_lock:
                state["db"] = dict(db_state)
            if not self.keyed():
                state["repair"].pop("url", None)
                state.pop("url", None)
            state["auto_mins"] = settings.auto_sweep_mins()
            now = settings.now()
            state["in_hours"] = now.weekday() < 5 and 8 <= now.hour < 20
            plan = calendar_sync.check_receipt(now, state["calendar"], state["auto_mins"] > 0)
            state["watching_notes"] = bool(plan["waiting"])
            state["cal_next"] = plan["next"]
            state["notes_pending"] = serve_agent.pending_documents(BOARD, now)
            note_status = serve_agent.note_status(state["notes_pending"])
            if note_status:
                state.update(sync_label=note_status, sync_tone="warn")
            state["change"] = notify.activity_summary()
            state["live_parts"] = True
            if cursor is not None and self.keyed():
                state["desk_cursor"] = cursor
            state["desktop"] = DESKTOP_MODE
            state["ai_targets"] = list(AI_TARGETS)
            if (self.keyed() and self.headers.get("X-Desk-Key")
                    and parse_qs(urlparse(self.path).query).get("install") == ["1"]):
                state["can_restart"] = release_updates.can_stop()
            state["service_api"] = 4  # Compared by the hot-reloaded Settings UI.
            state["calendar_late"] = plan["behind"]
            if state["calendar_late"] or state["calendar"]["state"] == "failed":
                state.update(sync_label="Calendar behind", sync_tone="warn")
            interruption = serve_agent.sync_interruption(state, state["scout"])
            if interruption:
                state.update(sync_label=interruption, sync_tone="warn")
            checked_raw = max(board_checked_at(), str(seen.get("verified_clean_at") or ""))
            checked_dt = scout._parse_iso(checked_raw)
            state["checked_epoch"] = int(checked_dt.timestamp()) if checked_dt else 0
            attempt = scout._parse_iso(str(seen.get("checked_at") or ""))
            last_attempt = max(state["checked_epoch"], int(attempt.timestamp()) if attempt else 0)
            state["next_epoch"] = max(last_attempt + state["auto_mins"] * 60,
                                      int(state["scout"].get("retry_after") or 0))
            full_stamp, board_stamp, state["shell"] = render.revisions()
            state["stamp"] = full_stamp
            state["board"] = board_stamp
            state["boot"] = BOOT
            state["version"] = settings.version_label()
            self.json_out(200, state)
            return
        if path == "/api/context":
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            qparts = {
                b.split("=", 1)[0]: unquote(b.split("=", 1)[1])
                for b in query.split("&")
                if "=" in b
            }
            ref = qparts.get("ref") or "board"
            try:
                draft_num = int(qparts.get("draft") or "0")
            except ValueError:
                self.json_out(400, {"error": "Invalid draft number."})
                return
            include_db = qparts.get("db") in ("1", "true", "yes")
            if not self.keyed():
                self.json_out(403, {"error": "bad key"})
                return
            try:
                md = mcp_server.build_context_bundle(ref, draft_num=draft_num, include_db=include_db)
            except ValueError as exc:
                self.json_out(400, {"error": str(exc)})
                return
            self.json_out(200, {"markdown": md, "ref": ref})
            return
        if path == "/api/activity":
            seen_cal = calendar_sync.seen_at()
            last_full = scout.last_full_refresh_at()
            full_dt = scout._parse_iso(last_full)
            full_lbl = ""
            if full_dt is not None:
                now_dt = settings.now()
                full_lbl = (
                    full_dt.strftime("today %H:%M")
                    if full_dt.date() == now_dt.date()
                    else settings.format_day(full_dt, "%-d %b %H:%M")
                )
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
            kinds = {
                ".pdf": "application/pdf",
                ".html": "text/html; charset=utf-8",
                ".htm": "text/html; charset=utf-8",
                ".md": "text/markdown; charset=utf-8",
                ".txt": "text/plain; charset=utf-8",
                ".csv": "text/csv; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".py": "text/plain; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".webp": "image/webp",
            }
            suffix = doc.suffix.lower()
            ctype = kinds.get(suffix, "application/octet-stream")
            extra = (
                {"Content-Security-Policy": DOC_SANDBOX_CSP}
                if suffix in (".html", ".htm", ".svg")
                else None
            )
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
            if not self.local():
                self.send(403, b"setup is only open on this Mac", "text/plain")
                return
            import render_setup

            html = render_setup.render(states=setup_page.steps())
            html = html.replace("__DESK_KEY__", KEY).replace("__DESK_BOOT__", BOOT)
            self.send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/setup/state":
            if not self.local() or not self.keyed():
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
        if path in ("/", "/index.html", "/desk"):
            # A redirect without a fragment preserves links to individual jobs.
            self.send_response(302)
            self.send_header("Location", "/workspace")
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            self.end_headers()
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
        if path in ("/api/workspace/watch", "/api/desk/watch"):
            # Passive waiters must never prevent an update or a clean quit.
            if not self.local() or not self.headers.get("X-Desk-Key"):
                self.json_out(403, {"error": "Local session required."})
                return
            body, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
            elif path == "/api/desk/watch":
                observer = getattr(self.server, "desk_watch", None)
                if not observer or not observer.thread.is_alive():
                    self.json_out(503, {"error": "Use periodic checks."})
                else:
                    self.json_out(*observer.wait(body.get("after")))
            else:
                self.json_out(*workspace_app.watch(body))
            return
        if path == "/api/updates":
            if not self.local() or not self.headers.get("X-Desk-Key"):
                self.json_out(403, {"error": "Local session required."})
                return
            body, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
                return
            try:
                self.json_out(200, release_updates.command(body))
            except ValueError as exc:
                self.json_out(409, {"error": str(exc)})
            return
        if path != "/api/desktop/quit":
            with release_updates.operation() as allowed:
                if not allowed:
                    self.json_out(503, {"error": "Restarting DANDORI. Reopen the new version."})
                    return
                self._action(path)
        else:
            self._action(path)

    def _action(self, path):
        if path == "/api/workspace":
            if not self.local() or not self.headers.get("X-Desk-Key"):
                self.json_out(403, {"error": "Local session required."})
                return
            body, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
            else:
                self.json_out(*workspace_app.dispatch(body, DESKTOP_MODE))
            return
        if path == "/api/desktop/quit" and DESKTOP_MODE:
            if not self.local() or not self.headers.get("X-Desk-Key"):
                self.json_out(403, {"error": "Local session required."})
                return
            _, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
                return
            if not release_updates.begin_shutdown():
                self.json_out(409, {"error": "Save open edits, finish or cancel sign-in, and wait for active work."})
                return
            try:
                self.json_out(202, {"state": "stopping"})
            finally:
                self.close_connection = True
                self.server.shutdown()
            return
        if path in ("/api/refresh", "/api/prep", "/api/login", "/api/check", "/api/db-login",
                    "/api/calendar", "/api/scout"):
            # Older clients post {}. Consume it before reusing this HTTP connection.
            _, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
                return
        if path in ("/api/refresh", "/api/prep"):
            kind = path.rsplit("/", 1)[1]
            self.json_out(*serve_agent.request_sweep(kind))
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
            ask_row = {
                "id": ask_id,
                "ref": ref,
                "question": question
                + (
                    f" [+{len(saved_imgs)} image{'s' if len(saved_imgs) != 1 else ''}]"
                    if saved_imgs
                    else ""
                ),
                "asked_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "state": "queued",
                "model": chosen or ask_model(),
            }
            if parent:
                ask_row["parent"] = parent
            if saved_imgs:
                ask_row["images"] = saved_imgs
            save_ask(ask_row)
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
        if path == "/api/changes":
            known, code, error = self._read_json_body(require_dict=True)
            if code:
                self.json_out(code, error)
                return
            self.json_out(200, board_changes(known))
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
            try:
                code, reply = tick_from_page(body)
            except OSError:
                # A crash after atomic rename can lose just the receipt. A
                # client must re-read the board before considering a retry.
                code, reply = 503, {"error": "Could not confirm the change. Check the updated job before trying again."}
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
            values = parse_qs(urlparse(self.path).query, keep_blank_values=True).get("target")
            if values is not None:
                allowed = {"account", *serve_agent.connection_targets()}
                if agent.DB:
                    allowed.add(agent.DB)
                if len(values) != 1 or values[0] not in allowed:
                    self.json_out(400, {"error": "Unknown connection."})
                    return
                target = values[0]
                with health_lock:
                    if login_lock.locked() or serve_agent.repair["state"] == "signing_in":
                        self.json_out(409, {"error": "Sign-in already in progress."})
                        return
                    serve_agent.repair.update(state="signing_in", target=target,
                                              message="Checking the connection…", url="")
                threading.Thread(target=serve_agent.connect_target, args=(target,), daemon=True).start()
                self.json_out(202, {"state": "signing_in", "target": target})
                return
            with job_lock:
                busy = (
                    dict(job)
                    if (
                        login_lock.locked()
                        or (job["state"] == "running" and job.get("kind") == "sweep")
                    )
                    else None
                )
            if busy:
                self.json_out(202, busy)
                return
            set_job("signing_in", "Starting the sign-in")
            threading.Thread(
                target=guarded(lambda: start_login(fresh_key=True), "sign-in"),
                daemon=True,
            ).start()
            self.json_out(202, {"state": "signing_in", "message": "Starting the sign-in"})
            return
        if path == "/api/check":
            quiet = parse_qs(urlparse(self.path).query).get("quiet") == ["1"]
            serve_agent.request_check(deep=not quiet)
            self.json_out(202, {"state": "checking"})
            return
        if path in (
            "/api/setup/run",
            "/api/setup/save",
            "/api/setup/gateway",
            "/api/setup/profile",
        ):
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
            body, err_code, err_payload = self._read_json_body(
                MAX_MEDIA_BODY, require_dict=True
            )
            if err_code:
                self.json_out(err_code, err_payload)
                return
            if body.get("workspace") and not (body.get("history") or body.get("clear_history") or body.get("undo")):
                if body.get("deliveryRevision") != workspace_app.delivery_revision():
                    self.json_out(409, {"error": "This ticket changed. Reopen it before editing."})
                    return
            code, reply = quick_edit.run(body)
            if (
                code == 200
                and (reply.get("action") == "edit" or reply.get("undone"))
                and not reply.get("reload")
            ):
                reply = {**reply, **drawn()}
            self.json_out(code, reply)
            return
        if path in ("/api/open-ai", "/api/open-cursor"):
            if not self.local():
                self.json_out(
                    403,
                    {"error": "opening external AI apps is only available on this Mac"},
                )
                return
            body, err_code, err_payload = self._read_json_body(
                MAX_MEDIA_BODY, require_dict=True
            )
            if err_code:
                self.json_out(err_code, err_payload)
                return
            if path == "/api/open-cursor":
                body["target"] = "cursor"
            code, reply = open_in_ai(body)
            self.json_out(code, reply)
            return
        if path == "/api/db-login":
            threading.Thread(
                target=guarded(serve_agent.reconnect_database, "database sign-in"), daemon=True
            ).start()
            self.json_out(202, {"state": "running"})
            return
        if path == "/api/asana-status":
            body, err_code, err_payload = self._read_json_body(require_dict=True)
            if err_code:
                self.json_out(err_code, err_payload)
                return
            ref = str(body.get("ticket", "")).strip()
            if not ref:
                self.json_out(400, {"error": "say which ticket"})
                return
            try:
                if body.get("preview") or "expectedStatus" in body:
                    if body.get("deliveryRevision") != workspace_app.delivery_revision():
                        self.json_out(409, {"error": "Review the latest ticket before updating Asana."})
                        return
                    ticket = asana_status.find(board.load(BOARD, track_base=False), ref)
                    target = asana_status.desired_owned_status(ticket) if ticket else ""
                    if not target:
                        self.json_out(200, {"message": "No status change is available for this assigned ticket."})
                        return
                    if body.get("preview"):
                        self.json_out(200, {"target": target, "current": ticket["asana"].get("status"),
                                            "gid": str(ticket.get("id") or "")})
                        return
                    if body.get("expectedStatus") != target or body.get("gid") != str(ticket.get("id") or ""):
                        self.json_out(409, {"error": "The proposed status changed. Review it again."})
                        return
                    got = asana_status.set_status(ref, expected=(body["gid"], target))
                else:
                    got = asana_status.set_status(ref)
            except Exception as exc:  # noqa: BLE001
                print(f"/api/asana-status failed: {exc}", file=sys.stderr, flush=True)
                got = {"error": "could not update Asana status"}
            self.json_out(502 if got.get("error") else 200, got)
            return
        if path == "/api/calendar":
            with cal_lock:
                busy = cal["state"] == "running"
            if not busy:
                threading.Thread(target=read_calendar, kwargs={"force": True}, daemon=True).start()
            self.json_out(202, {"state": "running"})
            return
        if path == "/api/scout":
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


def local_server(port: int, *, native=False):
    """A page server reachable only on this device."""
    if native and getattr(sys, "_dandori_store", None):
        from native_http import NativeHTTPServer
        return NativeHTTPServer(port, Handler, KEY, workspace_app.store().identity)
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(*, desktop_ready=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DESK_PORT)
    parser.add_argument(
        "--no-claim",
        action="store_true",
        help=f"do not write state/serve.json, so `{settings.command()} open` keeps "
        "pointing at the real desk. Implied on any port but the default.",
    )
    args = parser.parse_args([] if desktop_ready else None)
    managed_native = False
    if not desktop_ready and not args.no_claim and args.port == DESK_PORT:
        import native_runtime
        managed_native = native_runtime.activate()

    io_util.ensure_private_dir(settings.STATE_DIR)
    io_util.ensure_private_dir(settings.TMP_DIR)
    io_util.ensure_private_dir(settings.LOGS_DIR)
    try:
        # The desktop can coexist with a source checkout using the default port.
        try:
            server = local_server(args.port, native=bool(desktop_ready) or managed_native)
        except OSError:
            if not desktop_ready:
                raise
            server = local_server(0, native=True)
            os.environ["DANDORI_PORT"] = str(server.server_port)
    except OSError as exc:
        print(f"port {args.port} is taken, so this one stopped: {exc}", file=sys.stderr)
        print(
            f"{settings.desk_name()} is already being served. Open it with: {settings.command()} open",
            file=sys.stderr,
        )
        return 1

    workspace_app.init()
    for _ in range(ASK_WORKERS):
        threading.Thread(target=ask_worker, daemon=True).start()
    if args.port == DESK_PORT or settings.env("CALENDAR_LOOP"):
        threading.Thread(target=workspace_app.run, daemon=True).start()
        threading.Thread(target=calendar_loop, daemon=True).start()
        threading.Thread(target=watch_grants, daemon=True).start()
        threading.Thread(target=scout_loop, daemon=True).start()

    if args.port == DESK_PORT and not args.no_claim:
        io_util.atomic_write_text(
            settings.STATE_DIR / "serve.json",
            json.dumps({"port": server.server_port, "key": KEY, "started": time.time()}) + "\n",
            mode=0o600,
        )
    if not desktop_ready:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)

    try:
        with DeskWatch(lambda: settings.STATE_DIR, workspace_app.delivery_changed) as observer:
            server.desk_watch = observer
            if desktop_ready:
                desktop_ready(server.server_port)
                release_updates.run_host(server)
            else:
                server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
