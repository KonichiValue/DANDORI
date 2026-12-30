"""Private speaking copies. Store only the prepared material, never draft or job bodies."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import threading

import io_util
import settings
import delivery_view as view
from workspace_store import Conflict, digest

_lock = threading.Lock()
_last = None
_limit = 16 * 1024 * 1024


def _clock(day, at, minutes):
    try:
        value = datetime.fromisoformat(day + "T" + (at or "00:00"))
        if value.tzinfo is not None:
            raise ValueError
        value = value.replace(tzinfo=settings.tz())
        duration = minutes if type(minutes) is int and 0 < minutes <= 1440 else 30
        end = value + timedelta(minutes=duration if at else 1440)
        return int(value.timestamp()), int(end.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None, None


def weekly_work(data, today):
    """Current user jobs only. Never persist the live huddle supplement."""
    monday = today - timedelta(days=today.weekday())
    groups = {"active": [], "waiting": [], "finished": []}
    for ticket in view._rows(data.get("tickets")):
        for job in view._rows(ticket.get("items")):
            title = view._text(job.get("title")).strip()
            if not title:
                continue
            state = view.board.job_state(job)
            row = dict(ref=view._text(ticket.get("ref")), title=title)
            if state in ("done", "sent"):
                day = view._text(job.get("closed_at"))[:10]
                if monday.isoformat() <= day <= today.isoformat():
                    try:
                        datetime.strptime(day, "%Y-%m-%d")
                    except ValueError:
                        continue
                    groups["finished"].append(dict(row, day=day))
            elif state in ("waiting", "hold"):
                wait = view._obj(job.get("waits_on"))
                hold = view._obj(job.get("hold"))
                groups["waiting"].append(dict(row, who=view._text(wait.get("who")) if state == "waiting" else "",
                                               why=view._text(hold.get("why")) if state == "hold" else ""))
            elif state == "todo":
                groups["active"].append(dict(row, due=view._text(job.get("due_by"))))
    groups["active"].sort(key=lambda r: r["due"] or "9999")
    groups["finished"].sort(key=lambda r: r["day"], reverse=True)
    return dict(groups, since=monday.isoformat(), through=today.isoformat())


def project(data, today):
    """One prepared slot per card. Never copy one session's lines to another."""
    index = view.project(data, None, today)
    script = index["script"]
    sessions = view._rows(data.get("sessions"))
    day, at = script.get("for_date"), script.get("at")
    matches = [s for s in sessions if day and s.get("date") == day and (not at or s.get("at") == at)]
    slot = matches[0] if len(matches) == 1 else {}
    cards = {}
    config = settings.meeting()

    def add(kind, title, day, at, lines, *, detail=None, warning="", minutes=None, **meta):
        start, end = _clock(day, at, minutes)
        title = view._text(title).strip() or "Meeting"
        key = digest([kind, day, at, title if kind in ("session", "note") else ""])[:24]
        cards[key] = dict(id=key, kind=kind, title=title, date=day, at=at, start=start, end=end,
                          warning=warning, lines=lines, detail=detail, **meta)

    lines = []
    tickets = view._rows(data.get("tickets"))
    if len(tickets) != len(index["tickets"]):
        raise ValueError("Incomplete ticket index")
    for ticket, idx in zip(tickets, index["tickets"]):
        if not idx["has_script"]:
            continue
        prep = view._prep(ticket["prep"])
        lines.append(dict(view._pick(idx, "ref title_en title_ja stale order"),
                          status=idx.get("status"), gist=prep.get("gist"),
                          blocks=prep["script"], questions=prep["open_questions"],
                          answers=prep["explainer"]["if_asked"] + prep["pushback"]))
    lines.sort(key=lambda t: t["order"] if type(t.get("order")) is int else float("inf"))
    if lines or slot:
        warning = "Confirm meeting" if not slot else "Cancelled" if slot.get("skipped") else ""
        add("main", slot.get("title") or slot.get("label") or (config["name"] if slot else "Unassigned script"),
            day, at or slot.get("at"), lines, warning=warning, minutes=slot.get("minutes", config.get("minutes")),
            before=script["before_start"], headline=script.get("headline", ""),
            session=view._session(slot) if slot else None)
    for session in sessions:
        if session is slot or session.get("skipped"):
            continue
        notes = view._rows(session.get("notes"))
        if not notes and not session.get("agenda") and not session.get("timetable"):
            continue
        brief = [dict(ref=n.get("ref"), title_en=n.get("ref") or "Talking point",
                      blocks=[dict(lines=[dict(ja_ruby=n.get("say_ja"), en=n.get("say_en"))])])
                 for n in notes if n.get("say_en") or n.get("say_ja")]
        add("session", session.get("title") or session.get("label") or session.get("kind"),
            session.get("date"), session.get("at"), brief, minutes=session.get("minutes"),
            session=view._session(session), headline=session.get("focus", ""))
    for kind, key, label in (("rollup", "xws", "Programme rollup"), ("huddle", "huddle", "Team huddle")):
        source = view._obj(data.get(key))
        if not source:
            continue
        room = view._room(data, kind, today)["room"]
        if kind == "rollup" and room["raised"]:
            points = [dict(ref=r.get("ref"), title_en=r.get("ref") or r.get("why") or "Update",
                           stale=room.get("stale"), blocks=[dict(lines=r["say"])]) for r in room["raised"]]
            add(kind, label, room.get("for_date"), room.get("at"), points, minutes=source.get("minutes"),
                headline=room.get("headline"))
        else:
            add(kind, label, room.get("for_date"), room.get("at"), [], detail=room, minutes=source.get("minutes"))
    for note in view._room(data, "notes", today)["room"]["notes"]:
        if note.get("found") is not False and note.get("date") and (note.get("gist") or note.get("url")):
            add("note", note.get("title"), note["date"], None, [], detail=note)
    return cards


def _sync(store, stamp, now):
    global _last
    root = store.path.parent
    path = root / "meeting-scripts.json"
    key = (root, store.identity, stamp, now.date())
    if _last and _last[0] == key:
        return _last[1]
    board = root / "board.json"
    if board.is_symlink() or path.is_symlink() or not store.verified():
        raise Conflict("Waiting for the verified meeting board.")
    data = json.loads(board.read_bytes())
    current = project(data, now.date().isoformat())
    if store._board_signature() != stamp:
        raise Conflict("Meeting changes are still being saved.")
    raw = b""
    if path.exists():
        if not path.is_file() or path.stat().st_size > _limit:
            raise ValueError("Check local meeting history.")
        raw = path.read_bytes()
    saved = json.loads(raw) if raw else {}
    entries = saved.get("cards", {}) if saved.get("workspace") == digest(store.identity) else {}
    cutoff = int((now - timedelta(days=180)).timestamp())
    # Ignore removed future plans. Retain the last prepared copy after the meeting ends.
    cards = {k: v for k, v in entries.items() if isinstance(v, dict)
             and type(v.get("end")) is int and cutoff < v["end"] <= now.timestamp()}
    cards.update(current)
    keep = {k: v for k, v in cards.items() if v.get("end") and v["end"] > cutoff
            and not v.get("warning") and v["kind"] != "note"}
    encoded = json.dumps(dict(workspace=digest(store.identity), cards=keep), ensure_ascii=False,
                         separators=(",", ":"), sort_keys=True).encode()
    if len(encoded) > _limit:
        raise ValueError("Meeting archive is too large.")
    if encoded != raw and (raw or keep):
        io_util.atomic_write_bytes(path, encoded)
    # Job titles belong only in this local, live view. Attach them after
    # serializing the archive so historical sessions never acquire new work.
    if data.get("tickets"):
        weekly = weekly_work(data, now.date())
        coming = [c for c in cards.values() if c["kind"] == "huddle" and c.get("detail")
                  and c.get("end") and c["end"] > now.timestamp()]
        for card in coming:
            card["detail"]["weekly"] = weekly
        if not coming and any(weekly[k] for k in ("active", "waiting", "finished")):
            ident = digest(["weekly", weekly["since"]])[:24]
            cards[ident] = dict(id=ident, kind="huddle", title="My week · Huddle prep",
                                start=None, end=None, at="", date="", warning="", lines=[],
                                detail=dict(kind="huddle", weekly=weekly, live_only=True))
    _last = (key, cards)
    return cards


def remember(store):
    stamp = store._board_signature()
    if stamp:
        with _lock:
            _sync(store, stamp, settings.now())


def read(store, body, revision):
    if not revision or body.get("revision") != revision:
        raise Conflict("Refresh the meeting list.")
    with _lock:
        now = settings.now()
        stamp = store._board_signature()
        if not stamp or digest([store.identity, stamp, now.date().isoformat()])[:24] != revision:
            raise Conflict("Refresh the meeting list.")
        cards = _sync(store, stamp, now)
        if stamp != store._board_signature() or not store.verified():
            raise Conflict("Meeting changed. Reload the latest script.")
        if "id" in body:
            key = body["id"]
            if not isinstance(key, str) or key not in cards:
                raise Conflict("This meeting is no longer available.")
            return dict(revision=revision, meeting=cards[key])
        result = []
        for card in cards.values():
            row = view._pick(card, "id kind title date at start end warning")
            row.update(count=len(card["lines"]) or len((card.get("detail") or {}).get("raised", [])),
                       review=sum(bool(x.get("stale")) for x in card["lines"]),
                       topics=[view._pick(x, "ref title_en title_ja") for x in card["lines"]])
            result.append(row)
        return dict(revision=revision, meetings=result, now=int(now.timestamp()))
