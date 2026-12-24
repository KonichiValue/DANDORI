#!/usr/bin/env python3
"""Everything on the board that has quietly gone out of date.

A sweep is good at finding what moved and bad at noticing what it left behind.
The evidence is in the logs: a refresh read the CE ticket, correctly recorded
that both files had been re-uploaded, and left the item still titled as the job
of re-uploading them. It knew. It wrote the fact into `progress_note`, which is
additive and safe, and never went back to reshape the item, which is the actual
job. The same sweep left a chase date four days in the past and a thread
stamped days before the ticket's newest event.

None of that needs judgement to spot, so none of it should depend on an agent
choosing to look. This is the part a script can check: dates that have passed,
records that disagree with each other, work that points at something closed.
Whatever it prints is a thing the last sweep should have done and did not.

It never writes. Run it at the end of a refresh, fix what it lists, run it again.

    ./audit.py            everything, grouped, worst first
    ./audit.py --quiet    only the count, for a gate
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from datetime import date

import board as B
import io_util
import plugins
import settings

DATE_IN = re.compile(r"\d{4}-\d{2}-\d{2}")
STALE_HOURS = 6


def as_date(text: object) -> date | None:
    """The first ISO date in a string, when there is one.

    Half these fields hold a condition rather than a date, "at the next session if
    the ticket stays quiet", and that is a legitimate way to write a chase. Only
    the ones that committed to a day can be late.
    """
    found = DATE_IN.search(str(text or ""))
    if not found:
        return None
    try:
        return date.fromisoformat(found.group(0))
    except ValueError:
        return None


def days_past(text: object) -> int | None:
    day = as_date(text)
    return None if day is None else (settings.today() - day).days


class Report:
    """Findings, grouped by how much they mislead the owner."""

    def __init__(self) -> None:
        self.groups: dict[str, list[str]] = {}

    def add(self, group: str, line: str) -> None:
        self.groups.setdefault(group, []).append(line)

    @property
    def total(self) -> int:
        return sum(len(v) for v in self.groups.values())


def check_dates(b: dict, rep: Report) -> None:
    """Dates that have come and gone.

    A chase date is a promise the owner made to themselves. Once it passes, the page has to say so
    rather than keep showing it in the same grey as next Tuesday.
    """
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        where = f"{item.get('id')} ({ticket.get('ref')})"
        waits = item.get("waits_on") or {}
        hold = item.get("hold") or {}

        late = days_past(waits.get("chase_on"))
        if late is not None and late > 0:
            rep.add(
                "Chase dates that have passed",
                f"  {where}: chase was due {waits['chase_on']}, {late} days ago, "
                f"still waiting on {waits.get('who', 'someone')}. Chase it, or move "
                f"the date to when you actually will.",
            )
        revisit = days_past(hold.get("revisit"))
        if revisit is not None and revisit > 0:
            rep.add(
                "Chase dates that have passed",
                f"  {where}: held until {hold['revisit']}, {revisit} days ago. "
                f"Lift the hold or set a new date.",
            )
        if item.get("state") == "waiting" and not waits.get("chase_on"):
            rep.add(
                "Waiting on someone, with nothing to bring it back",
                f"  {where}: with {waits.get('who', 'someone')} since "
                f"{waits.get('since', 'who knows')}, no chase date. It will sit "
                f"there forever. Give it a date or a condition.",
            )


def check_freshness(b: dict, rep: Report) -> None:
    """Threads nobody has looked at since the ticket last moved.

    Two different facts live on a thread. `last_at` is the newest message in it,
    which stays old and honest when the thread is quiet. `checked` is when a sweep
    last looked at it. The stale case this catches is the second one: an event
    landed on the ticket and nobody has since opened the thread it might have come
    from, so the next sweep reads from the wrong point. Comparing `last_at` alone
    flagged every quiet thread on a moving ticket forever, which is why sweeps
    re-read all of them every time; comparing the later of the two fixes that,
    because a thread looked at today clears even when nothing new was said in it.
    """
    for ticket in b.get("tickets", []):
        active = [i for i in ticket.get("items", []) if B.is_open(i)]
        if active:
            summary = str(ticket.get("where_it_stands") or "")
            dates = {(i.get("waits_on") or {}).get("chase_on") for i in active}
            chases = re.findall(r"\bchase(?: on| by)?[: ]+\s*(\d{4}-\d\d-\d\d)", summary, re.I)
            if any(day not in dates for day in chases):
                rep.add("Outdated ticket summaries",
                        f"  {ticket.get('ref')}: the summary quotes a different chase date from the open items.")
            if re.match(r"^\s*(?:\[[^]]+\]\s*)?freshness check:", summary, re.I):
                rep.add("Outdated ticket summaries",
                        f"  {ticket.get('ref')}: replace the check log with the current decision and next step.")
        events = ticket.get("events") or []
        newest = max((as_date(e.get("on")) for e in events if as_date(e.get("on"))), default=None)
        if newest is None:
            continue
        for th in ticket.get("threads") or []:
            looked = max(
                (d for d in (as_date(th.get("checked")), as_date(th.get("last_at"))) if d),
                default=None,
            )
            if looked is not None and looked < newest:
                rep.add(
                    "Threads not looked at since the ticket last moved",
                    f"  {ticket.get('ref')}: thread \"{th.get('label', '')[:40]}\" "
                    f"last looked at {th.get('checked') or th.get('last_at')}, but the "
                    f"ticket has an event on {newest}. Open it and set `checked` (and "
                    f"`last_at` if a newer message is there), or the next sweep re-reads it.",
                )

    stamp = b.get("checked_at")
    if stamp:
        then = io_util.parse_iso(stamp, default_tz=settings.tz())
        if then is None:
            rep.add("The board itself", f"  checked_at is not a timestamp: {stamp!r}")
        else:
            age = (settings.now() - then).total_seconds()
            if age > STALE_HOURS * 3600:
                rep.add(
                    "The board itself",
                    f"  checked_at is {int(age // 3600)}h old ({stamp}). Anything "
                    f"read off the page now is a guess.",
                )


def check_wiring(b: dict, rep: Report) -> None:
    """Numbers and links that point at nothing, or at something already finished."""
    all_items = B.items(b)
    index = {str(i.get("id")): (t, i) for t, i in all_items}

    for ticket, item in all_items:
        if not B.is_open(item):
            continue
        where = f"{item.get('id')} ({ticket.get('ref')})"
        after = item.get("after")
        if not after:
            continue
        lead = index.get(str(after))
        if lead is None:
            rep.add(
                "Sequencing that points at nothing",
                f"  {where}: after={after}, and there is no item {after}. It will "
                f"never unblock, so it shows as a job that is not one.",
            )
        elif not B.is_open(lead[1]):
            rep.add(
                "Sequencing already spent",
                f"  {where}: after={after}, which closed. Harmless, but drop the "
                f"field so the queue reads true.",
            )

    ids = [str(i.get("id")) for _, i in all_items]
    dupes = sorted(n for n, c in Counter(ids).items() if c > 1)
    if dupes:
        rep.add(
            "Two items sharing a number",
            f"  {', '.join(dupes)}. \"Do 20\" is ambiguous and ./tick.py picks one "
            f"at random. Renumber before anything else.",
        )

    highest = max((int(n) for n in ids if n.isdigit()), default=0)
    if b.get("next_id", 0) <= highest:
        rep.add(
            "The board itself",
            f"  next_id is {b.get('next_id')} but the highest item is {highest}. "
            f"The next writer will collide.",
        )


def check_closed_tickets(b: dict, rep: Report) -> None:
    """Work still open under a ticket Asana says is finished."""
    for ticket in b.get("tickets", []):
        asana = ticket.get("asana") or {}
        if not asana.get("completed"):
            continue
        live = [
            i for i in ticket.get("items", [])
            if B.is_open(i) and not i.get("keep_after_close")
        ]
        if live:
            nums = ", ".join(str(i.get("id")) for i in live)
            rep.add(
                "Open work on a ticket Asana has closed",
                f"  {ticket.get('ref')} is completed in Asana, but {nums} "
                f"{'is' if len(live) == 1 else 'are'} still open. Close them, or move "
                f"work that outlives it to the open ticket it belongs to: drop it here "
                f"with a note naming the new number, and add it there as a new item.",
            )


def check_asana_status(b: dict, rep: Report) -> None:
    """A Status in Asana that the timeline has moved past, and a stale should.

    The first is the owner's to change, and the card says so. The second is the
    sweep's: a `status_should` Asana already agrees with, still on the board.
    """
    for ticket in b.get("tickets", []):
        asana = ticket.get("asana") or {}
        should = B.status_behind(ticket)
        if should:
            rep.add(
                "Asana Status behind what happened",
                f"  {ticket.get('ref')} says {asana.get('status') or 'nothing'} in Asana, "
                f"should be {should}" + (f": {asana['status_why']}" if asana.get("status_why") else "."),
            )
        elif asana.get("status_should") and not asana.get("completed"):
            rep.add(
                "Asana Status behind what happened",
                f"  {ticket.get('ref')}: Asana already says {asana['status_should']}. "
                f"Take asana.status_should and status_why off the ticket.",
            )
        # The build says the ticket has moved on and nobody has said so yet.
        built = B.status_from_build(ticket)
        if built and not should:
            bld = (ticket.get("internal_ticket") or {}).get("build") or {}
            rep.add(
                "Asana Status behind what happened",
                f"  {ticket.get('ref')} says {asana.get('status') or 'nothing'} in Asana, but "
                f"{bld.get('kt', 'its build')} is {bld.get('stage')}, which is {built}. "
                f"Write asana.status_should and status_why.",
            )


def check_duplicate_targets(b: dict, rep: Report) -> None:
    """Two open drafts on one ticket addressed to the same person, or an item
    duplicating work the desk already handles in its own UI.

    Two drafts to the same target are one comment, not two. Likewise, changing a
    ticket's Asana Status is already offered by `asana.status_should` (`Set in
    Asana`), and raising builds for the recurring prioritization round is already
    on the `Prioritization` card (`by Raise builds`). Adding a numbered item for
    either puts the same task on the page and the calendar twice.
    """
    for ticket in b.get("tickets", []):
        seen: dict[str, list[str]] = {}
        for item in ticket.get("items", []):
            if not B.is_open(item):
                continue
            ident = str(item.get("id"))
            title = str(item.get("title") or "")
            steps = [str(s) for s in item.get("steps") or [] if isinstance(s, str)]
            has_draft = any(B.unsent(d) for d in B.drafts(item))
            if (
                item.get("state") == "todo"
                and steps
                and not B.open_steps(item)
                and not has_draft
            ):
                rep.add(
                    "All steps ticked on an item still marked With you",
                    f"  {ident} ({ticket.get('ref')}): all {len(steps)} step(s) are ticked "
                    f"in steps_done and no unsent draft remains. Close it with "
                    f"`./core/tick.py {ident}`.",
                )
            if not has_draft and len(steps) <= 1 and re.search(
                r"\bset\b.*\bstatus\b.*\bin asana\b", title, re.I
            ):
                rep.add(
                    "Duplicate task already handled by the desk",
                    f"  {ident} ({ticket.get('ref')}): \"{title[:60]}\" duplicates the "
                    f"ticket's Set in Asana button (asana.status_should). Drop the item "
                    f"and use asana.status_should + status_why instead.",
                )
            if not has_draft and re.search(
                r"\bprioriti[sz]ation round\b", title, re.I
            ):
                rep.add(
                    "Duplicate task already handled by the desk",
                    f"  {ident} ({ticket.get('ref')}): \"{title[:60]}\" duplicates the "
                    f"Prioritization card and the calendar's 'by Raise builds' entry. "
                    f"Drop the item and keep the build in prioritization.builds instead.",
                )
            for d in B.drafts(item):
                if not B.unsent(d):
                    continue
                target = str(d.get("target") or "").strip().lower()
                if target:
                    seen.setdefault(target, []).append(ident)
        for target, nums in seen.items():
            if len(nums) > 1:
                rep.add(
                    "Several drafts going to the same place",
                    f"  {ticket.get('ref')}: items {', '.join(nums)} all draft to "
                    f"\"{target[:50]}\". Merge them onto the oldest number and drop "
                    f"the rest.",
                )


def check_form_channels(b: dict, rep: Report) -> None:
    """A new post to a workflow-only channel that skips the form's fields.

    Some teams take requests only through a Slack workflow form, so a free post
    there is the wrong message to paste. `slack.form_channels` in config.json
    names them and their fields. A reply in an existing thread is not a new
    request: its link carries a thread_ts or its target says reply.

    A channel whose workflow first asks which kind of request it is (Bug,
    Feature, Question) lists each kind under `forms`, and a draft passes when it
    fills every field of any one of them.
    """
    forms = [f for f in settings.section("slack").get("form_channels") or []
             if isinstance(f, dict) and (f.get("fields") or f.get("forms"))]
    if not forms:
        return
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        for d in B.drafts(item):
            if not B.unsent(d):
                continue
            target = str(d.get("target") or "")
            link = str(d.get("link") or "")
            if "thread_ts=" in link or "reply" in target.lower():
                continue
            for form in forms:
                names = [str(form.get(k)) for k in ("channel", "name") if form.get(k)]
                if not any(n in target or n in link for n in names):
                    continue
                body = str(d.get("body_en") or d.get("body") or "")
                kinds = [k for k in (form.get("forms") or []) if isinstance(k, dict) and k.get("fields")]
                if form.get("fields"):
                    kinds.append(form)
                gaps = [[str(x) for x in k["fields"] if str(x) not in body] for k in kinds]
                missing = min(gaps, key=len) if gaps else []
                if missing:
                    rep.add(
                        "Workflow requests not in the form's fields",
                        f"  {item.get('id')} ({ticket.get('ref')}): \"{target[:50]}\" is "
                        f"missing {', '.join(missing)}.",
                    )


RUBY = re.compile(r"\{([^|{}]+)\|[^{}]+\}")
MENTION_LINE = re.compile(r"^\s*(?:cc\s*)?@\S+(?:\s+@\S+)*\s*$", re.I)
# 「〇〇の件ですが、」「〇〇について、」; a counted 件 (「27件は、」) is news, not a topic.
TOPIC_OPENER_JA = re.compile(r"^.{2,60}?(?:(?<![0-9０-９何数])件|について|に関して)(?:ですが|では|は|で)?[、,]")
TOPIC_OPENER_EN = re.compile(
    r"^(?:regarding\b|re:|as for\b|as regards\b|about the\b|on the [^:.]{2,80}:)", re.I
)


def _opening_sentence(text: str) -> str:
    """The first line that is not an @mention or CC line, cut at its first full stop."""
    for line in RUBY.sub(r"\1", text).splitlines():
        line = line.strip()
        if line and not MENTION_LINE.match(line):
            return re.split(r"[。.!?！？]", line, maxsplit=1)[0]
    return ""


def check_comment_restates_ticket(b: dict, rep: Report) -> None:
    """A draft posted in an Asana ticket that opens by saying which ticket it is.

    The reader of an Asana comment is standing in that ticket, under its title
    and the comments before it, so 「〇〇の件ですが、」 or "Regarding the X" is
    a line they skip. Only Asana drafts are checked: a Slack post or a spoken
    line has no ticket open beside it and should still say what it is about.
    """
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        names = [str(ticket.get(k) or "").strip() for k in ("ref", "title_ja", "title_en")]
        names = [n for n in names if len(n) >= 3]
        for n, d in enumerate(B.drafts(item), 1):
            if not B.unsent(d):
                continue
            target = str(d.get("target") or "").lower()
            link = str(d.get("link") or "").lower()
            if "slack" in target or "slack" in link:
                continue
            if "app.asana.com" not in link and "comment" not in target:
                continue
            hits = []
            for field in ("body_ruby", "body_en", "body"):
                first = _opening_sentence(str(d.get(field) or ""))
                if not first:
                    continue
                if TOPIC_OPENER_JA.match(first) or TOPIC_OPENER_EN.match(first):
                    hits.append(first)
                elif any(first.startswith(nm) for nm in names):
                    hits.append(first)
            if hits:
                rep.add(
                    "Asana comment opens by naming its own ticket",
                    f"  {item.get('id')} draft {n} ({ticket.get('ref')}): \"{hits[0][:50]}\". "
                    f"The reader is already in that ticket; open with the news instead.",
                )
            body = str(d.get("body_ruby") or d.get("body_en") or d.get("body") or "")
            own = re.search(r"/task/(\d+)", link) or re.search(r"\((\d{12,})\)", target)
            if own and re.search(rf"app\.asana\.com/\S*?{own.group(1)}", body):
                rep.add(
                    "Asana comment links its own ticket",
                    f"  {item.get('id')} draft {n} ({ticket.get('ref')}): the body links "
                    f"task {own.group(1)}, the ticket it is posted in. Drop the link.",
                )
            if body and "@" not in body:
                rep.add(
                    "Asana comment @s nobody",
                    f"  {item.get('id')} draft {n} ({ticket.get('ref')}): an Asana comment "
                    f"with no @mention notifies nobody. @ whoever asked or owns the ticket.",
                )


REMIND_MAX = 3


def check_reminders(b: dict, rep: Report) -> None:
    """Phone reminders are for the job that must not be missed, so few and current.

    Every open job once went to Apple Reminders and the owner learned to ignore
    them all. A `remind` whose day has passed has already rung; one past the cap
    is a sign the bar slipped.
    """
    today = settings.today()
    live = []
    for ticket, item in B.items(b):
        rem = item.get("remind")
        if not isinstance(rem, dict) or not B.is_open(item):
            continue
        on = as_date(rem.get("on"))
        if on and on < today:
            rep.add(
                "Reminder that has already rung",
                f"  {item.get('id')} ({ticket.get('ref')}): remind.on {rem.get('on')} has "
                f"passed. Set `remind` to null, or move it if the moment moved.",
            )
        else:
            live.append(str(item.get("id")))
    if len(live) > REMIND_MAX:
        rep.add(
            "Too many phone reminders",
            f"  {len(live)} jobs carry `remind` ({', '.join(live)}). Keep it to the "
            f"{REMIND_MAX} where missing the moment does real harm.",
        )


def check_terminal_steps(b: dict, rep: Report) -> None:
    """A step telling the owner to type a command the page does in one press.

    "Then ./tick.py 52 once it is posted" sent them to a terminal for the move
    every draft ends in. The Posted it bar under each draft does it, and says
    what it will do; `reply_from` and `expects_reply` on the draft are how a
    writer tells it, not a step.
    """
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        for step in B.open_steps(item):
            if "tick.py" in str(step):
                rep.add(
                    "A step that needs a terminal",
                    f"  {item.get('id')} ({ticket.get('ref')}): \"{str(step)[:70]}\". "
                    f"Take it out: the draft's Posted it button moves the job.",
                )


# A step starts with a verb. One that starts with a determiner is describing.
STATUS_START = re.compile(r"^(?:The|All|Both|None|Nothing|Still|Already|So far|As of)\b")
MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
BARE_REF = re.compile(
    rf"\bthe \d+\b(?!:\d)(?! (?:{MONTHS}|accounts?|bills?|days?|menus?|files?|rates?|held|"
    rf"documents?|statements?|products?|rows?|cases?|minutes?|hours?)\b)"
)
# A step that only goes somewhere. "Open the canvas, section 3" followed by
# "Paste the entry below" was one job drawn as two boxes to tick.
GO_START = re.compile(r"^(?:On [^,]+, )?(?:open|go to|navigate to|find)\b", re.I)
DOES = re.compile(
    r"\b(?:paste|post|add|write|check|compare|copy|reply|send|set|ask|tell|read|"
    r"mark|fill|update|change|move|comment|confirm|delete|remove|answer|note)\b", re.I
)


def check_step_shape(b: dict, rep: Report) -> None:
    """Steps that are not steps.

    One item once had five: a status ("The new hold has been on since Tuesday"),
    an instruction with no outcome ("Write down the time they went on"), and
    "the 40" and "both codes" with nothing to say what they were. Each step is a
    thing the owner does now. Status goes in `where_it_stands`, a list of accounts
    in a `prepared` table, and a number is a group with a name.
    """
    account_re = plugins.account_pattern()
    for ticket, item in B.items(b):
        if not B.is_open(item) or item.get("state") == "waiting":
            continue
        where = f"  {item.get('id')} ({ticket.get('ref')})"
        live = {k: d for k, d in enumerate(B.drafts(item), 1) if B.unsent(d)}
        for n, step in enumerate(item.get("steps") or [], 1):
            text = str(step)
            if B.step_done(item, text):
                continue
            # The UI numbers drafts including sent history. A live step must
            # never direct the owner to post a missing or already sent draft.
            for match in re.finditer(r"\b(?:post|send|submit|use|with)\s+draft\s+(\d+)\b", text, re.I):
                number = int(match.group(1))
                if number not in live or live[number].get("step") not in (None, n):
                    linked = [k for k, d in live.items() if d.get("step") == n]
                    rep.add("Steps pointing to unavailable drafts",
                            f"{where} step {n} names draft {number}. Unsent drafts for this step: "
                            f"{linked or sorted(live)}. Correct the step or remove the obsolete instruction.")
            if len(text) > 260:
                rep.add("Steps that are not steps",
                        f"{where} step {n} is {len(text)} characters. One action per "
                        f"step; the detail goes in prepared.")
            if len(account_re.findall(text)) > 2:
                rep.add("Steps that are not steps",
                        f"{where} step {n} lists {len(account_re.findall(text))} accounts. "
                        f"Put them in a prepared table and point at it.")
            if STATUS_START.match(text):
                rep.add("Steps that are not steps",
                        f"{where} step {n} reads as status: \"{text[:60]}\". Move it to "
                        f"where_it_stands.")
            elif BARE_REF.search(text):
                rep.add("Steps that are not steps",
                        f"{where} step {n} says \"{BARE_REF.search(text).group(0)}\" with "
                        f"nothing to say what it is. Name the group.")
            if GO_START.match(text) and not DOES.search(text):
                rep.add("Steps that are not steps",
                        f"{where} step {n} only goes somewhere: \"{text[:60]}\". Fold the "
                        f"place into the step that acts there.")


def check_milestones(b: dict, rep: Report) -> None:
    """A milestone phase that cannot tell the owner what to do.

    A live phase once read "the client, then Kraken" after the client had handed over:
    two owners, one of them finished, and no job behind it. A live phase names
    the jobs that move it, and one owner.
    """
    today = settings.today()
    open_ids = {str(it.get("id")) for _, it in B.items(b) if B.is_open(it)}
    for ms in b.get("milestones") or []:
        for n, p in enumerate(ms.get("phases") or [], 1):
            where = f"  {ms.get('id')} phase {n} (\"{str(p.get('what', ''))[:50]}\")"
            if re.search(r",? then |→|->", str(p.get("who", ""))):
                rep.add("Milestone phases that do not say who acts",
                        f"{where}: who is \"{p['who']}\". Split the finished handover "
                        f"into a done phase and give the rest one owner.")
            if p.get("state") in ("now", "blocked"):
                open_items = [i for i in p.get("items") or [] if str(i) in open_ids]
                if not open_items:
                    rep.add("Milestone phases that do not say who acts",
                            f"{where} is {p['state']} with no open item. Name the job "
                            f"that moves it, or move the phase on.")
                if (d := as_date(p.get("due"))) and d < today:
                    rep.add("Milestone phases that do not say who acts",
                            f"{where} was due {p['due']} and is still {p['state']}.")


def prepared_outdated(ticket: dict, item: dict) -> date | None:
    """Use the same evidence date on the card and in the sweep audit."""
    built = as_date((item.get("prepared") or {}).get("built_at"))
    if not built or not B.is_open(item):
        return None
    return max((d for e in ticket.get("events") or []
                if (d := as_date(e.get("on"))) and d > built), default=None)


def check_prepared(b: dict, rep: Report) -> None:
    """Prepared work built before the ticket last moved.

    The `prepared` block is the answer to a question asked at a point in time. If
    the ticket has moved since, the conclusion on the card may be answering the
    old question, and the owner reads that block as current.
    """
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        prepared = item.get("prepared") or {}
        newest = prepared_outdated(ticket, item)
        if newest:
            rep.add(
                "Prepared work older than the ticket",
                f"  {item.get('id')} ({ticket.get('ref')}): prepared "
                f"{prepared.get('built_at')}, ticket moved {newest}. Re-read it "
                f"before trusting the conclusion on the card.",
            )


# What a prepared block may hold before it is a pile rather than an answer. The
# card shows the conclusion and what is open; past this the rest is noise the
# owner skips, and every ask and sweep that reads the item pays for it again.
MAX_FINDINGS = 4
MAX_FILES = 6


def check_prepared_size(b: dict, rep: Report) -> None:
    """A prepared block grown past what anyone reads.

    Condensing is safe: `board.save()` moves what a sweep cuts into
    `prepared.earlier`, and `digest.py --item` leaves `earlier` out, so the cut
    is kept and stops costing a read."""
    for ticket, item in B.items(b):
        if not B.is_open(item):
            continue
        p = item.get("prepared") or {}
        n_find, n_files = len(p.get("findings") or []), len(p.get("files") or [])
        if n_find > MAX_FINDINGS or n_files > MAX_FILES:
            rep.add(
                "Prepared block too long to read",
                f"  {item.get('id')} ({ticket.get('ref')}): {n_find} findings, {n_files} files. "
                f"Rewrite it whole: the conclusion, {MAX_FINDINGS} findings at most, and only "
                f"the files that go out with a draft (tagged \"draft\": N) or that the owner opens.",
            )


def check_sessions(b: dict, rep: Report) -> None:
    """A script written for a room that has already happened."""
    today = settings.today()
    sessions = b.get("sessions") or []
    past = [s for s in sessions if (as_date(s.get("date")) or today) < today]
    for s in past:
        rep.add(
            "Sessions that have been and gone",
            f"  {s.get('date')} {s.get('at', '')} {s.get('label') or s.get('kind', '')}"
            f" is in the past and still listed. Drop it, or the page points at the "
            f"wrong room.",
        )
    for_date = as_date((b.get("script") or {}).get("for_date"))
    if for_date and for_date < today:
        rep.add(
            "Sessions that have been and gone",
            f"  script.for_date is {(b.get('script') or {}).get('for_date')}. What "
            f"the owner reads out is written for a session that is over.",
        )


def check_prioritization(b: dict, rep: Report) -> None:
    """Every build marked to raise has a short 1-sentence motivation and is not already in a Wave."""
    import prioritize as P

    for row in ((b.get("prioritization") or {}).get("builds") or []):
        if not isinstance(row, dict):
            continue
        k = P.kind(row)
        if k != "raise":
            continue
        why = str(row.get("why") or "").strip()
        if len(why) > 165 or ". " in why.rstrip("."):
            rep.add(
                "Prioritization motivation too long",
                f"  {row.get('kt', '?')}: `why` is {len(why)} chars / multi-sentence. "
                f"Keep `why` to one short sentence stating why this build needs raising now, "
                f"or set `push: false` if it does not need raising.",
            )


def check_stale_prose(b: dict, rep: Report) -> None:
    """Catch stale prose in `where_it_stands` and `internal_ticket.build` deterministically.

    Catches four common staleness patterns that survived past sweeps:
    1. Present/future reference to a closed item ("Item 141 posts ...").
    2. "Ready to post draft K" when draft K is no longer pending on an open item.
    3. Relative day words ("today", "tomorrow", "tonight", "this morning") on a
       ticket whose newest event is from an earlier day.
    4. Completed Asana ticket whose `internal_ticket.build.stage` is still "released"
       and waiting on client verification.
    """
    today = settings.today()
    items_by_id: dict[str, dict] = {}
    for _, item in B.items(b):
        items_by_id[str(item.get("id"))] = item

    active_item_re = re.compile(
        r"\bitem\s+#?(\d+)\s+(?:posts|sends|asks|checks|chases|confirms|follows|raises|updates|drafts|will\b|is\b|to\b)",
        re.IGNORECASE,
    )
    ready_draft_re = re.compile(r"\bready\s+to\s+(?:post|send)\b(?:\s+draft\s+#?(\d+))?", re.IGNORECASE)
    rel_day_re = re.compile(r"\b(today(?:'s)?|tomorrow(?:'s)?|tonight|this\s+morning)\b", re.IGNORECASE)

    for t in b.get("tickets", []):
        ref = t.get("ref", "?")
        asana = t.get("asana") or {}
        completed = bool(asana.get("completed")) or bool(t.get("closed"))
        open_items = [i for i in (t.get("items") or []) if B.is_open(i)]
        build = (t.get("internal_ticket") or {}).get("build")
        build = build if isinstance(build, dict) else {}

        newest_event = max(
            (as_date(e.get("on")) for e in (t.get("events") or []) if as_date(e.get("on"))),
            default=None,
        )

        if completed and str(build.get("stage") or "").strip().lower() == "released":
            recent = bool(open_items) or (newest_event is not None and (today - newest_event).days <= 14)
            wait = str(build.get("waiting_on") or "").strip()
            if recent and wait:
                rep.add(
                    "Stale ticket or build prose",
                    f"  {ref}: Asana ticket is completed, but internal_ticket.build.stage is still "
                    f"'released' (waiting_on={wait[:70]!r}). Update build.stage (e.g. 'verified') "
                    f"and clear or update waiting_on.",
                )

        if completed and not open_items:
            continue

        pending_draft_nums: set[str] = set()
        for oi in open_items:
            for n, d in enumerate(B.drafts(oi), 1):
                if B.unsent(d):
                    pending_draft_nums.add(str(n))

        fields = [
            ("where_it_stands", str(t.get("where_it_stands") or "")),
            ("internal_ticket.build.waiting_on", str(build.get("waiting_on") or "")),
        ]
        for fname, text in fields:
            if not text:
                continue
            for m in active_item_re.finditer(text):
                nid = m.group(1)
                target = items_by_id.get(nid)
                if target and not B.is_open(target):
                    rep.add(
                        "Stale ticket or build prose",
                        f"  {ref} ({fname}): mentions closed item #{nid} in active tense "
                        f"({m.group(0)!r}); rewrite to reflect current status.",
                    )
            for m in ready_draft_re.finditer(text):
                dnum = m.group(1)
                if (dnum and dnum not in pending_draft_nums) or (not dnum and not pending_draft_nums):
                    rep.add(
                        "Stale ticket or build prose",
                        f"  {ref} ({fname}): says {m.group(0)!r}, but no matching pending draft "
                        f"exists on this ticket; update prose to what happened.",
                    )
            if newest_event and newest_event < today:
                m_rel = rel_day_re.search(text)
                if m_rel:
                    rep.add(
                        "Stale ticket or build prose",
                        f"  {ref} ({fname}): uses relative day word {m_rel.group(0)!r}, "
                        f"but newest event is {newest_event.isoformat()}; replace with an "
                        f"explicit date or current state.",
                    )


CHECKS = (
    check_dates,
    check_freshness,
    check_wiring,
    check_closed_tickets,
    check_asana_status,
    check_duplicate_targets,
    check_form_channels,
    check_comment_restates_ticket,
    check_reminders,
    check_terminal_steps,
    check_step_shape,
    check_milestones,
    check_prepared,
    check_prepared_size,
    check_sessions,
    check_prioritization,
    check_stale_prose,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quiet", action="store_true", help="just the count")
    args = ap.parse_args()

    b = B.load(track_base=False)
    rep = Report()
    for check in CHECKS + plugins.audit_checks():
        check(b, rep)

    if args.quiet:
        print(f"{rep.total} things out of date")
        return 1 if rep.total else 0

    if not rep.total:
        print("Board audit: nothing out of date.")
        return 0

    print(f"Board audit: {rep.total} things the last sweep left behind.\n")
    for group, lines in rep.groups.items():
        print(f"{group}:")
        for line in lines:
            print(line)
        print()
    print("Every line above is a fix, not a warning. Make them, then run this again.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
