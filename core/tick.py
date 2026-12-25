#!/usr/bin/env python3
"""Move an item along, then rebuild the desk.

An item has one of three lives: it is with you, it is with somebody else, or it
is finished. Sending a message usually moves it to the middle one, and it comes
back to you on the same number when they reply.

    ./tick.py                            where everything is
    ./tick.py --rebuild                  redraw both pages, change nothing
    ./tick.py 4                          finished, nothing comes back
    ./tick.py 2 -w "Alex"                sent, ball is with Alex, chase in 2 working days
    ./tick.py 2 -w "Alex" -n "asked about the account-level hold"
    ./tick.py 2 --mine                   they replied, it is yours again
    ./tick.py 5 --dropped -n "the client answered it themselves"
    ./tick.py 1 --undo                   back to with you, forget the note
    ./tick.py 52 --draft 1               posted draft 1; the job moves once its last draft has gone
    ./tick.py 59 --step 1                step 1 is done (--undo to untick it); the job stays where it is

The page does the last one from the Posted it button on each draft, so nobody
should need a terminal for it: it waits on whoever the drafts expect a reply
from, or closes as sent when nothing comes back. -w overrides who, and --sent
with it says nothing comes back.

Numbers live on the board and are never reused, so "do 4" means the same thing
next week. State lives in `state/board.json` beside the item it describes.
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from typing import Callable

import board as B
import io_util
import keep
import notify
import people
import render
import render_desk
import render_desk_md
import settings
from render import after_posting, item_state

ROOT = settings.REPO
MARK = {
    "todo": "[ ]",
    "hold": "[!]",
    "waiting": "[~]",
    "done": "[x]",
    "sent": "[x]",
    "dropped": "[-]",
}


def _item_sort_key(row: tuple[dict, dict]) -> tuple[int, int, str]:
    raw = row[1].get("id", 99)
    num = B._int_id(raw)
    if num is not None:
        return (0, num, "")
    return (1, 0, str(raw))


def show(data: dict) -> None:
    rows = B.items(data)
    if not rows:
        print("nothing on the board")
        return
    tally: dict[str, int] = {}
    for ticket, item in sorted(rows, key=_item_sort_key):
        st = item_state(item)
        tally[st["state"]] = tally.get(st["state"], 0) + 1
        who = f" on {st['who']}" if st.get("who") else ""
        note = f"  ({st['note']})" if st.get("note") else ""
        label = "" if st["state"] == "todo" else f"{st['state']}{who}"
        print(
            f"{MARK.get(st['state'], '[ ]')} {item.get('id')}. {label.ljust(22)} "
            f"{ticket.get('ref', '')}: {item.get('title', '')}{note}"
        )
    finished = sum(n for s, n in tally.items() if s in B.CLOSED_STATES)
    print(
        f"\n{tally.get('todo', 0)} with you, {tally.get('hold', 0)} not yet, "
        f"{tally.get('waiting', 0)} with someone else, {finished} finished"
    )


def rebuild() -> None:
    if not B.BOARD.exists():
        return
    data = B.load(track_base=False)
    asks_path = settings.STATE_DIR / "asks.json"
    settings.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    glossed = render.apply_glossary(data)

    render_desk.load_asks(asks_path)
    html_out = settings.OUTPUT_DIR / "desk.html"
    io_util.atomic_write_text(html_out, render_desk.render(glossed), mode=0o600)

    render_desk_md.load_asks(asks_path)
    md_out = settings.OUTPUT_DIR / "desk.md"
    io_util.atomic_write_text(md_out, render_desk_md.render(glossed, people_loaded=True), mode=0o600)


def working_days_on(n: int) -> str:
    day = settings.today()
    while n:
        day += timedelta(days=1)
        n -= day.weekday() < 5
    return day.isoformat()


def _owned_status(ticket, d, target):
    if ticket is not None and d.get("asana_status"):
        asana = ticket.setdefault("asana", {})
        assignee = str(asana.get("assignee") or "").strip().lower()
        if not asana.get("completed") and assignee in settings.owner_aliases():
            want_st = str(d["asana_status"]).strip()
            if want_st and want_st != str(asana.get("status") or "").strip():
                asana["status_should"] = want_st
                asana["status_why"] = f"posted {target[:60]}"


def posted(
    item: dict,
    k: int,
    who: str,
    note: str,
    chase: str,
    close: bool = False,
    ticket: dict | None = None,
) -> str:
    """Draft `k` went. Mark it, and move the job if it was the last one.

    Returns what is wrong, or "" when it landed. A job with two messages is not
    finished by the first, so it stays with the owner and says which one has gone.
    `who` overrides who the job waits on; `close` says nothing comes back.
    """
    drafts = B.drafts(item)
    if not 1 <= k <= len(drafts):
        return f"there is no draft {k} (it has {len(drafts)})"
    d = drafts[k - 1]
    target = d.get("target") or f"draft {k}"
    if not B.unsent(d):
        return f"{target} is already marked sent"
    label, owed = after_posting(item, k)
    # The step that said to post it is done too, or the card goes on telling
    # the owner to send something they have just sent.
    sends = B.step_for_draft(item, d)
    if sends and not any(other is not d and B.unsent(other) and other.get("step") == sends
                         for other in drafts):
        step(item, sends)
    d["sent"] = True
    d["sent_at"] = B.now()
    _owned_status(ticket, d, target)
    said = note or f"posted: {target}"
    if label.endswith("more to send"):
        reply = who or render.replier(d)
        if reply and not close:
            d["pending_reply"] = reply
        item.setdefault("history", []).append(
            {"at": B.now(), "state": item.get("state", "todo"), "note": said}
        )
        return ""
    for sent in drafts:
        sent.pop("pending_reply", None)
    who = "" if close else who or owed
    if who:
        item.pop("hold", None)
        item["sent_by_you"] = True
        B.set_state(item, "waiting", said, who=who)
        item["waits_on"]["chase_on"] = chase or working_days_on(2)
    elif label == "say who replies" and not close:
        return "a reply is owed but the draft does not say from whom; add -w WHO"
    else:
        item.pop("hold", None)
        item["sent_by_you"] = True
        B.set_state(item, "sent", said)
    return ""


def step(item: dict, k: int, untick: bool = False) -> str:
    """Tick step `k` off, or put it back to do when `untick` says so.

    A step is a line of the owner's own checklist, not a move of the job: the job
    stays with whoever has it, and only its history learns the step went. Ticking
    a ticked step changes nothing, so a double click on the page cannot undo it.
    Returns what is wrong, or "" when it landed.
    """
    steps = [s for s in item.get("steps") or [] if isinstance(s, str)]
    if not 1 <= k <= len(steps):
        return f"there is no step {k} (it has {len(steps)})"
    text = steps[k - 1]
    ticked = item.get("steps_done") if isinstance(item.get("steps_done"), dict) else {}
    ticked = dict(ticked)
    if (text in ticked) != untick:
        return ""
    if untick:
        ticked.pop(text, None)
        said = f"step {k} back to do: {text[:80]}"
    else:
        ticked[text] = B.now()
        said = f"step {k} done: {text[:80]}"
    if ticked:
        item["steps_done"] = ticked
    else:
        item.pop("steps_done", None)
    if (
        not untick
        and item.get("state", "todo") == "todo"
        and not B.open_steps(item)
        and not any(B.unsent(d) for d in B.drafts(item))
    ):
        B.set_state(item, "done", said)
        return ""
    if untick and item.get("state") == "done":
        B.set_state(item, "todo", said)
        return ""
    item.setdefault("history", []).append(
        {"at": B.now(), "state": item.get("state", "todo"), "note": said}
    )
    return ""


_MOVE_FIELDS = ("state", "state_at", "state_note", "waits_on", "hold",
                "closed_at", "sent_by_you", "steps_done")


def _native_move(store, ticket, item, action, note, waiting, chase, sent, undo, draft, step_num):
    """Send one minimal job projection, never a ticket, draft body or timeline."""
    drafts = B.drafts(item)
    fields = {name: item[name] for name in _MOVE_FIELDS if name in item}
    messages = [{"open": B.unsent(d), "step": d.get("step"),
                 "expects_reply": d.get("expects_reply"), "pending_reply": d.get("pending_reply")}
                for d in drafts]
    extras = {}
    if draft is not None:
        if not 1 <= draft <= len(drafts):
            raise ValueError("Review the latest drafts.")
        message = drafts[draft - 1]
        target = message.get("target") or f"draft {draft}"
        note = note or f"posted: {target}"
        extras.update(draft=draft, sends=B.step_for_draft(item, message),
                      reply=render.replier(message), close=sent)
    stamp = B.now()
    result = store.delivery(job=fields, drafts=messages, action=action, at=stamp,
                            steps=[s for s in item.get("steps") or [] if isinstance(s, str)],
                            index=step_num, undo=undo, note=note, who=waiting,
                            chase=(chase or working_days_on(2)) if action in ("waiting", "posted") else chase,
                            **extras)
    after = result["job"]
    if len(result["pending"]) != len(drafts):
        raise ValueError("The draft list changed. Review the latest job.")
    for name in _MOVE_FIELDS:
        if name in after:
            item[name] = after[name]
        else:
            item.pop(name, None)
    if after["history"]:
        item.setdefault("history", []).extend(after["history"])
    if action in ("mine", "posted"):
        for d, pending in zip(drafts, result["pending"]):
            if pending is None:
                d.pop("pending_reply", None)
            else:
                d["pending_reply"] = pending
    if draft is not None:
        message.update(sent=True, sent_at=stamp)
        _owned_status(ticket, message, target)


def apply_move(
    ids: list[str],
    *,
    note: str = "",
    waiting: str = "",
    chase: str = "",
    mine: bool = False,
    sent: bool = False,
    dropped: bool = False,
    undo: bool = False,
    draft: int | None = None,
    step_num: int | None = None,
    rebuild_fn: Callable[[], object] | None = None,
    remind: bool = True,
    data: dict | None = None,
    native=None,
    save_job: Callable[[str], None] | None = None,
) -> tuple[bool, str, dict | None]:
    """Apply a tick transition in-process, save the board, and rebuild outputs.

    Shared by the CLI (`main()`) and `serve.py` so UI clicks execute in-process
    with identical history, draft, step, and backup semantics.
    """
    if not B.BOARD.exists():
        return False, f"no board yet. Run: {settings.command()} refresh", None
    if data is None:
        data = B.load()
    missing = [i for i in ids if B.by_id(data, i)[1] is None]
    if missing:
        return False, f"no item numbered {', '.join(missing)}", None

    if save_job is None:
        people.load(data)
    for ident in ids:
        ticket, item = B.by_id(data, ident)
        if native is not None:
            action = ("step" if step_num is not None else "posted" if draft is not None else
                      "mine" if mine or undo else "waiting" if waiting else "dropped" if dropped
                      else "sent" if sent else "chase" if chase else "done")
            try:
                _native_move(native, ticket, item, action, note, waiting, chase, sent, undo, draft, step_num)
            except ValueError as exc:
                return False, str(exc), None
            continue
        if step_num is not None:
            problem = step(item, step_num, undo)
            if problem:
                return False, f"{ident}: {problem}", None
            continue
        if draft is not None:
            problem = posted(
                item, draft, waiting or "", note, chase, sent, ticket=ticket
            )
            if problem:
                return False, f"{ident}: {problem}", None
            continue
        if undo or mine:
            item.pop("hold", None)
            item.pop("waits_on", None)
            for d in B.drafts(item):
                d.pop("pending_reply", None)
            item["sent_by_you"] = False
            B.set_state(item, "todo", note)
            continue
        if waiting:
            item["sent_by_you"] = True
            B.set_state(item, "waiting", note, who=waiting)
            # Every wait gets a day, or it drops off the week strip and nobody
            # chases it. Two working days is the follow-up nudge most tools
            # default to; --chase overrides it.
            item["waits_on"]["chase_on"] = chase or working_days_on(2)
        elif dropped:
            B.set_state(item, "dropped", note)
        elif sent:
            B.set_state(item, "sent", note)
        elif chase:
            # --chase on its own: set the chase date on an item already waiting,
            # without moving its state or resetting how long it has been there.
            # `waits_on` may be null on a job that was never with anyone.
            if not isinstance(item.get("waits_on"), dict):
                item["waits_on"] = {}
            item["waits_on"]["chase_on"] = chase
        else:
            B.set_state(item, "done", note)

    # Snapshot before writing, the same as every agent run does. tick.py is the
    # most frequent writer, so it should not be the one without a way back.
    try:
        if save_job is None:
            keep.keep("tick")
            B.save(data)
        else:
            save_job("tick")
    except ValueError as exc:
        return False, str(exc), None
    if rebuild_fn is not None:
        rebuild_fn()
    else:
        rebuild()
    if remind:
        notify.sync_reminders_bg()
    return True, "", data


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("ids", nargs="*", help="item numbers from the desk")
    parser.add_argument("-n", "--note", default="", help="what happened, in a few words")
    parser.add_argument("-w", "--waiting", metavar="WHO", help="sent, now with this person")
    parser.add_argument(
        "--chase",
        metavar="WHEN",
        default="",
        help="when to chase if they stay quiet: a date (2026-09-16) or a condition. "
        "Use with -w, or on its own to set it on an item already waiting.",
    )
    parser.add_argument("--mine", action="store_true", help="it is back with you")
    parser.add_argument("--sent", action="store_true", help="finished, and it was a message")
    parser.add_argument("--dropped", action="store_true", help="finished, no longer worth doing")
    parser.add_argument("--undo", action="store_true", help="back to with you, clear the note")
    parser.add_argument(
        "--draft",
        metavar="K",
        type=int,
        help="draft K (1 is `draft`, 2 on are `drafts`) was posted. The job waits on "
        "whoever it expects a reply from (or -w), closes as sent when nothing comes "
        "back, and stays with you while another draft is still to send.",
    )
    parser.add_argument(
        "--step",
        metavar="K",
        type=int,
        help="step K is done (with --undo, back to do). The job's state does not move.",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="redraw both pages from the board without moving anything",
    )
    args = parser.parse_args()

    if not B.BOARD.exists():
        print(f"no board yet. Run: {settings.command()} refresh", file=sys.stderr)
        return 1

    # An agent that has just edited the board needs the pages redrawn and has no
    # state to move. It used to read this file to find the two render commands.
    if args.rebuild:
        rebuild()
        print(f"{settings.client_rel(settings.OUTPUT_DIR / 'desk.html')} and "
              f"{settings.client_rel(settings.OUTPUT_DIR / 'desk.md')} rebuilt from the board")
        if not args.ids:
            return 0

    if not args.ids:
        show(B.load(track_base=False))
        return 0

    ok, err, data = apply_move(
        args.ids,
        note=args.note,
        waiting=args.waiting or "",
        chase=args.chase,
        mine=args.mine,
        sent=args.sent,
        dropped=args.dropped,
        undo=args.undo,
        draft=args.draft,
        step_num=args.step,
    )
    if not ok:
        print(err, file=sys.stderr)
        return 1
    assert data is not None
    # A person at a terminal wants the whole list back. An agent or the page
    # wants to know the move landed, and the whole list is 24KB it then re-reads
    # on every later turn of its run, so it gets the moved items only.
    if sys.stdout.isatty():
        show(data)
    else:
        for ident in args.ids:
            ticket, item = B.by_id(data, ident)
            st = item_state(item)
            who = f" on {st['who']}" if st.get("who") else ""
            print(f"{ident}. {st['state']}{who}  {ticket.get('ref', '')}: {item.get('title', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
