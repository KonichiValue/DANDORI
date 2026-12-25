"""Source-install reference for the native delivery reader.

Keep this local, explicit projection separate from AI and MCP records. A list
doesn't need drafts, client-facing scripts, notes or historical conversations.
Only a requested ticket receives its own supporting evidence.
"""
from __future__ import annotations

import hashlib
from datetime import date, timedelta

import board
from workspace_store import Conflict


def _obj(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _pick(value, keys):
    row = _obj(value)
    return {k: row[k] for k in keys.split() if isinstance(row.get(k), (str, int, float))}


def _list(value, keys):
    return [_pick(v, keys) for v in _rows(value)]


def _ids(value):
    return list(dict.fromkeys(str(v) for v in value if type(v) in (int, str))) if isinstance(value, list) else []


def _text(value):
    return value if isinstance(value, str) else ""


def _job(job, states, full, today):
    row = _pick(job, "title urgency due_by")
    jid = str(job["id"])
    state = states[jid]
    steps = [s for s in job.get("steps") or [] if isinstance(s, str)]
    after = str(job.get("after") or "")
    row.update(id=jid, state=state, done=sum(bool(board.step_done(job, s)) for s in steps), total=len(steps),
               draft_count=sum(board.unsent(d) for d in board.drafts(job)) if state in ("todo", "hold") else 0,
               after=after if states.get(after) in board.OPEN_STATES else "")
    if state == "hold":
        row["hold"] = _pick(job.get("hold"), "until revisit why")
    when = {"todo": job.get("due_by"), "waiting": _obj(job.get("waits_on")).get("chase_on"),
            "hold": _obj(job.get("hold")).get("revisit")}.get(state)
    raw = _text(when)[:10]
    try:
        day = date.fromisoformat(raw).isoformat() if len(raw) == 10 and raw[4] == raw[7] == "-" else ""
    except ValueError:
        day = ""
    urgent = state == "todo" and _text(job.get("urgency")).strip().lower() in ("today", "now", "urgent")
    row["action_date"] = day
    row["action_today"] = not (state == "todo" and row["after"]) and (day <= today if day else urgent)
    if full or state == "waiting":
        row["waits_on"] = _pick(job.get("waits_on"), "who since chase_on")
    if full:
        row.update(_pick(job, "why done_when progress_note where_it_stands link where state_note opened closed_at"))
        row["history"] = _list(job.get("history"), "at state note")
        row["steps"] = [dict(index=i, text=s, done=bool(board.step_done(job, s)),
                             revision=hashlib.sha256(s.encode()).hexdigest()[:24])
                        for i, s in enumerate(steps, 1)]
    return row


def _prep(prep):
    result = _pick(prep, "built_at gist estimate why_it_matters board_position order")
    for key in ("issue", "unknowns"):
        values = prep.get(key)
        result[key] = [_text(v) for v in values if _text(v)] if isinstance(values, list) else []
    for key, fields in (("open_questions", "en ja_ruby who"), ("decisions", "need why fallback"),
                        ("pushback", "they_say say_ja say_en")):
        result[key] = _list(prep.get(key), fields)
    result["script"] = [dict(_pick(v, "heading heading_en"), lines=_list(v.get("lines"), "ja_ruby en"))
                        for v in _rows(prep.get("script"))]
    ex = _obj(prep.get("explainer"))
    result["explainer"] = dict(_pick(ex, "summary why_say"),
                               if_asked=_list(ex.get("if_asked"), "q a say_ja"),
                               facts=_list(ex.get("facts"), "label value"),
                               journey=_list(ex.get("journey"), "state label detail"))
    return result


def _builds(ticket, data):
    internal = _obj(ticket.get("internal_ticket"))
    builds = []
    fields = "kt name url status wave engineer squad due_on wave_end stage waiting_on safe_to_say"
    if internal:
        build = _obj(internal.get("build"))
        row = {**_pick(internal, "name url"), **_pick(build, fields)}
        if not row.get("status") and _text(build.get("asana_status")):
            row["status"] = build["asana_status"]
        if row:
            builds.append(row)
    for entry in _rows(_obj(data.get("prioritization")).get("builds")):
        if not entry.get("ticket") or entry["ticket"] != ticket.get("ref"):
            continue
        row = _pick(entry, fields)
        match = next((b for b in builds if row.get("kt") and b.get("kt") == row["kt"]), None)
        if match is not None:
            match.update({k: v for k, v in row.items() if v})
        elif row:
            builds.append(row)
    return builds


def _milestone(ms, states):
    row = _pick(ms, "id name name_ja target target_note status outcome lead support notes source_url asana_url")
    row["tickets"] = _list(ms.get("tickets"), "ref title asana_url assignee state")
    row["phases"] = [dict(_pick(p, "what when state who due note"), items=_ids(p.get("items")))
                     for p in _rows(ms.get("phases"))]
    row["items"] = _ids(ms.get("items"))
    tracked = [states[n] for n in row["items"] if n in states]
    row.update(done=sum(s not in board.OPEN_STATES for s in tracked), total=len(tracked))
    return row


def _time(event):
    return (_text(event.get("on")), _text(event.get("at")) or "00:00")


def _ticket(ticket, data, states, script, today, full):
    row = _pick(ticket, "ref title_en title_ja")
    asana = _obj(ticket.get("asana"))
    prep = _obj(ticket.get("prep"))
    jobs = [_job(j, states, full, today) for j in _rows(ticket.get("items"))]
    events = _rows(ticket.get("events"))
    built = (_text(prep.get("built_at")) or _text(script.get("built_at")))[:16].replace(" ", "T")
    when = _text(script.get("for_date"))
    latest = _text(_obj(ticket.get("last_activity")).get("at"))[:16].replace(" ", "T")
    changed = latest > built or any(f"{date}T{at[:5]}" > built for date, at in map(_time, events) if len(date) == 10)
    scripted = bool(_rows(prep.get("script")))
    row.update(status=_text(asana.get("status")), priority=_text(asana.get("priority")),
               completed=bool(asana.get("completed")), order=prep.get("order") if type(prep.get("order")) is int else None,
               jobs=jobs, done=sum(j["state"] not in board.OPEN_STATES for j in jobs), total=len(jobs),
               has_script=scripted, stale=scripted and (not built or when < today or changed))
    if full:
        row.update(_pick(ticket, "asana_url where_it_stands"))
        row["asana"] = _pick(asana, "status status_should assignee completed section due_on")
        row["build_stage"] = _text(_obj(_obj(ticket.get("internal_ticket")).get("build")).get("stage"))
        row["closes_when"] = _list(ticket.get("closes_when"), "what who state note")
        row["terms"] = _list(ticket.get("terms"), "term say means source_url")
        row["events"] = [_pick(e, "on at who what so_what where source_url")
                         for e in sorted(events, key=_time, reverse=True)]
        row["prep"] = _prep(prep)
        row["builds"] = _builds(ticket, data)
        job_ids = {j["id"] for j in jobs}
        row["milestones"] = []
        for m in _rows(data.get("milestones")):
            if (any(r.get("ref") == row["ref"] for r in _rows(m.get("tickets")))
                    or job_ids.intersection(_ids(m.get("items")))
                    or any(job_ids.intersection(_ids(p.get("items"))) for p in _rows(m.get("phases")))):
                row["milestones"].append(m.get("id"))
    return row


def _session(session):
    row = _pick(session, "kind date at label title place focus skipped reason")
    row["timetable"] = _list(session.get("timetable"), "at what mine")
    row["agenda"] = _list(session.get("agenda"), "topic why owner")
    bring = session.get("bring")
    row["bring"] = [s for s in bring if _text(s)] if isinstance(bring, list) else []
    return row


def _rooms(data, today):
    rooms = []
    for kind, key in (("rollup", "xws"), ("huddle", "huddle")):
        block = _obj(data.get(key))
        if block or (kind == "huddle" and any(m.get("in_huddle") is not False and m.get("status") != "done"
                                              for m in _rows(data.get("milestones")))):
            rooms.append(dict(_pick(block, "for_date at"), kind=kind, stale=_text(block.get("for_date")) < today))
    if (any(data.get(k) for k in ("meeting_note", "migration_note", "other_notes"))
            or any(not s.get("skipped") and _rows(s.get("notes")) for s in _rows(data.get("sessions")))):
        rooms.append({"kind": "notes", "stale": False})
    return rooms


def _room(data, kind, today):
    if kind == "rollup":
        block = _obj(data.get("xws"))
        view = _pick(block, "for_date at headline")
        view["raised"] = [dict(_pick(entry, "ref why"), say=_list(entry.get("say"), "ja_ruby en"))
                          for entry in _rows(block.get("raised"))]
    elif kind == "notes":
        fields = "date found title gist url"
        notes = []
        for key, title in (("meeting_note", "Main meeting"), ("migration_note", "Programme meeting")):
            if value := _obj(data.get(key)):
                note = _pick(value, fields)
                note["title"] = note.get("title") or title
                notes.append(note)
        notes.extend(_list(data.get("other_notes"), fields))
        notes.sort(key=lambda n: _text(n.get("date")), reverse=True)
        sessions = [dict(_pick(s, "date at label title"), notes=_list(s.get("notes"), "ref think say_ja say_en"))
                    for s in _rows(data.get("sessions")) if not s.get("skipped") and _rows(s.get("notes"))]
        view = {"for_date": today, "notes": notes, "sessions": sessions}
    elif kind == "huddle":
        import render_standup
        block = _obj(data.get("huddle"))
        view = _pick(block, "for_date at")
        view["milestones"] = _list(render_standup.huddle_milestones(data),
                                   "id name name_ja target status confidence update")
        view["blockers"] = _list([b for b in render_standup.huddle_blockers(block)
                                  if _text(b.get("blocker")).strip()], "blocker status milestone waiting_on next_step")
        view["plate"] = [s for s in block.get("plate") or [] if isinstance(s, str)]
    else:
        raise ValueError("Unknown meeting.")
    return {"room": dict(view, kind=kind, stale=_text(view.get("for_date")) < today)}


def _week(data, today, offset):
    import render_week
    day = date.fromisoformat(today)
    first = render_week.monday_of(day) + timedelta(weeks=offset)
    days = [{"date": (first + timedelta(days=n)).isoformat(), "jobs": []} for n in range(5)]
    for t in _rows(data.get("tickets")):
        for job in _rows(t.get("items")):
            state = board.job_state(job)
            if state not in board.OPEN_STATES:
                continue
            row = _job(job, {str(job["id"]): state}, False, today)
            real = row["action_date"]
            when = real or (render_week.dated({"urgency": job.get("urgency")}, {"state": state}, day)
                            if state in ("todo", "hold") and _text(job.get("urgency")).strip() else "")
            if not when:
                continue
            plan = date.fromisoformat(when)
            if offset == 0:
                plan = max(day, first, plan)
            position = (plan - first).days
            if 0 <= position < 7:
                days[min(position, 4)]["jobs"].append(dict(id=row["id"], on=when, guess=not real,
                                                          late=bool(real and when < today)))
    return {"days": days}


def project(data, ref, today, room=None, offset=0):
    if room == "week":
        return _week(data, today, offset)
    if room is not None:
        return _room(data, room, today)
    tickets = _rows(data.get("tickets"))
    states = {str(j["id"]): board.job_state(j) for t in tickets for j in _rows(t.get("items"))}
    meta = _obj(data.get("script") or data.get("standup"))
    script = _pick(meta, "for_date at built_at headline")
    script.setdefault("for_date", _text(meta.get("date")))
    if ref is not None:
        matches = [t for t in tickets if t.get("ref") == ref]
        if len(matches) != 1:
            raise Conflict("Select the ticket again from the latest board.")
        return {"ticket": _ticket(matches[0], data, states, script, today, True)}
    before = meta.get("before_start")
    script["before_start"] = [
        {"what": step} if isinstance(step, str) else _pick(step, "label what ref")
        for step in before if isinstance(step, (str, dict))
    ] if isinstance(before, list) else []
    brief = None
    if _obj(data.get("brief")).get("for_date") == today:
        brief = _pick(data["brief"], "for_date built_at")
        brief["lines"] = [dict(_pick(l, "what kind ref source_url at"), items=_ids(l.get("items")))
                          for l in _rows(data["brief"].get("lines"))[:5]]
    return {"brief": brief, "checked_at": _text(data.get("checked_at")), "script": script, "rooms": _rooms(data, today),
            "sessions": [_session(s) for s in _rows(data.get("sessions"))],
            "tickets": [_ticket(t, data, states, script, today, False) for t in tickets],
            "milestones": [_milestone(m, states) for m in _rows(data.get("milestones"))]}
