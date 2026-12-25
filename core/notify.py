#!/usr/bin/env python3
"""Proactive background automation and macOS notifications for the desk.

Runs every 10 minutes via `com.DANDORI.doctor` (`launchd.py`) and handles
zero-touch background automation so the owner does not have to run manual
commands or shortcuts:

1. Auto-Prep Before Rooms: within 70 minutes before any client or speaking
   session today (`config.json` `meeting` and `meeting.also`, or `sessions`),
   if `script.for_date` is not yet built for today (or if the afternoon weekly
   needs a fresh `13:00` script after the morning standup), starts `DANDORI prep`
   automatically in the background.
2. Calendar, connection monitoring and incremental updates are scheduled by
   serve.py. This job never races them with another sweep or login.
3. Proactive Notifications & Apple Reminders Sync: sends native macOS alerts
   15 minutes before meetings and on Prioritization Eve, and keeps Apple
   Reminders (`remind.py`) synced with the rare jobs that carry `remind`.

    ./core/notify.py --check            run all automatic checks and actions
    ./core/notify.py --sync-reminders   sync the jobs with `remind` to Apple Reminders
    ./core/notify.py --send "Title" "Message"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

CORE = Path(__file__).resolve().parent
sys.path.insert(0, str(CORE))

import board as B  # noqa: E402
import calendar_sync  # noqa: E402
from desk_client import desk_request  # noqa: E402
import io_util  # noqa: E402
import prioritize  # noqa: E402
import remind  # noqa: E402
import settings  # noqa: E402

SEEN_FILE = settings.STATE_DIR / "notify-seen.json"
REFRESH_LOCK = settings.STATE_DIR / "refresh.lock"


def _load_seen() -> dict:
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_seen(seen: dict) -> None:
    import io_util  # noqa: E402

    io_util.ensure_private_dir(settings.STATE_DIR)
    io_util.atomic_write_text(
        SEEN_FILE,
        json.dumps(seen, ensure_ascii=False, indent=1) + "\n",
        mode=0o600,
    )


_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_applescript_text(text: str) -> str:
    return _CTRL_RE.sub(" ", str(text or "")).strip()


def _quote(text: str) -> str:
    cleaned = _clean_applescript_text(text)
    return '"' + cleaned.replace("\\", "\\\\").replace('"', '\\"') + '"'


def send_notification(title: str, message: str, subtitle: str = "", sound: str = "Glass") -> bool:
    """Display a native macOS banner notification via osascript argv (no interpolation)."""
    if sys.platform != "darwin":
        return False
    clean_msg = _clean_applescript_text(message)
    clean_title = _clean_applescript_text(title)
    clean_sub = _clean_applescript_text(subtitle)
    clean_sound = _clean_applescript_text(sound)
    args = [clean_msg, clean_title]
    expr = "display notification (item 1 of argv) with title (item 2 of argv)"
    if clean_sub:
        args.append(clean_sub)
        expr += f" subtitle (item {len(args)} of argv)"
    if clean_sound:
        args.append(clean_sound)
        expr += f" sound name (item {len(args)} of argv)"
    res = subprocess.run(
        ["osascript", "-e", "on run argv", "-e", expr, "-e", "end run", "--", *args],
        capture_output=True, text=True, check=False, timeout=5,
    )
    return res.returncode == 0


def notify_once(key: str, title: str, message: str, subtitle: str = "") -> bool:
    """Send a notification only if `key` has not already been sent."""
    seen = _load_seen()
    if key in seen:
        return False
    ok = send_notification(title, message, subtitle=subtitle)
    if ok:
        seen[key] = settings.now().isoformat(timespec="minutes")
        if len(seen) > 250:
            for old_k in list(seen.keys())[:-250]:
                seen.pop(old_k, None)
        _save_seen(seen)
    return ok


def _mark_done(key: str) -> bool:
    """Record an automatic action key so it only triggers once per window."""
    seen = _load_seen()
    if key in seen:
        return False
    seen[key] = settings.now().isoformat(timespec="minutes")
    _save_seen(seen)
    return True


def _sweep_busy() -> bool:
    """Whether a refresh, prep, or post run is currently in flight."""
    if os.name != "nt" and REFRESH_LOCK.exists():
        try:
            pid = int(REFRESH_LOCK.read_text(encoding="utf-8").split()[0])
            if pid <= 0:
                raise ValueError("Invalid process ID")
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, IndexError):
            pass
    try:
        return desk_request("status", timeout=1.5).get("state") in ("running", "signing_in")
    except (OSError, ValueError):
        return False


def _trigger_desk_job(job: str, reason: str) -> bool:
    """Avoid a duplicate job if a running server accepted a request but the reply was lost."""
    if job in ("refresh", "prep") and _sweep_busy():
        return False
    try:
        desk_request(job, {}, timeout=4)
    except (FileNotFoundError, ConnectionRefusedError):
        pass  # No server. The CLI can start it.
    except (OSError, ValueError):
        return False
    else:
        send_notification(f"{settings.desk_name()}: Auto-{job.title()}", reason)
        return True
    if job in ("refresh", "prep"):
        logs = settings.LOGS_DIR
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / f"auto-{job}.log").open("a", encoding="utf-8") as log_fh:
            subprocess.Popen(
                [str(settings.REPO / "bin" / "DANDORI"), job],
                stdout=log_fh,
                stderr=log_fh,
                cwd=settings.REPO,
            )
        send_notification(f"{settings.desk_name()}: Auto-{job.title()}", reason)
        return True
    return False


def _hhmm_to_minutes(hhmm: str) -> int | None:
    try:
        h, m = (int(x) for x in str(hhmm).strip().split(":")[:2])
        return h * 60 + m
    except ValueError:
        return None


def auto_prep_for_rooms(b: dict, now: datetime) -> list[str]:
    """Automatically run `prep` 35-75 minutes before any speaking room today."""
    acted: list[str] = []
    if now.weekday() >= 5 or _sweep_busy():
        return acted

    today = now.date().isoformat()
    dow = settings.DAYS[now.weekday()]
    now_mins = now.hour * 60 + now.minute

    # Collect today's rooms from both `sessions` on the board and `config.json` `meeting`.
    rooms: list[tuple[str, str]] = []
    for s in b.get("sessions") or []:
        if not s.get("skipped") and s.get("date") == today and s.get("at"):
            rooms.append((str(s["at"]), str(s.get("title") or s.get("label") or s.get("kind") or "session")))

    m = settings.meeting()
    if dow in (m.get("days") or []) and m.get("time_local"):
        rooms.append((str(m["time_local"]), str(m.get("name") or "Standup")))
    for a in m.get("also") or []:
        if isinstance(a, dict) and dow in (a.get("days") or []) and a.get("time_local"):
            rooms.append((str(a["time_local"]), str(a.get("name") or a.get("kind") or "Meeting")))

    script = b.get("script") or {}
    for_date = str(script.get("for_date") or "")
    script_at = str(script.get("at") or "")

    for at_str, title in rooms:
        r_mins = _hhmm_to_minutes(at_str)
        if r_mins is None:
            continue
        mins_until = r_mins - now_mins
        # Trigger between 25 and 90 minutes before the room starts so today's
        # script is ready for the 90-minute pre-room delta script sync window.
        if not (25 <= mins_until <= 90):
            continue
        needs_prep = for_date != today or (at_str >= "12:30" and script_at != at_str)
        if not needs_prep:
            continue
        key = f"auto-prep:{today}:{at_str}"
        if _mark_done(key):
            if _trigger_desk_job("prep", f"Building speaking script for {title} ({at_str})."):
                acted.append(key)
            break

    return acted


def change_snapshot(b: dict) -> tuple[dict, set]:
    """Only count changes that affect work. No text or source links leave the desk."""
    tickets = {}
    for t in b.get("tickets") or []:
        a = t.get("asana") or {}
        items = {str(i.get("id")): {k: i.get(k) for k in (
            "state", "waits_on", "urgency", "due_by", "draft", "drafts", "steps", "progress_note",
            "chase_on", "title", "done_steps")} for i in t.get("items") or []}
        tickets[t.get("id") or t.get("ref")] = dict(
            ref=t.get("ref"), title=t.get("title_en") or t.get("title_ja"),
            fields={k: a.get(k) for k in ("status", "section", "assignee", "completed", "due_on")},
            summary=t.get("where_it_stands"), waiting=(t.get("internal_ticket") or {}).get("waiting_on"),
            events=t.get("events") or [], items=items)
    notes = [b.get("meeting_note"), b.get("migration_note"), *(b.get("other_notes") or [])]
    return tickets, {(n.get("date"), n.get("url") or n.get("title")) for n in notes
                     if n and n.get("found", True) and (n.get("url") or n.get("title"))}


_activity = io_util.CachedJson(settings.STATE_DIR / "sync-activity.json")


def last_change() -> dict:
    data = _activity.load({})
    return data if isinstance(data, dict) else {}


def activity_summary(day=""):
    """Return a small banner, plus today's ticket labels only for the local workspace."""
    data = _activity.load({}, copy_value=False)
    if not isinstance(data, dict) or not data:
        return {}
    summary = {key: data.get(key) for key in ("at", "text")}
    if day:
        summary["labels"] = {r["ref"]: r["lines"][0] for r in data.get("recent", [])
                             if r["ref"] and not r["removed"] and r["at"][:10] == day}
    return summary


def _describe(old, new):
    def short(value, size=72):
        if isinstance(value, dict):
            value = value.get("who") or value.get("name") or ""
        if isinstance(value, bool):
            return "complete" if value else "open"
        v = " ".join(str(value or "none").split())
        return v if len(v) <= size else v[:size-1] + "…"

    if not new:
        return ["Removed from board"]
    if not old:
        return ["Added to board · " + short(new["title"] or new["ref"])]
    lines = []
    def differences(before, after):
        for k, v in after.items():
            if v == before.get(k):
                continue
            if k in ("drafts", "draft", "steps", "done_steps", "progress_note", "title"):
                yield k.replace("_", " ").capitalize() + (" revised" if v else " cleared")
            else:
                label = k.replace("_", " ").capitalize()
                yield f"{label} {short(before.get(k))} → {short(v)}"
    lines.extend(differences(old["fields"], new["fields"]))
    for key in ("summary", "waiting"):
        if new[key] != old[key]:
            lines.append(short(new[key], 240) if new[key] else key.capitalize() + " cleared")
    previous = old["events"]
    events = new["events"]
    # The common case is an append. Avoid searching the entire history for
    # every event on long-lived tickets.
    if events[:len(previous)] == previous:
        fresh = [e for e in events[len(previous):] if isinstance(e, dict)]
    else:
        known = {json.dumps(e, sort_keys=True) for e in previous}
        fresh = [e for e in events if isinstance(e, dict) and json.dumps(e, sort_keys=True) not in known]
    for e in sorted(fresh, key=lambda e: (e.get("on", ""), e.get("at", "")), reverse=True)[:3]:
        lines.append(" · ".join(short(e[k], 170) for k in ("at", "who", "what") if e.get(k)))
    for job in sorted(old["items"].keys() | new["items"].keys()):
        a, b = old["items"].get(job), new["items"].get(job)
        if a != b:
            detail = ", ".join(differences(a, b)) if a and b else ("Added" if b else "Removed")
            lines.append(f"#{job} {detail}")
    if new["title"] != old["title"]:
        lines.append("Renamed to " + short(new["title"]))
    return lines[:8] or ["Timeline corrected"]


def record_changes(before: tuple[dict, set], after: dict) -> None:
    tickets, notes = change_snapshot(after)
    old, known = before
    changed = [k for k in old.keys() | tickets.keys() if old.get(k) != tickets.get(k)]
    count = len(changed)
    added = len(notes - known)
    parts = []
    if added:
        parts.append(f"Notes added from {added} meeting" + ("s" if added != 1 else ""))
    if count:
        parts.append(f"{count} ticket" + ("s" if count != 1 else "") + " updated")
    if not parts:
        return
    change = {"at": settings.now().isoformat(timespec="seconds"), "text": " · ".join(parts)}
    # Private, bounded, one entry per ticket. Never include drafts in a banner.
    recent = []
    for key in sorted(changed, key=str)[:40]:
        first, last = old.get(key), tickets.get(key)
        recent.append(dict(ref=(last or first)["ref"], at=change["at"],
                           lines=_describe(first, last), removed=not last))
    refs = {r["ref"] for r in recent}
    recent.extend(r for r in last_change().get("recent", []) if r["ref"] not in refs)
    change["recent"] = recent[:40]
    io_util.atomic_write_text(_activity.path, json.dumps(change) + "\n", mode=0o600)
    _activity.invalidate()
    if settings.sync_alerts():
        send_notification(settings.desk_name(), change["text"], sound="")


def sync_reminders(quiet: bool = False) -> bool:
    """Push the jobs with a `remind` block to Apple Reminders using `remind.py`.

    Runs with none too, so a reminder whose job closed is cleared."""
    if sys.platform != "darwin" or os.environ.get("DANDORI_NO_REMIND") == "1":
        return False
    if not B.BOARD.exists():
        return False
    try:
        data = B.load(track_base=False)
        items = remind.build(data)
        remind.push(items, remind.default_list(), remind.TAG, remind.OLD_TAGS)
        if not quiet:
            print(f"Synced {len(items)} open item(s) to Apple Reminders ({remind.default_list()!r})")
        return True
    except Exception as exc:
        if not quiet:
            print(f"Could not sync Reminders: {exc}", file=sys.stderr)
        return False


def sync_reminders_bg() -> None:
    """Fire-and-forget Reminders sync so `tick.py` returns immediately."""
    if sys.platform != "darwin" or os.environ.get("DANDORI_NO_REMIND") == "1" or not B.BOARD.exists():
        return
    try:
        subprocess.Popen(
            [sys.executable, str(CORE / "notify.py"), "--sync-reminders", "--quiet"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=settings.REPO,
        )
    except OSError:
        pass


def check_and_notify() -> list[str]:
    """Run all zero-touch automations and notifications."""
    fired: list[str] = []
    now = settings.now()

    if not B.BOARD.exists():
        return fired

    b = B.load(track_base=False)
    today = now.date().isoformat()
    desk = settings.desk_name()

    # 2. Auto-prep before today's rooms.
    fired.extend(auto_prep_for_rooms(b, now))

    # 4. 15-minute meeting bell for any work/client meeting starting soon.
    for ev in calendar_sync.events_on(today):
        if not ev.get("work"):
            continue
        start = io_util.parse_iso(ev.get("start"), default_tz=settings.tz())
        if start is None:
            continue
        mins_until = (start - now).total_seconds() / 60.0
        if 3 <= mins_until <= 20:
            key = f"meeting:{ev.get('id')}:{today}"
            room_tag = "Client in room" if ev.get("client") else "Work meeting"
            msg = f"Starts at {ev.get('at')} ({int(mins_until)} min)."
            if notify_once(key, f"{desk}: {ev.get('title')}", msg, subtitle=room_tag):
                fired.append(key)

    # 5. Prioritization alert (round morning from 08:30, or the day before when ask_days == 1).
    if settings.prioritization() and 8 <= now.hour <= 18:
        ps = prioritize.summary(b)
        nxt = ps.get("next") or {}
        to_raise = ps.get("raise") or []
        to_fix = ps.get("fixes") or []
        ask_days = nxt.get("ask_days", 99) if nxt else 99
        ready_now = (ask_days == 0 and (now.hour, now.minute) >= (8, 30)) or (ask_days == 1 and now.hour >= 11)
        if nxt and ready_now and (to_raise or to_fix):
            key = f"prio-eve:{nxt.get('date')}:{ask_days}"
            kts = ", ".join(str(r.get("kt") or "?") for r in to_raise[:3])
            cutoff = nxt.get("cutoff_at") or nxt.get("at") or ""
            by_str = f"{nxt.get('ask_by')} {cutoff}".strip() if nxt.get("ask_by") == nxt.get("date") else str(nxt.get("ask_by") or "")
            msg = (
                f"{len(to_raise)} build(s) to raise ({kts}) and {len(to_fix)} Asana fix(es) "
                f"due by {by_str} for the {nxt.get('date')} round."
            )
            if notify_once(key, f"{desk}: Prioritization deadline", msg):
                fired.append(key)

    return fired


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="run proactive automations and notifications")
    ap.add_argument("--sync-reminders", action="store_true", help="sync open items to Apple Reminders")
    ap.add_argument("--quiet", action="store_true", help="suppress stdout messages")
    ap.add_argument("--send", nargs=2, metavar=("TITLE", "MESSAGE"), help="send a one-off notification")
    args = ap.parse_args(argv)

    if args.send:
        ok = send_notification(args.send[0], args.send[1])
        return 0 if ok else 1

    if args.sync_reminders:
        ok = sync_reminders(quiet=args.quiet)
        return 0 if ok else 1

    fired = check_and_notify()
    if not args.quiet:
        if fired:
            print("Triggered:", ", ".join(fired))
        else:
            print("Nothing due right now.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
