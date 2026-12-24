#!/usr/bin/env python3
"""The week ahead: the rooms the owner speaks in, and everything that comes due.

Split out of `render_desk.py`, which had grown to 2300 lines and held eight
unrelated jobs. This one answers a single question, "is the week covered", and
it is the only file that knows how a day is drawn.

The first version of this was a strip of seven boxes with a job number in each,
which looked like a calendar and was useless as one: a 10.5px chip reading `13`
and a two-word client term tells you a number is due without telling you what
it is, whose it is or whether it is late. A calendar you cannot read at a glance is decoration.

So a day here is a column of real rows. Each row carries the job number, what
the job actually is, and who is holding it, coloured the way the rest of the
page colours work: red is the owner's, amber is stuck, blue is with someone
else. Today is wider than the rest, because today is the column they read.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import calendar_sync
import io_util
import prioritize
import settings
from render import format_day
from render import (
    day_words,
    esc,
    esc_url,
    item_state as state_of,
    next_live,
    urgency_of,
)

# An ISO date and nothing else. `chase_on` is sometimes a sentence ("Only if they
# raise it again"), and a sentence is not a day on a calendar.
ISO = re.compile(r"\d{4}-\d{2}-\d{2}")

# How many days to look ahead, and which of them get drawn.
#
# Monday to Friday of the week being looked at. A calendar should say "this
# week", because that is the unit the work is actually organised in: the cycle
# runs in weeks, the standup falls on set weekdays (`meeting.days`), and "is Wednesday covered"
# is a question about a week rather than about the next five days.
#
# A rolling window starting today was the first attempt and it was wrong. It
# meant the columns changed identity every morning, Thursday's strip began at
# Thursday with no way to see that Tuesday had been busy, and on a Friday it
# showed three days of next week with no heading to say so.
#
# Saturday and Sunday get no column. Nothing on this desk happens on them and no
# standup is ever scheduled on one, so they were two sevenths of the width
# carrying nothing. A date that does fall on one moves to the Friday before,
# flagged with its real date, because Friday is the last day the owner can act on it.
WEEK_DAYS = 5

# Rows a day draws before the rest become "and 2 more". The column scrolls, so
# this is about which rows are visible without asking, not which exist.
#
# Work sitting with *the owner* is never folded away, however many there are:
# the strip exists so they can see what they are doing, and "and 2 more" hiding
# two of their own jobs is the failure it was built to prevent. Only other people's
# chases count against the limit.
ROWS_PER_DAY = 4

# A meeting outside these hours is somebody else's working day: the US/EU
# all-hands at 23:00, a dinner. Kept, but folded with the meetings that are not
# about this work, so the column reads as the day the owner is actually at the desk.
DESK_HOURS = ("08:00", "18:00")


def meetings(days: list[date]) -> dict[str, list[dict]]:
    """The calendar, by day, for the columns being drawn."""
    shown = {d.isoformat() for d in days}
    out: dict[str, list[dict]] = {}
    for e in calendar_sync.load_raw().get("events") or []:
        if e.get("date") in shown:
            out.setdefault(e["date"], []).append(e)
    return out


def same_room(s: dict, events: list[dict]) -> dict | None:
    """The calendar event that is this board session, by its day and time."""
    at = s.get("at") or ""
    return next((e for e in events if at and e.get("at") == at and e.get("work")), None)


def meet_links(e: dict, past: bool, mins: dict | None = None) -> str:
    """Join while it can still be joined, Notes once there are some.

    Notes opens Gemini's notes for the call when there are any, even when Meet
    put them on the next meeting on the same link, rather than the shared
    running doc every standup in the series carries."""
    out = ""
    if e.get("join") and not past:
        out += (f'<a class="wm-join" href="{esc_url(e["join"])}" target="_blank" rel="noopener"'
                f' title="Join in Google Meet">Join</a>')
    notes = [mins["notes"]] if mins and mins.get("notes") else (e.get("notes") or [])[:1]
    for n in notes:
        out += (f'<a class="wm-notes" href="{esc_url(n["url"])}" target="_blank" rel="noopener"'
                f' title="{esc(n["title"])}">Notes</a>')
    return out


# How many tickets a meeting row names before it counts the rest. A column is
# narrow, and three refs is the most that still reads as a line.
CHIPS = 3


def chips(refs: list[str], anchors: dict[str, str], tip: str, view: str = "") -> str:
    """Ticket refs as links to their cards, the first few and a count."""
    live = [r for r in refs if anchors.get(r)]
    if not live:
        return ""
    out = "".join(
        f'<a class="wm-ref" href="#{esc(view + anchors[r].removeprefix("t-") if view else anchors[r])}"'
        f' title="{esc(tip.format(ref=r))}">{esc(r)}</a>'
        for r in live[:CHIPS]
    )
    if len(live) > CHIPS:
        rest = ", ".join(live[CHIPS:])
        out += f'<span class="wm-ref-more" title="{esc(rest)}">+{len(live) - CHIPS}</span>'
    return out


def minutes_line(e: dict, mins: dict | None, anchors: dict[str, str]) -> str:
    """Under a meeting that has ended: what it moved on the board.

    The tickets whose timeline a sweep wrote from this meeting's notes, each a
    link to its card. Until a sweep has read the notes it says so instead,
    because a meeting that has happened and is not on the board yet is the one
    the owner has to know about. A meeting whose notes were read and touched
    none of their tickets says that too, so silence never means "not looked at".
    """
    if not mins or not over(e):
        return ""
    if mins["state"] == "unread":
        return ('<span class="wm-tix"><span class="wm-fold" title="Gemini\'s notes are in and'
                ' no refresh has read them yet. The next refresh folds them into your tickets.">'
                'Notes not read yet</span></span>')
    line = chips(mins["refs"], anchors, "{ref}: on its timeline from this meeting")
    if not line:
        return ('<span class="wm-tix"><span class="wm-none" title="A refresh read these notes'
                ' and nothing in them touched one of your tickets.">Read, nothing on yours</span></span>')
    return f'<span class="wm-tix">{line}</span>'


def script_line(board: dict, s: dict, e: dict | None, anchors: dict[str, str]) -> str:
    """Under the room the current script was written for: the tickets in it.

    Each opens that ticket on the speaking view, in speaking order, so the room
    on the strip leads to the words for it.
    """
    meta = board.get("script") or {}
    if e and over(e):
        return ""
    if not meta.get("for_date") or meta["for_date"] != s.get("date"):
        return ""
    if meta.get("at") and s.get("at") and meta["at"] != s["at"]:
        return ""
    spoken = sorted(
        (t for t in board.get("tickets") or [] if (t.get("prep") or {}).get("script")),
        key=lambda t: (t.get("prep") or {}).get("order", 99),
    )
    line = chips([t.get("ref", "") for t in spoken], anchors, "{ref}: what you say about it", view="s-")
    return f'<span class="wm-tix wm-say">{line}</span>' if line else ""


def over(e: dict) -> bool:
    """The meeting has ended, so there is nothing left to join."""
    end = io_util.parse_iso(e.get("end"), settings.tz())
    # A local hour can occur twice when daylight saving time ends.
    return end is not None and end.timestamp() <= settings.now().timestamp()


def meet_row(e: dict, today: date, mins: dict | None = None,
             anchors: dict[str, str] | None = None) -> str:
    past = over(e)
    answer = e.get("answer", "")
    klass = " ".join(filter(None, [
        "wm", "work" if e.get("work") else "side", "client" if e.get("client") else "",
        "tent" if answer in {"tentative", "needsAction"} else "",
        "past" if past else "",
        "unread" if mins and mins["state"] == "unread" and past else "",
    ]))
    span = esc(e.get("at", "")) + (f'&ndash;{esc(e["until"])}' if e.get("until") else "")
    said = {"tentative": " · maybe", "needsAction": " · not answered"}.get(answer, "")
    return f"""<div class="{klass}" data-start="{esc(e.get("start", ""))}" data-end="{esc(e.get("end", ""))}">
              <span class="wm-t">{esc(e.get("at", ""))}</span>
              <a class="wm-w" href="{esc_url(e.get("link", ""))}" target="_blank" rel="noopener"
                 title="{esc(e["title"])} {span}{esc(said)}">{esc(e["title"])}</a>
              <span class="wm-go">{meet_links(e, past, mins)}</span>
              {minutes_line(e, mins, anchors or {})}</div>"""


def whose(item: dict, st: dict) -> tuple[str, str]:
    """Who is holding this, and which of the page's four colours that is.

    The words are the card's words. A job whose card pill reads "With you" and
    whose calendar row read "You" is the same fact told two ways, and the whole
    point of putting the owner's work on the strip is that they recognise it there.
    """
    if st["state"] == "todo":
        return "With you", "mine"
    if st["state"] == "hold":
        return st.get("who") or "Held", "held"
    who = st.get("who") or ""
    return f"With {who}" if who else "With them", "theirs"


def monday_of(day: date) -> date:
    """The Monday of the week `day` falls in.

    On a Saturday or Sunday this is the Monday coming, not the one just gone:
    by the weekend the week on the page is over, and what the owner wants to see
    is the one they are about to walk into.
    """
    if day.weekday() >= 5:
        return day + timedelta(days=7 - day.weekday())
    return day - timedelta(days=day.weekday())


def columns(monday: date) -> list[date]:
    """Monday to Friday of one week."""
    return [monday + timedelta(days=n) for n in range(WEEK_DAYS)]


def dated(item: dict, st: dict, today: date) -> str:
    """The day this job belongs on, or "" if it has no day at all.

    Two different fields, because the board dates two different things. Work
    sitting with someone else carries `waits_on.chase_on`, the day their silence
    becomes the owner's problem again. Work sitting with *the owner* carries no
    date at all, only an urgency, which is why the first version of this
    calendar showed five of other people's chases and none of the owner's own
    jobs: the column they were meant to work from was the one thing missing.

    So urgency is read as a day. `today` means today, `this-week` means the next
    working day the owner has not passed yet (today, on a Friday), and `monitor` is genuinely undated and
    stays off the strip. It is an inference rather than a fact, so the row says
    so and the card stays the place the real state lives. A job of theirs with a
    `due_by` deadline is the exception: that is a date the board set, so it wins.
    """
    due_by = item.get("due_by") or ""
    if st["state"] == "todo" and ISO.fullmatch(due_by):
        return due_by
    chase = (item.get("waits_on") or {}).get("chase_on") or ""
    if ISO.fullmatch(chase or ""):
        return chase
    if st["state"] not in {"todo", "hold"}:
        return ""
    urgency = urgency_of(item)
    if urgency == "today":
        return today.isoformat()
    if urgency == "this-week":
        # Tomorrow, or Monday when tomorrow is the weekend: a job the owner has
        # not got to today is a job for the next day they are at the desk.
        d = today + timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        # On a Friday that is next week, off the strip the owner is looking at, and a
        # job meant for this week is then a job for today.
        if d.isocalendar()[:2] != today.isocalendar()[:2]:
            return today.isoformat()
        return d.isoformat()
    return ""


def due_rows(
    tickets: list[dict], days: list[date], today: date, home: bool = True
) -> tuple[dict[str, list[dict]], int, int]:
    """Everything with a day, filed by the column it falls in.

    Three things can happen to a date. Inside the week it lands on its own day,
    except a weekend one which moves back to Friday and says so. Before the
    week's first column it is overdue and lands on the first column the owner
    can still act on, because a chase that slipped is more urgent than one that has not
    come up, not less, and a calendar that hides it is lying by omission. After
    the last column it is counted and named in the header rather than drawn.

    That catching is for the week the owner opens on (`home`). Flipped to another week,
    a date lands on its own day or not at all: the pile of overdue work belongs
    to now, and stacking it onto a Monday three weeks out, or one gone by, would
    put it on a day it has nothing to do with.
    """
    shown = {d.isoformat() for d in days}
    first, last = days[0].isoformat(), days[-1].isoformat()
    # Overdue work stacks on today when today is in this week, and on Monday
    # when the owner is looking at a week they have not started yet.
    catch = today.isoformat() if first <= today.isoformat() <= last else first
    by_day: dict[str, list[dict]] = {}
    late = ahead = 0
    for t in tickets:
        for i in t.get("items", []):
            st = state_of(i)
            if st["closed"]:
                continue
            when = dated(i, st, today)
            if not when:
                continue
            if when > last:
                ahead += 1
                continue
            if not home and when < first:
                continue
            who, tone = whose(i, st)
            overdue = when < first or when < today.isoformat()
            if overdue and (home or when not in shown):
                late += 1
                lands = catch
            elif when in shown:
                lands = when
            else:
                # A Saturday or Sunday, which has no column: back to the Friday.
                d = date.fromisoformat(when)
                while d.weekday() >= 5:
                    d -= timedelta(days=1)
                lands = d.isoformat()
                if lands not in shown:
                    continue
            row = {
                "id": str(i.get("id", "")),
                "title": i.get("title", ""),
                "ref": t.get("ref", ""),
                "who": who,
                "tone": "late" if overdue else tone,
                "late": overdue,
                "on": when,
                # A job drawn on a day that is not its own says which day is,
                # or the strip quietly misreports the date.
                "moved": lands != when,
                # Whether the day came from the board or from the urgency. An
                # inferred day is drawn dashed, because "this-week means
                # tomorrow" is this renderer's opinion and not a fact the owner set.
                "guess": not (
                    ISO.fullmatch((i.get("waits_on") or {}).get("chase_on") or "")
                    or (st["state"] == "todo" and ISO.fullmatch(i.get("due_by") or ""))
                ),
            }
            by_day.setdefault(lands, []).append(row)
    return by_day, late, ahead


def render(
    board: dict, tickets: list[dict], refs: dict[str, str], offset: int = 0
) -> str:
    """One week, Monday to Friday, with every room and every job due in it.

    `offset` is how many weeks from this one, for the arrows in the header. The
    page always opens on this week; another week is fetched when the owner flips
    to it and swapped in, so a reload brings them back to now. Looking back, the
    overdue pile is not restacked onto that week: overdue is about today, and a
    week behind them shows only what was dated inside it.
    """
    today = settings.now().date()
    offset = max(-52, min(52, offset))
    days = columns(monday_of(today) + timedelta(weeks=offset))
    by_day, late, ahead = due_rows(tickets, days, today, home=offset == 0)

    rooms: dict[str, list[dict]] = {}
    for s in board.get("sessions") or []:
        if s.get("date"):
            rooms.setdefault(s["date"], []).append(s)
    cal = meetings(days)
    # What each meeting that has ended moved on the board, so a meeting on the
    # strip leads to the tickets it touched, or says nobody has read it yet.
    mins = calendar_sync.minutes(board, [e for v in cal.values() for e in v])

    # The prioritization lead's thread (`prioritization.who`), and the last day
    # to raise a build before it. Neither is a meeting the owner sits in, so they
    # come from the cadence in config.json rather than the calendar, and both
    # link to the card. With no `prioritization` block there are no rounds and
    # neither is drawn.
    flags: dict[str, list[tuple[str, str]]] = {}
    ps = prioritize.summary(board, today)
    nxt_round = (ps.get("next") or {}).get("date")
    need_raise = bool(ps.get("raise"))
    for r in prioritize.rounds(start=days[0], count=2):
        same_day = r["ask_by"] == r["date"]
        cutoff = r.get("cutoff_at") or r.get("at") or ""
        if same_day and (r["date"] != nxt_round or need_raise):
            flags.setdefault(r["date"], []).append(
                (r["at"], f"Prioritization · raise by {cutoff}" if cutoff else "Prioritization · raise builds")
            )
        else:
            flags.setdefault(r["date"], []).append((r["at"], "Prioritization"))
            if r["date"] != nxt_round or need_raise:
                flags.setdefault(r["ask_by"], []).append(("by", "Raise builds (off round day)"))

    def _job_id_key(val: object) -> tuple[int, str]:
        try:
            return (0, f"{int(val or 0):012d}")
        except (TypeError, ValueError):
            return (1, str(val or ""))

    cells = []
    for n, d in enumerate(days):
        iso = d.isoformat()
        sess = sorted(rooms.get(iso, []), key=lambda s: s.get("at") or "")
        # Late first, then the owner's own work, then everyone else's, then by number.
        jobs = sorted(
            by_day.get(iso, []),
            key=lambda r: (not r["late"], r["tone"] != "mine", _job_id_key(r.get("id"))),
        )
        events = sorted(cal.get(iso, []), key=lambda e: e.get("start", ""))
        # A room the owner speaks in is drawn as a room, with the calendar's Join and
        # Notes on it, and not a second time in the list of meetings under it.
        # Everything on the day's schedule is sorted by time so 10:30 sits above 11:00
        # and 11:00 sits above 13:00 regardless of whether an entry is a speaking room
        # or a regular calendar meeting.
        used: set[str] = set()
        timed: list[tuple[str, int, str]] = []
        for idx, (at, what) in enumerate(flags.get(iso, [])):
            sort_at = "08:00" if at == "by" else (at or "08:00")
            timed.append((
                sort_at,
                idx,
                f'<a class="wd-room wd-pr" href="#prioritization">'
                f'<b>{esc(at)}</b><span class="wd-room-w">{esc(what)}</span></a>',
            ))
        for idx, s in enumerate(sess, start=10):
            e = same_room(s, events)
            if e:
                used.add(e["id"])
            m = mins.get(e["id"]) if e else None
            links = meet_links(e, over(e), m) if e else ""
            sort_at = s.get("at") or (e.get("at") if e else "") or "00:00"
            under = script_line(board, s, e, refs) + (minutes_line(e, m, refs) if e else "")
            timed.append((
                sort_at,
                idx,
                f"""<span class="wd-room{" skipped" if s.get("skipped") else ""}"
              title="{esc(s.get("label") or s.get("reason") or "")}"
              {f'data-start="{esc(e["start"])}" data-end="{esc(e["end"])}"' if e else ""}>
              <b>{esc(s.get("at", ""))}</b>
              <span class="wd-room-w">{esc((s.get("tab") or s.get("name") or s.get("kind") or "Session"))}</span>
              {f'<span class="wm-go">{links}</span>' if links else ""}{under}</span>""",
            ))
        rest_meets = [e for e in events if e["id"] not in used]
        lo, hi = DESK_HOURS
        front = [e for e in rest_meets if e.get("work") and lo <= (e.get("at") or "") < hi]
        folded = sorted(
            [e for e in rest_meets if e not in front],
            key=lambda e: (e.get("at") or "99:99", e.get("start") or ""),
        )
        for idx, e in enumerate(front, start=100):
            timed.append((e.get("at") or "00:00", idx, meet_row(e, today, mins.get(e["id"]), refs)))
        timed.sort(key=lambda item: (item[0], item[1]))
        meet_html = "".join(html for _, _, html in timed)
        if folded:
            meet_html += (
                '<details class="wm-more">'
                f'<summary>{len(folded)} other meeting{"s" if len(folded) != 1 else ""}</summary>'
                + "".join(meet_row(e, today, mins.get(e["id"]), refs) for e in folded) + "</details>"
            )
        # The owner's own work is never folded away, however long the day is.
        # Only the rest competes for the remaining rows.
        own = [r for r in jobs if r["tone"] in {"mine", "late"}]
        others = [r for r in jobs if r not in own]
        room = max(0, ROWS_PER_DAY - len(own))
        shown, rest = own + others[:room], others[room:]
        rows = "".join(
            f"""<a class="wd-job {esc(r["tone"])}{" guess" if r["guess"] else ""}"
               data-week-job="{esc(r["id"])}"
               data-job-link="{esc(r["id"])}"
               href="#{esc(refs.get(r["ref"], ""))}"
               title="{esc(r["title"])}{esc(
                   " (your part is done; this is the day to chase if they stay quiet)"
                   if r["tone"] == "theirs" else ""
               )}{esc(
                   f' (really due {day_words(r["on"])})' if r["moved"]
                   else " (no date on the board, placed by its urgency)"
                   if r["guess"] else ""
               )}">
              <span class="wd-n">{esc(r["id"])}</span>
              <span class="wd-w">{esc(r["title"])}</span>
              <span class="wd-who">{esc(r["who"])}{
                  esc(f' · due {day_words(r["on"])}') if r["moved"]
                  else " · chase if silent" if r["tone"] == "theirs" else ""
              }</span></a>"""
            for r in shown
        )
        if rest:
            rows += (
                f'<span class="wd-rest">and {len(rest)} more</span>'
            )
        quiet = not sess and not jobs and not events and not flags.get(iso)
        # A day this week that is already behind the owner reads back rather than
        # empty, so Monday on a Wednesday does not look like nothing is due.
        klass = " ".join(
            filter(
                None,
                [
                    "wd",
                    "today" if d == today else "",
                    "past" if d < today else "",
                    "quiet" if quiet else "",
                ],
            )
        )
        head_note = ""
        if d == today:
            head_note = '<span class="wd-today">Today</span>'
        elif d == today + timedelta(days=1):
            head_note = '<span class="wd-soon">Tomorrow</span>'
        cells.append(f"""
      <li class="{klass}">
        <div class="wd-h">
          <span class="wd-d"><b>{esc(d.strftime("%a"))}</b>
            <i>{esc(format_day(d, "%-d"))}</i></span>
          {head_note}
          {f'<span class="wd-c">{len(jobs)}</span>' if jobs else ""}
        </div>
        {f'<div class="wd-meets">{meet_html}</div>' if meet_html else ""}
        {f'<div class="wd-jobs">{rows}</div>' if rows else ""}
        {'<span class="wd-none">&ndash;</span>' if quiet else ""}
      </li>""")

    soon = next_live(board)
    lead = ""
    if soon.get("date"):
        when = "today" if soon["date"] == today.isoformat() else day_words(soon["date"])
        lead = f'Next: {soon.get("tab") or soon.get("name") or "session"} {when}'
        if soon.get("at"):
            lead += f' at {soon["at"]}'
    busiest = max(
        ((len(v), k) for k, v in by_day.items()), default=(0, "")
    )
    warn = ""
    if busiest[0] >= 3 and busiest[1]:
        day = "today" if busiest[1] == today.isoformat() else day_words(busiest[1])
        warn = f'{busiest[0]} land {day}'
    # Which week this is. "This week" on a Monday to Friday, and the dates
    # besides, because on a Saturday the strip is showing the week coming and
    # has to say so rather than looking like a stale one.
    first, last = days[0], days[-1]
    this_week = first <= today <= last
    span = (
        f'{format_day(first, "%-d")}&ndash;{format_day(last, "%-d %b")}'
        if first.month == last.month
        else f'{format_day(first, "%-d %b")} &ndash; {format_day(last, "%-d %b")}'
    )
    home = monday_of(today)
    gap = (first - home).days // 7
    name = (
        ("This week" if this_week else "Next week") if gap == 0
        else "Next week" if gap == 1
        else "Last week" if gap == -1
        else f"In {gap} weeks" if gap > 0
        else f"{-gap} weeks ago"
    )
    title = f"{name} &middot; {span}"
    flip = f"""
        <span class="week-flip" role="group" aria-label="Which week">
          <button type="button" data-week="{offset - 1}" aria-label="The week before"
                  title="The week before ([)">&lsaquo;</button>
          {f'<button type="button" class="week-now" data-week="0" title="Back to this week">This week</button>' if offset else ""}
          <button type="button" data-week="{offset + 1}" aria-label="The week after"
                  title="The week after (])">&rsaquo;</button>
        </span>"""
    return f"""
    <section class="week{' week-away' if offset else ''}" id="week" aria-label="The week" data-offset="{offset}">
      <header class="week-h">
        {flip}
        <h2>{title}</h2>
        {f'<span class="week-next">{esc(lead)}</span>' if lead else ""}
        {f'<span class="week-busy">{esc(warn)}</span>' if warn else ""}
        {f'<span class="week-ahead">{ahead} after Friday</span>' if ahead else ""}
        {f'<span class="week-late">{late} overdue</span>' if late else ""}
        {calendar_bit(board, days)}
      </header>
      <ol class="week-days">{"".join(cells)}</ol>
    </section>"""


def calendar_bit(board: dict, days: list[date]) -> str:
    """Where the calendar stands: how fresh it is, and notes nobody has read.

    The button reads the calendar again there and then. The notes line is the
    other half of a meeting: Meet attaches Gemini's notes when it ends, and
    until a sweep has read them the board does not know what was said.
    """
    seen = calendar_sync.seen_at()
    data = calendar_sync.load_raw()
    if not seen:
        label, tip = "Connect calendar", "Read your Google Calendar into the week"
    else:
        label, tip = f"Calendar {calendar_sync.ago(seen)}", "Read the calendar again"
    first, last = days[0].isoformat(), days[-1].isoformat()
    off = bool(data.get("from")) and (last < data["from"] or first > data.get("to", ""))
    unread = calendar_sync.unread_notes(board) if days[0] <= settings.now().date() <= days[-1] else []
    fold = ""
    if unread:
        names = ", ".join(f'{e["title"].strip()} ({day_words(e["date"])})' for e in unread[:4])
        fold = (f'<button type="button" class="week-fold" data-cal-fold title="{esc(names)}">'
                f'{len(unread)} meeting note{"s" if len(unread) != 1 else ""} to fold in</button>')
    return f"""{fold}
        {'<span class="week-off">Calendar not read this far</span>' if off else ""}
        <button type="button" class="week-cal" data-cal-sync title="{esc(tip)}">{esc(label)}</button>"""
