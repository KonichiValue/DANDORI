"""Compare the native calendar worker with the source schedule on synthetic data."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo


def verify(home: Path, binary: Path):
    sys._dandori_home = home
    sys._dandori_store = binary
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
    import calendar_sync as cal
    import settings
    import workspace_app

    assert settings.STATE_DIR.is_relative_to(home)
    settings.STATE_DIR.mkdir(parents=True)
    # The scheduler may wake before desktop startup finishes. It must not create
    # a second worker or open a database merely to compute the visible status.
    zone = ZoneInfo("Asia/Tokyo")
    end = datetime(2026, 12, 24, 11, tzinfo=zone)
    with patch.object(settings, "tz", return_value=zone):
        assert cal.check_plan(end)["checked"] is None
        assert workspace_app.current_native_store() is None
    store = workspace_app.store()

    def put(path, value):
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps(value), encoding="utf-8")
        draft.replace(path)

    def event(start, stop, notes=None):
        return dict(date=start.date().isoformat(), start=start.isoformat(), end=stop.isoformat(),
                    title="PRIVATE", work=True, join="https://example.invalid/PRIVATE",
                    notes=[dict(title=notes, url="PRIVATE")] if notes else [])

    def inspect(now, status, automatic):
        return (cal.check_plan(now), cal.check_receipt(now, status, automatic), cal.due(now),
                cal.stale_for_sweep(now), cal.watching_notes(now))

    def compare(now, state="idle", auto=True, retry=0, limited=0):
        status = dict(state=state, retry_after=retry, limited_until=limited, said="PRIVATE")
        with patch.object(settings, "tz", return_value=now.tzinfo):
            with patch.object(sys, "_dandori_store", None):
                reference = inspect(now, status, auto)
            with patch.object(store, "calendar_plan", wraps=store.calendar_plan) as worker:
                actual = inspect(now, status, auto)
                assert worker.call_count == 5
                assert "PRIVATE" not in repr(worker.call_args_list)
            assert actual == reference, (now, actual, reference)
            return actual

    def week():
        import board
        import render_week
        from types import SimpleNamespace
        from unittest import TestCase
        from workspace_store import Conflict

        assert_raises = TestCase().assertRaises
        base = Path(__file__).resolve().parents[1]
        data = json.loads((base / "core/setup/sample-board.json").read_bytes())
        path = settings.STATE_DIR / "board.json"
        day = "2026-12-24"
        documents = ["https://docs.google.com/document/d/" + c * 24 for c in "abcdefgh"]

        def meeting(i, at, until, title, note=None, link=None):
            start = datetime.fromisoformat(f"{day}T{at}").replace(tzinfo=zone)
            stop = datetime.fromisoformat(f"{day}T{until}").replace(tzinfo=zone)
            row = event(start, stop)
            row.update(id=f"room-{i}", title=title, at=at, until=until,
                       join=link, private="PRIVATE-ATTENDEE")
            if note is not None:
                row["notes"] = [dict(title="Gemini によるメモ", url=documents[note]+"?usp=calendar",
                                     excerpt="PRIVATE-TRANSCRIPT")]
            return row

        shared = "https://example.invalid/PRIVATE-JOIN"
        shown = [
            meeting(0,"09:00","09:30","Daily Standup",link=shared),
            meeting(1,"09:30","10:00","Delivery Forum",0,shared),
            meeting(2,"10:15","10:30","Billing standup",1,shared),
            meeting(3,"10:30","10:40","給与システム定例会",2),
            meeting(4,"10:45","11:00","Programme review",3),
            meeting(5,"11:30","11:45","Lunch",4),
            meeting(6,"12:00","12:30","Desk check",5),
            meeting(7,"13:00","13:30","Weekend plan",6),
            meeting(8,"17:30","18:00","Upcoming",7,shared),
            meeting(9,"18:00","18:30","Untracked"),
        ]
        shown[5]["work"] = False
        raw = {"events": shown, "from":"2026-12-21", "to":"2026-12-25",
               "off_days":["2026-12-23","2026-12-27"]}
        put(cal.STORE, raw)
        for t in data["tickets"]:
            t["events"] = []
        marker = {"on":day, "what":"PRIVATE-TIMELINE"}
        first, second, third = data["tickets"][:3]
        first["events"] = [dict(marker, at="09:23", source_url=documents[0]+"/edit"),
                           dict(marker, at="09:42", where="Delivery Forum (Gemini notes)"),
                           dict(marker, at="10:21", source_url=documents[1])]
        second["events"] = [dict(marker, where="The standup"),
                            dict(marker, where="給与システム定例会（議事録）"),
                            dict(marker, where="Desk check、minutes")]
        third["events"] = [dict(what="Private", source_url=documents[0]),
                           dict(marker, at="10:00", source_url=documents[0]),
                           dict(marker, on="2026-12-22", source_url=documents[2])]
        data["other_notes"] = [dict(date=day, title="Weekend Plan 13:00 - Decisions")]
        data["meeting_note"] = dict(found=True, date=day, url="https://notion.invalid/fallback")
        data["migration_note"] = dict(found=True, date=day, url=documents[0]+"/edit")
        data["programme_note"] = dict(found=True, date=day, url=documents[3]+"/edit")
        settings_meeting = dict(name="Daily Standup", also=[
            dict(name="Delivery Forum"), dict(name="Programme review", record="programme_note")])

        def pending():
            import serve_agent
            def count():
                return serve_agent.pending_documents(path, settings.now())
            with patch.object(sys, "_dandori_store", None):
                expected = count()
            assert isinstance(expected,int)
            with (patch.object(board, "load", side_effect=AssertionError("Reopened board for receipt")),
                  patch.object(store, "calendar_minutes", wraps=store.calendar_minutes) as native):
                actual = count()
                assert actual == expected and count() == expected, (actual,expected)
                native.assert_called_once()
                sent = repr(native.call_args)
                assert "PRIVATE-" not in sent and "https://" not in sent and "room-0" not in sent
                return actual

        def compare_week():
            put(path, data)
            store.shadow(path)
            signature = store._board_signature()
            seq = store.snapshot()["seq"]
            reference = store.ticket_view(signature, None, day, "week")
            workspace_app._calendar_week(SimpleNamespace(path=store.path), reference, signature)
            with (patch.object(board, "load", side_effect=AssertionError("Reopened the board")),
                  patch.object(store, "calendar_minutes", wraps=store.calendar_minutes) as native):
                actual = workspace_app._delivery(store, dict(room="week"))
                actual.pop("board")
                actual.pop("revision")
                assert actual == reference, (actual, reference)
                native.assert_called_once()
                sent = repr(native.call_args)
                assert "PRIVATE-" not in sent and "https://" not in sent and "room-0" not in sent
                assert store.snapshot(seq)["same"]
                assert "PRIVATE-TRANSCRIPT" not in repr(actual)
                return actual["days"][3]["events"]

        with (patch.object(settings, "now", return_value=end.replace(hour=16)),
              patch.object(settings, "tz", return_value=zone),
              patch.object(settings, "meeting", return_value=settings_meeting),
              patch.object(settings, "notes_title", return_value="Daily Standup")):
            rows = compare_week()
            assert rows[0]["refs"] == [first["ref"], second["ref"], third["ref"]]
            assert rows[1]["refs"] == [first["ref"], third["ref"]]
            assert rows[0]["read"] == rows[1]["read"] == "unread"
            assert rows[2]["read"] == rows[3]["read"] == rows[4]["read"] == "read"
            assert rows[5]["read"] is None and rows[9]["read"] is None
            assert rows[6]["read"] == "unread" and rows[7]["read"] == "read"
            assert "join" not in rows[0] and rows[8]["join"] == shared
            original_pending = pending()
            stale = store._board_signature()
            data["meeting_note"]["url"] = documents[0]+"/edit"
            rows = compare_week()
            assert rows[0]["read"] == rows[1]["read"] == "read"
            assert pending() == original_pending-1
            with assert_raises(Conflict):
                store.calendar_minutes(stale, calls=[], candidates=[], standup=None)
            with patch.object(cal, "load_raw", side_effect=lambda: dict(raw)), assert_raises(Conflict):
                workspace_app._delivery(store, dict(room="week"))
            # A new attachment changes read state without any board write.
            shown[1]["notes"][0]["url"] = documents[4]
            put(cal.STORE, raw)
            with patch.object(board, "load", side_effect=AssertionError("Reopened board")):
                fresh = workspace_app._delivery(store, dict(room="week"))
            assert fresh["days"][3]["events"][0]["read"] == "unread"
            assert pending() == original_pending
            # Two links identifying the same document count only once, even
            # with different URL suffixes. Short, non-Docs links stay separate.
            shown[6]["notes"].extend([
                dict(title="Gemini",url=documents[4]+"/edit"),
                dict(title="Gemini",url="https://example.invalid/a"),
                dict(title="Gemini",url="https://example.invalid/b")])
            put(cal.STORE,raw)
            assert pending() == original_pending+2

        # A DST change during a shared room must use the workspace zone and
        # actual event offsets, including when the clocks repeat an hour.
        for region, before, boundary, after in (
            ("America/New_York", "2026-03-08T01:40:00-05:00",
             "2026-03-08T03:00:00-04:00", "2026-03-08T03:15:00-04:00"),
            ("America/New_York", "2026-11-01T01:45:00-04:00",
             "2026-11-01T01:00:00-05:00", "2026-11-01T01:15:00-05:00"),
            ("Australia/Lord_Howe", "2026-10-04T01:40:00+10:30",
             "2026-10-04T02:30:00+11:00", "2026-10-04T02:45:00+11:00"),
        ):
            local = ZoneInfo(region)
            shown = []
            for i, (start, stop) in enumerate(((before, boundary), (boundary, after))):
                shown.append(dict(id=f"segment{i}", date=start[:10], start=start, end=stop,
                                  at=start[11:16], until=stop[11:16], join=shared, work=True,
                                  title="Check in" if not i else "Follow up",
                                  notes=[dict(title="Gemini", url=documents[5])]
                                  if i else []))
            put(cal.STORE, {"events": shown})
            moment = datetime.fromisoformat(after).astimezone(local)
            signature = store._board_signature()
            with (patch.object(settings, "now", return_value=moment),
                  patch.object(settings, "tz", return_value=local),
                  patch.object(settings, "meeting", return_value={}),
                  patch.object(settings, "notes_title", return_value="")):
                expected = cal.minutes(data, shown)
                actual = cal.minutes(None, shown,
                                     native=lambda **fields: store.calendar_minutes(signature, **fields))
                assert actual == expected, (region, actual, expected)
                assert set(actual) == {"segment0", "segment1"}
                with patch.object(settings, "notes_title", return_value="Check in"):
                    standup = cal.standup_notes({})
                    assert standup["ready"] and standup["docs"][0]["url"] == documents[5]
                assert render_week.over(shown[0]) and render_week.over(shown[1])
                at_start = datetime.fromisoformat(before).astimezone(local)
                with patch.object(settings, "now", return_value=at_start):
                    assert not render_week.over(shown[0]) and not render_week.over(shown[1])

    try:
        seq = store.snapshot()["seq"]
        minute = timedelta(minutes=1)
        check = end - minute
        put(cal.SEEN, {"at": check.isoformat()})
        assert compare(end)[0]["checked"] is None
        put(cal.STORE, {"events": "corrupt"})
        assert compare(end)[0]["checked"] is None
        # Two adjacent calendar entries on one link are a single call.
        calls = [event(end - 60 * minute, end - 30 * minute),
                 event(end - 30 * minute, end, "Shared agenda")]
        put(cal.STORE, {"events": calls})
        with patch.object(cal, "_calls", wraps=cal._calls) as grouped:
            assert compare(end - minute)[0]["waiting"] == 0
            assert compare(end)[0]["waiting"] == 1
            assert grouped.call_count == 2, "Only group today and yesterday once per snapshot"
        for seconds in (119.999999, 120, 185, 185.000001, 1800, 7200, 7201):
            compare(end + timedelta(seconds=seconds))
        for age in (3, 29, 30, 119, 120, 121):
            now = end + age * minute
            put(cal.SEEN, {"at": (now - minute).isoformat()})
            compare(now)
        now = end + 12 * minute
        put(cal.SEEN, {"at": check.isoformat()})
        assert not compare(now, "running")[1]["behind"]
        assert compare(now, "done")[1]["behind"]
        assert compare(now, "idle", False)[1]["next"] is None
        retry = now.timestamp() + 300.75
        assert compare(now, "failed", True, retry, retry + 1)[1]["next"] == int(retry + 1)
        # A new document invalidates grouping immediately, even with no board edit.
        calls[-1] = event(end - 30 * minute, end, "Gemini によるメモ")
        put(cal.STORE, {"events": calls})
        assert compare(now)[0]["waiting"] == 0
        calls.append(event(end + minute, end + 5 * minute))
        put(cal.STORE, {"events": calls})
        assert compare(now)[0]["waiting"] == 1
        # A different local day must drop yesterday's old call from preflight.
        assert not compare(now + timedelta(days=2))[3]
        put(cal.STORE, {"events": []})
        for region, month, day in (("America/New_York", 3, 6), ("America/New_York", 10, 30),
                                   ("Australia/Lord_Howe", 10, 2), ("Asia/Tokyo", 12, 25)):
            local = ZoneInfo(region)
            fri = datetime(2026, month, day, 19, 50, tzinfo=local)
            put(cal.SEEN, {"at": fri.isoformat()})
            monday = (fri + timedelta(days=3)).replace(hour=7, minute=0)
            assert compare(fri)[0]["next"] == int(monday.timestamp())
            assert compare(fri + timedelta(days=1))[0]["next"] == int(monday.timestamp())
            assert not compare(monday - timedelta(microseconds=1))[0]["due"]
            assert compare(monday)[0]["due"]
        assert store.snapshot()["seq"] == seq
        week()
        print("Calendar passed native/source parity, Week, note grouping, adaptive checks, DST and backoff")
    finally:
        workspace_app.shutdown()


if __name__ == "__main__":
    worker = Path(sys.argv[1])
    if os.name == "nt" and not worker.suffix:
        worker = worker.with_suffix(".exe")
    with tempfile.TemporaryDirectory(prefix="dandori-calendar-") as tmp:
        verify(Path(tmp), worker.resolve(strict=True))
