"""Workspace commands, reviewed source setup and a durable, model-free scheduler."""
from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
from datetime import datetime

import connector_auth
import connectors
import settings
import meeting_book
from workspace_store import Store, Conflict, digest, delivery_theme

_lock = threading.RLock()
_wake = threading.Event()
_watchers = threading.BoundedSemaphore(6)
_store = None
_previews = OrderedDict()
_answers = OrderedDict()
_inflight = set()
_tokens = {}


def init():
    """Keep provisioned bearer credentials out of all subsequent child environments."""
    for name in list(os.environ):
        if re.fullmatch("DANDORI_MCP_[A-Z][A-Z0-9_]*_TOKEN", name):
            _tokens[name] = os.environ.pop(name)


def store():
    global _store
    with _lock:
        if not _store or _store.path.parent != settings.STATE_DIR:
            if getattr(sys, "_dandori_store", None):
                from native_store import NativeStore
                _store = NativeStore(settings.STATE_DIR)
            else:
                _store = Store(settings.STATE_DIR)
            _previews.clear()
            _answers.clear()
        return _store


def current_native_store():
    """Read an already running native owner without initializing a database."""
    current = _store
    if getattr(current, "backend", None) == "rust" and current.path.parent == settings.STATE_DIR:
        return current
    return None


def shutdown():
    global _store
    with _lock:
        if hasattr(_store, "close"):
            _store.close()
        _store = None


def delivery_changed(*, board_changed):
    """Wake the scheduler even with no open tab, then invalidate live views."""
    if board_changed:
        _wake.set()
    with _lock:
        current = _store
    if hasattr(current, "delivery_changed"):
        current.delivery_changed()


def legacy():
    return settings.CONFIG.is_file() and (settings.STATE_DIR / "board.json").is_file()


def catalog():
    entries = {}
    for key, value in sorted(os.environ.items()):
        match = re.fullmatch("DANDORI_MCP_([A-Z][A-Z0-9_]{0,47})_(ENDPOINT|OAUTH)", key)
        if not match:
            continue
        aid = match[1].lower()
        try:
            url = value if match[2] == "ENDPOINT" else json.loads(value)["endpoint"]
            cfg = connectors.validate({"id": aid, "endpoint": url})
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        entries[aid] = dict(cfg, oauth=match[2] == "OAUTH")
    if os.getenv("DANDORI_MANAGED") != "1":
        folder = settings.CLIENT_DIR / "connections"
        if folder.is_dir() and not folder.is_symlink():
            for path in sorted(folder.glob("*.json")):
                if path.stem in entries:
                    continue
                try:
                    url = json.loads(connector_auth.profile(path.stem))["endpoint"]
                    connector_auth._config(path.stem, url)
                    entries[path.stem] = {"id": path.stem, "endpoint": url, "oauth": True}
                except (ValueError, TypeError, KeyError, OSError, RecursionError):
                    continue
    # Optional administrator-provided mappings let a team onboard without
    # editing tool arguments. Profiles never contain or convey credentials.
    for aid, entry in entries.items():
        path = settings.CLIENT_DIR / "connections" / (aid + ".reads.json")
        if os.getenv("DANDORI_MANAGED") == "1" or path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            if not path.is_file() or path.stat().st_size > 65536:
                continue
            profile = connectors.validate(json.loads(path.read_text(encoding="utf-8")))
            if (profile["id"], profile["endpoint"]) == (aid, entry["endpoint"]):
                entry["capabilities"] = profile["capabilities"]
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    return entries


def resolve_token(aid, endpoint):
    prefix = "DANDORI_MCP_" + aid.upper()
    if connector_auth.profile(aid):
        return connector_auth.resolver(aid, endpoint)
    if os.getenv(prefix + "_ENDPOINT") == endpoint:
        return _tokens.get(prefix + "_TOKEN") or os.getenv(prefix + "_TOKEN", "")
    return ""


def _fetch(cfg, feature, cursor=None):
    owner = store()
    return connectors.fetch(cfg, feature, cursor, resolve_token=resolve_token,
                            normalize=getattr(owner, "normalize", None),
                            protocol=owner.protocol if getattr(owner, "backend", None) == "rust" else None)


def sync(s, job):
    try:
        result = _fetch(json.loads(job["config"]), job["feature"], job["cursor"])
    except connectors.ConnectorError as ex:
        return s.finish(job, int(time.time()), error=ex)
    except Exception:
        return s.finish(job, int(time.time()), error=ValueError("Read failed"))
    return s.finish(job, int(time.time()), result=result)


def _worker(s, job):
    try:
        import release_updates
        with release_updates.operation() as allowed:
            if not allowed:
                return
            changed = sync(s, job)
        if not changed:
            return
        _, prefs = s.current_preferences()
        if prefs["alerts"] and (not prefs["quiet"] or 8 <= datetime.now().hour < 20):
            import notify
            # No provider names, titles or message excerpts on the lock screen.
            topic = {"meetings": "Meeting notes", "chat": "Replies", "calendar": "Calendar",
                     "reviews": "Reviews", "work": "Work", "knowledge": "Knowledge"}.get(job["feature"], "Today")
            noun = "update" if changed == 1 else "updates"
            notify.send_notification("DANDORI", f"{topic} · {changed} {noun} to review.", sound="")
    except Exception as ex:
        logging.warning("Background sync interrupted (%s)", type(ex).__name__)


def run():
    """Bound fan-out and keep one provider outage from delaying the next source."""
    from concurrent.futures import ThreadPoolExecutor
    import release_updates
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="workspace")
    tasks = set()
    while True:
        delay = 25
        _wake.clear()
        try:
            tasks = {t for t in tasks if not t.done()}
            if (settings.STATE_DIR / "workspace.sqlite3").is_file():
                s = store()
                # The read-only assistant bridge also needs a current projection
                # while no Today tab is open. A failed mirror never blocks other accounts.
                with release_updates.operation() as allowed:
                    if not allowed:
                        return
                    try:
                        s.shadow(settings.STATE_DIR / "board.json")
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        logging.warning("Delivery projection delayed (%s)", type(exc).__name__)
                    try:
                        meeting_book.remember(s)
                    except Exception as exc:
                        logging.warning("Speaking copy delayed (%s)", type(exc).__name__)
                    available = 3 - len(tasks)
                    if available:
                        jobs, due = s.schedule(int(time.time()), available)
                        for job in jobs:
                            future = pool.submit(_worker, s, job)
                            tasks.add(future)
                            future.add_done_callback(lambda _: _wake.set())
                        # A full pool wakes on completion. Avoid busy polling
                        # when another read is already due but has to wait.
                        if due is not None and len(tasks) < 3:
                            delay = min(delay, max(0.1, due - time.time()))
        except Exception as ex:
            logging.warning("Workspace scheduler retry (%s)", type(ex).__name__)
        _wake.wait(delay)


def _selection(body):
    entry = catalog().get(body.get("account"))
    if not entry:
        raise ValueError("Choose a server approved for this installation.")
    return entry["id"], entry["endpoint"]


def _preview(s, body):
    aid, url = _selection(body)
    label = body.get("label")
    feature = body.get("feature")
    if not isinstance(label, str) or not label.strip() or len(label) > 60 or feature not in connectors.CAPABILITIES:
        raise ValueError("Choose a feature and a short name.")
    cfg = connectors.validate({"id": aid, "endpoint": url, "capabilities": {feature: body["binding"]}})
    current = s.connection(aid, feature)
    result = _fetch(cfg, feature)
    items = result["items"]
    token = secrets.token_urlsafe(24)
    with _lock:
        while len(_previews) >= 4:
            _previews.popitem(last=False)
        _previews[token] = (time.monotonic(), s.path, cfg, feature, label, digest(result),
                             current["generation"] if current else None)
    return {"sample": [str(item["title"])[:160] for item in items[:3]],
            "count": len(items), "token": token, "replace": current["label"] if current else ""}


def _accept(s, body, now):
    with _lock:
        preview = _previews.pop(body.get("token"), None)
    if not preview or preview[1] != s.path or time.monotonic()-preview[0] > 300:
        raise Conflict("Preview expired. Test this connection again.")
    _, _, cfg, feature, label, signature, old = preview
    result = _fetch(cfg, feature)
    if signature != digest(result):
        raise Conflict("The source changed. Review a new sample.")
    s.connect(cfg, feature, label, result, old, now)
    with _lock:
        _answers.clear()
    _wake.set()


def _ask(s, body):
    import workspace_ai
    question = body.get("question")
    if getattr(s, "backend", None) == "rust":
        review = s.today(body, int(time.time()))
        rev, prefs, request = review["profile"], review["access"], review["packet"]
        record = None
    else:
        request = None
        rev, prefs, item = s.evidence(body["id"])
        if prefs["ai"] != "claude-code" or body.get("approved") is not True:
            raise ValueError("Choose Claude Code and review what you are sharing.")
        if not isinstance(question, str) or not 0 < len(question.strip()) <= 3000:
            raise ValueError("Enter a question, up to 3,000 characters.")
        if (item["revision"] != body["revision"] or item["edit"] != body.get("edit")
                or body.get("profile", rev) != rev):
            raise Conflict("Check the latest evidence before asking.")
        record = {k: item[k] for k in ("id","revision","title","text","author","url","updated_at","status","feature")
                  if k in item}
    # Cache only identical sanitized requests under the same workspace and role.
    key = digest([s.identity, rev, prefs, request or workspace_ai._request(record, prefs["role"], question)])
    with _lock:
        if key in _inflight:
            raise Conflict("This request is already running.")
        cached = _answers.get(key)
        if cached:
            return {"answer": cached, "cached": True}
        _inflight.add(key)
    try:
        if request is None:
            answer = workspace_ai.summarize(record, prefs["role"], question)
        else:
            answer = workspace_ai.summarize(record, prefs["role"], question, request)
        if request is not None:
            s.today({"action":"confirm","id":body["id"],"stamp":review["stamp"]}, int(time.time()))
        else:
            if item["source"] == "desk":
                s.shadow(settings.STATE_DIR / "board.json")
            latest_rev, latest_prefs, latest = s.evidence(body["id"])
            if latest_rev != rev or latest_prefs != prefs or latest != item:
                raise Conflict("The source or permissions changed. Review the new version.")
        with _lock:
            if len(_answers) >= 20:
                _answers.popitem(last=False)
            _answers[key] = answer
        return {"answer": answer, "cached": False}
    finally:
        with _lock:
            _inflight.discard(key)


def _delivery_revision(s, signature, day):
    # Include the workspace and local date. Activity, scripts and milestones
    # can all change without an open job changing its SQLite revision.
    return digest([s.identity, signature, day])[:24] if signature else None


def delivery_revision():
    owner = store()
    return _delivery_revision(owner, owner._board_signature(), settings.today().isoformat())


def _calendar_week(owner, result, signature):
    """Join cached calendar receipts only for the requested workweek."""
    import calendar_sync
    import render_week
    import delivery_view
    from datetime import date
    days = result["days"]
    for day in days:
        day["events"] = []
    calendar = calendar_sync.load_raw()
    if not isinstance(calendar.get("events"), list):
        result["calendar"] = False
        return
    # An empty result outside the cached provider window is not a free day.
    try:
        first, last = (date.fromisoformat(calendar[key]) for key in ("from", "to"))
        result["calendar"] = first.isoformat() <= days[0]["date"] and days[-1]["date"] <= last.isoformat()
    except (KeyError, ValueError, TypeError):
        result["calendar"] = False
    off = calendar.get("off_days")
    result["offDays"] = [d["date"] for d in days if isinstance(off, list) and d["date"] in off]
    events = render_week.meetings([date.fromisoformat(row["date"]) for row in days])
    if not events:
        if calendar is not calendar_sync.load_raw():
            raise Conflict("Calendar changed. Checking again automatically.")
        return
    shown = [event for group in events.values() for event in group]
    if getattr(owner, "backend", None) == "rust":
        # Join against the same verified revision as the Week projection.
        # Do not reopen the board, or replay against a newer copy on conflict.
        from functools import partial
        join = partial(owner.calendar_minutes, signature)
        minutes = calendar_sync.minutes(None, shown, native=join)
    else:
        import board
        source = board.load(owner.path.parent / "board.json", track_base=False)
        minutes = calendar_sync.minutes(source, shown)
    for day in days:
        for event in events.get(day["date"], []):
            row = delivery_view._pick(event, "at until title link work answer end")
            if not render_week.over(event):
                row.update(delivery_view._pick(event, "join"))
            info = minutes.get(event.get("id")) or {}
            note = info.get("notes") or next(iter(event.get("notes") or []), {})
            row.update(notes=delivery_view._pick(note, "title url"), read=info.get("state"),
                       refs=info.get("refs") or [])
            day["events"].append(row)
    if calendar is not calendar_sync.load_raw():
        raise Conflict("Calendar changed. Checking again automatically.")


def _find_text(value):
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    # Different Asana project paths can point at the same task. Keep the task,
    # never the shared workspace/project ID or URL query parameters.
    text = re.sub(r"https?://app\.asana\.com/(?:[^\s?#]*/)?(?:task/)?(\d{8,})(?:/f)?(?:[?#][^\s]*)?(?=\s|$)",
                  r" \1 ", text)
    text = re.sub(r"https?://[\w.-]+\.slack\.com/archives/\w+/p(\d+)[^\s]*", r" \1 ", text)
    text = re.sub(r"\b([a-z]{2,10})[‐‑‒–—−-]\s*(?=\d)", r"\1", text)
    return " ".join(re.findall(r"\w+", text))


def _find_index(data):
    """Build once per board revision. Keep evidence local and omit draft bodies."""
    builds = {}
    for build in (data.get("prioritization") or {}).get("builds") or []:
        builds.setdefault(build.get("ticket"), []).append(build)

    def fields(rows, names):
        return _find_text(" ".join(str(row[k]) for row in rows if isinstance(row, dict)
                                   for k in names.split() if isinstance(row.get(k), (str, int))))

    for t in data.get("tickets") or []:
        ref = t.get("ref")
        if not ref:
            continue
        internal = t.get("internal_ticket") or {}
        groups = [
            ("Ticket", fields([t], "ref id title_en title_ja asana_url")),
            ("Build", fields([internal, internal.get("build"), *builds.get(ref, [])],
                             "name kt gid url engineer squad wave stage waiting_on")),
            ("Assignee", fields([t.get("asana")], "assignee")),
            ("Status", fields([t], "where_it_stands")),
            ("Job", fields(t.get("items") or [], "title where_it_stands link")),
            ("Timeline", fields(t.get("events") or [], "who what so_what source_url")),
            ("Source", fields(t.get("threads") or [], "label last_from url gist")),
        ]
        yield ref, groups


def _find_tickets(s, body):
    query = body.get("query")
    if not isinstance(query, str) or len(query) > 2048:
        raise ValueError("Enter a shorter ticket search.")
    terms = _find_text(query).split()
    sig = s._board_signature()
    day = settings.today().isoformat()
    rev = _delivery_revision(s, sig, day)
    if not rev or body.get("revision") != rev or not s.verified():
        raise Conflict("Ticket list changed. Refreshing search.")
    cached = getattr(s, "_find_cache", None)
    if not cached or cached[0] != rev:
        import board
        data = board.load(s.path.parent / "board.json", track_base=False)
        cached = rev, list(_find_index(data))
    hits = {}
    for ref, groups in cached[1]:
        if terms and all(any(term in text for _, text in groups) for term in terms):
            hits[ref] = next(label for label, text in groups if terms[0] in text)
    if sig != s._board_signature() or s.path.parent != settings.STATE_DIR:
        raise Conflict("Ticket list changed. Refreshing search.")
    s._find_cache = cached
    return {"revision": rev, "matches": hits}


def _asana_colors(result):
    """Only expose palette tokens for labels present on this view."""
    priorities = settings.section("asana").get("priority_colors")
    colors = priorities if isinstance(priorities, dict) else {}
    ticket = result.get("ticket")
    for row in [ticket] if ticket else result.get("tickets", []):
        color = colors.get(str(row.get("priority") or "").strip())
        if isinstance(color, str) and re.fullmatch("[a-z-]{1,24}", color):
            row["priority_color"] = color
    if ticket:
        status = settings.asana_status_color(str(ticket.get("status") or "").strip())
        if status:
            ticket["status_color"] = status


def _delivery(s, body):
    import render
    ref = body.get("ref")
    room = body.get("room")
    offset = body.get("offset", 0)
    if type(offset) is not int or not -52 <= offset <= 52:
        raise ValueError("Choose a week within one year.")
    if room is not None and (room not in ("rollup", "huddle", "notes", "week") or ref is not None):
        raise ValueError("Select a meeting or a ticket.")
    if ref is not None and (not isinstance(ref, str) or not ref.strip() or len(ref) > 512):
        raise ValueError("Select a ticket.")
    sig = s._board_signature()
    today = settings.today().isoformat()
    revision = _delivery_revision(s, sig, today)
    if body.get("revision") is not None and body["revision"] != revision:
        raise Conflict("Board changed. Review the latest ticket.")
    if sig is None:
        if ref is not None or room is not None or not s.verified():
            raise Conflict("The delivery board is temporarily unavailable.")
        return dict(revision=None, board=None, tickets=[], milestones=[], sessions=[], script={}, checked_at="")
    # The board stamp is required by the existing guarded Posted action.
    stamp = render.stamp(False)
    try:
        result = s.ticket_view(sig, ref, today, room, offset)
    except Conflict:
        if s.verified():
            raise
        s.shadow(s.path.parent / "board.json")
        result = s.ticket_view(sig, ref, today, room, offset)
    _asana_colors(result)
    if room == "week":
        _calendar_week(s, result, sig)
    if ref and (ticket := result.get("ticket")):
        # Use the same ownership and progression rules as the guarded Asana
        # preview. The preview still rechecks the live board before any write.
        import asana_status
        fields = ticket.pop("asana", {})
        ticket.update(section=fields.get("section"), assignee=fields.get("assignee"),
                      due_on=fields.get("due_on"))
        ticket["status_target"] = asana_status.desired_owned_status({
            "asana": dict(fields, completed=ticket["completed"], status=ticket["status"]),
            "internal_ticket": {"build": {"stage": ticket.pop("build_stage", "")}},
        })
    if sig != s._board_signature() or settings.today().isoformat() != today:
        raise Conflict("Board changed. Checking again automatically.")
    return dict(result, revision=revision, board=stamp)


_TAB_SETS = {"modes": {"work", "meeting", "week", "milestone"},
             "meetings": {"Upcoming", "All tickets", "Archive"},
             "today": {"Open", "My Work", "Briefing", "Due today", "To do", "Waiting", "On hold",
                       "Closed", "Updates", "Drafts", "Archived"},
             "details": {"overview", "meeting", "timeline", "milestones"}}


def _tab_order(s, update=None):
    import io_util
    path = s.path.parent / "tab-order.json"
    if path.is_symlink():
        raise ValueError("Check saved tab order.")
    with _lock:
        orders = {}
        if path.is_file() and path.stat().st_size < 2048:
            try:
                raw = json.loads(path.read_bytes())
                if isinstance(raw, dict):
                    today = raw.get("today")
                    if (isinstance(today, list) and len(today) == len(_TAB_SETS["today"]) - 1
                            and set(today) == _TAB_SETS["today"] - {"My Work"}):
                        today.insert(today.index("Open") + 1, "My Work")
                    orders = {k: v for k, v in raw.items() if k in _TAB_SETS and isinstance(v, list)
                              and len(v) == len(_TAB_SETS[k]) and set(v) == _TAB_SETS[k]}
            except (TypeError, ValueError):
                pass
        if update is not None:
            group, order = update["group"], update["order"]
            if group not in _TAB_SETS or not isinstance(order, list) or len(order) != len(_TAB_SETS[group]) or set(order) != _TAB_SETS[group]:
                raise ValueError("Invalid tab order.")
            orders[group] = order
            io_util.atomic_write_bytes(path, json.dumps(orders).encode())
        return orders


def command(body, desktop=False):
    s = store()
    now = int(time.time())
    action = body.get("action")
    if action == "activity" and legacy():
        import notify
        import scout
        seen = scout.load_seen()
        return dict(recent=notify.last_change().get("recent", []),
                    review=list((seen.get("unlinked_dm") or {}).values()))
    if action == "tabOrder":
        return {"order": _tab_order(s, body)}
    if action == "meetings":
        return meeting_book.read(s, body, delivery_revision())
    if action == "findTickets":
        return _find_tickets(s, body)
    if action == "delivery":
        return _delivery(s, body)
    native = getattr(s, "backend", None) == "rust"
    if native and action in ("detail", "packet", "prefs", "add", "read", "review", "note", "undo", "done"):
        result = s.today(body, now)
        if action == "prefs":
            _wake.set()
        return result
    if action == "backup" or not native and action in ("detail", "packet", "ask", "note", "done", "undo"):
        # The source board may have changed since the last browser poll.
        s.shadow(settings.STATE_DIR / "board.json")
        if not s.verified():
            raise Conflict("The delivery board is unavailable or changing. Waiting for a verified copy.")
    if action == "state":
        managed = legacy()
        day = settings.today().isoformat()
        theme = delivery_theme(s.desk_prefs) if managed else "system"
        if native:
            state = s.today(body, now, desktop=desktop, legacy=managed, today=day, deskTheme=theme)
        else:
            after = body.get("after", 0)
            if type(after) is not int or not 0 <= after < 2**63:
                raise ValueError("Invalid revision.")
            signature = s._board_signature()
            state = s.verified_snapshot(after)
            if signature != s._board_signature():
                raise Conflict("The delivery board changed. Checking again automatically.")
            if not state.get("same") and state["rev"] == 0 and managed:
                state["prefs"].update(home=True, role="cdl", theme="desk")
            state.update(desktop=desktop, legacy=managed, now=now, today=day,
                         storage="python", deskTheme=theme, deliveryRevision=_delivery_revision(s, signature, day))
        if managed:
            import calendar_sync
            import serve_agent
            import notify
            import scout
            seen = scout.load_seen(status_only=True)
            label, tone = serve_agent.sync_status_info(seen)
            receipt = notify.activity_summary(day)
            state["syncHistory"] = dict(scan=seen.get("checked_at"), verified=seen.get("verified_clean_at"),
                board=serve_agent.board_checked_at(),
                full=seen.get("last_full_refresh_at"), attempt=seen.get("last_full_attempt_at"),
                linked=seen.get("linked_tasks"), gaps=seen.get("link_gaps", 0),
                unmatched=seen.get("unlinked_dm", 0))
            state["changeLabels"] = receipt.pop("labels", {})
            with serve_agent.job_lock:
                job_state = dict(serve_agent.job)
            with serve_agent.scout_lock:
                interruption = serve_agent.sync_interruption(job_state, serve_agent.scout_state)
                scouting = serve_agent.scout_state.get("state") == "running"
            with serve_agent.cal_lock:
                calendar = dict(serve_agent.cal)
            current = settings.now()
            plan = calendar_sync.check_receipt(current, calendar, settings.auto_sweep_mins() > 0)
            plan["pending"] = serve_agent.pending_documents(settings.STATE_DIR / "board.json", current)
            if message := serve_agent.note_status(plan["pending"]):
                label, tone = message, "warn"
            state.update(legacyCheck=interruption or label, legacyWarning=bool(interruption) or tone == "warn",
                         lastChange=receipt, scouting=scouting,
                         deliveryBusy=job_state.get("state") in ("running", "signing_in"),
                         calendarBehind=plan["behind"],
                         waitingNotes=bool(plan["waiting"]), calendarPlan=plan)
        if state.get("reset"):
            state.update(catalog=list(catalog().values()), presets=connectors.PRESETS, tabOrder=_tab_order(s))
        return state
    if action == "catalog":
        return {"catalog": list(catalog().values()), "managed": os.getenv("DANDORI_MANAGED") == "1"}
    if action == "folder" and os.getenv("DANDORI_MANAGED") != "1":
        import io_util
        import sys
        import subprocess
        path = settings.CLIENT_DIR / "connections"
        if path.is_symlink():
            raise ValueError("Choose a local connection folder.")
        io_util.ensure_private_dir(path)
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/open", str(path)], check=False, timeout=8)
        elif sys.platform == "win32":
            os.startfile(str(path))
        return {"path": str(path)}
    if action == "prefs":
        s.configure(body["prefs"], body["rev"], now)
        _wake.set()
    elif action in ("add", "read", "review", "note", "undo", "done"):
        s.edit(action, body, now)
    elif action == "detail":
        return s.detail(body["id"], with_drafts=True)
    elif action == "ask":
        return _ask(s, body)
    elif action == "packet":
        import workspace_ai
        rev, prefs, row = s.evidence(body["id"])
        if (row["revision"] != body["revision"] or row["edit"] != body.get("edit", row["edit"])
                or body.get("profile", rev) != rev):
            raise Conflict("Review current evidence and assistant settings.")
        return workspace_ai._request(row, prefs["role"], body["question"])
    elif action == "sync":
        if not isinstance(body.get("source"), str):
            raise ValueError("Select one connection.")
        job = s.claim(now, body["source"])
        if job:
            return {"changed": sync(s, job)}
        raise Conflict("Already checking, or waiting for the provider’s retry window.")
    elif action in ("authorize", "status", "discover"):
        aid, url = _selection(body)
        if action == "authorize":
            exists = s.connection(aid)
            if exists and body.get("replace") is not True:
                raise Conflict("Confirm this account change in Settings.")
            link = connector_auth.start(aid, url)
            if exists:
                s.pause_account(aid, now)
                with _lock:
                    _answers.clear()
                    _previews.clear()
            return {"url": link}
        if action == "status":
            return connector_auth.status(aid, url)
        return {"tools": connectors.discover({"id": aid, "endpoint": url}, resolve_token=resolve_token,
                                             protocol=s.protocol if getattr(s, "backend", None) == "rust" else None)}
    elif action == "preview":
        return _preview(s, body)
    elif action == "connect":
        _accept(s, body, now)
    elif action == "remove":
        cfg = s.remove(body["source"], body["generation"], now)
        with _lock:
            _answers.clear()
            _previews.clear()
        if cfg and connector_auth.profile(cfg["id"]):
            connector_auth.disconnect(cfg["id"], cfg["endpoint"])
    elif action == "backup":
        name = "workspace-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".sqlite3"
        s.backup(s.path.with_name(name))
        return {"path": str(s.path.with_name(name))}
    else:
        raise ValueError("Unknown workspace action.")
    return {"ok": True}


def watch(body):
    after = body.get("after")
    if type(after) is not int or not 0 <= after < 2**63:
        return 400, {"error": "Invalid revision."}
    with _lock:
        current = _store
    if not hasattr(current, "wait_after") or current.path.parent != settings.STATE_DIR:
        return 409, {"error": "Reopen this workspace."}
    delivery = body.get("delivery")
    if delivery is not None and (type(delivery) is not int or not 0 <= delivery < 2**63):
        return 400, {"error": "Invalid delivery revision."}
    if not _watchers.acquire(blocking=False):
        return 429, {"error": "Use periodic checks."}
    try:
        return 200, {"changed": current.wait_after(after, delivery=delivery)}
    finally:
        _watchers.release()


def dispatch(body, desktop=False):
    try:
        return 200, command(body, desktop)
    except Conflict as exc:
        return 409, {"error": str(exc)}
    except connectors.ConnectorError as exc:
        return 422, {"error": str(exc), "code": exc.code}
    except (KeyError, TypeError, OverflowError, RecursionError, ValueError) as exc:
        return 400, {"error": str(exc) if type(exc) is ValueError else "Invalid workspace request."}
    except (OSError, sqlite3.Error):
        return 503, {"error": "Workspace unavailable. Check local storage and permissions."}

