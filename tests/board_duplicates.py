#!/usr/bin/env python3
"""Run with python3 tests/board_duplicates.py. All board writes use temporary files."""

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

import apply
import board as B
import settings


TICKET = {"id": "12345", "ref": "A"}
JOB = {"ticket": "A", "title": "Check", "steps": ["Read the report"], "urgency": "today"}
URL = "https://krakentech.slack.com/archives/C123/p1234567890123456"
ALT = URL.replace("krakentech.", "kraken.enterprise.") + "?thread_ts=123"
EVENT = {"ticket": "A", "on": "2026-01-01", "at": "10:20", "who": "A",
         "what": "Ready", "source_url": URL}


class BoardDuplicates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for override in (
            patch.multiple(B, BOARD=root / "board.json", LOCKFILE=root / "board.lock", _BASES={}),
            patch.multiple(settings, TMP_DIR=root, asana_status_field=lambda: {},
                           now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ):
            override.start()
            self.addCleanup(override.stop)

    def write(self, changes, data=None, stamp="2026-01-01T10:00:00+00:00"):
        data = B.load() if data is None else data
        with patch.object(B, "now", return_value=stamp):
            apply.apply(data, changes)
            B.save(data)
        self.assertEqual(data, B.load(track_base=False))
        return data

    def test_patch_replay(self):
        changes = {"new_tickets": [dict(TICKET, items=[], events=[], threads=[]), dict(TICKET, id=12345)],
                   "new_items": [JOB, dict(JOB, ticket=12345)],
                   "tickets": {"A": {"terms+": [{"term": "one"}]}},
                   "board": {"other_notes+": [{"url": "note"}]},
                   "events": [EVENT, EVENT]}
        original = copy.deepcopy(changes)
        first = self.write(changes)
        second = self.write(changes, stamp="2026-01-02T10:00:00+00:00")
        self.assertEqual(first, second)
        self.assertEqual(changes, original)
        self.assertEqual(second["next_id"], 2)
        self.assertEqual(len(second["tickets"]), 1)
        self.assertEqual(len(second["tickets"][0]["events"]), 1)

    def test_conflicting_tickets_fail_without_overwriting(self):
        original = self.write({"new_tickets": [TICKET]})
        for other in (dict(TICKET, id=12345, ref="B"), dict(TICKET, id="different"),
                      dict(TICKET, title_en="Conflicting title")):
            with self.assertRaises(apply.PatchError):
                self.write({"new_tickets": [other]})
        for other in (dict(TICKET, id=12345, ref="B"), dict(TICKET, id="different")):
            data = B.load()
            data["tickets"].append(other)
            with self.assertRaisesRegex(ValueError, "used twice"):
                B.save(data)
        self.assertEqual(B.load(), original)

    def test_conflicting_concurrent_refs_leave_first_save_intact(self):
        one, two = B.load(), B.load()
        first = self.write({"new_tickets": [TICKET]}, one)
        with self.assertRaisesRegex(ValueError, "conflicting refs"):
            self.write({"new_tickets": [dict(TICKET, id=12345, ref="B")]}, two)
        self.assertEqual(B.load(), first)

    def test_different_jobs_and_history(self):
        jobs = [JOB, dict(JOB, steps=["Read another report"]), dict(JOB, due_by="2026-01-02"),
                dict(JOB, draft={"body_en": "One"}), dict(JOB, draft={"body_en": "Two"}),
                dict(JOB, state="waiting", waits_on={"who": "B"}), dict(JOB, state="hold"),
                dict(JOB, ticket="B")]
        self.write({"new_tickets": [TICKET, {"id": "b", "ref": "B"}], "new_items": jobs + jobs})
        self.assertEqual(len(B.items(B.load())), len(jobs))
        move = {"items": {"1": {"state": "waiting", "who": "C", "note": "Sent"}}}
        first = self.write(move)
        self.assertEqual(first, self.write(move, stamp="2026-01-02T11:00:00+00:00"))
        self.write({"items": {"1": {"state": "waiting", "who": "D", "note": "Sent"}}})
        close = {"items": {"1": {"state": "done", "note": "Confirmed"}}}
        closed = self.write(close)
        self.assertEqual(closed, self.write(close, stamp="2026-01-03T11:00:00+00:00"))
        final = self.write({"new_items": [JOB]})
        self.assertEqual(len(B.by_id(final, 1)[1]["history"]), 4)
        self.assertEqual(len(B.items(final)), len(jobs) + 1)

    def test_first_writers_share_ticket_but_keep_distinct_jobs(self):
        one, two = B.load(), B.load()
        self.write({"new_tickets": [dict(TICKET, title_en="First")], "new_items": [JOB]}, one)
        data = self.write({"new_tickets": [dict(TICKET, id=12345, where_it_stands="Second")],
                           "new_items": [dict(JOB, steps=["Other"])]}, two)
        ticket, = data["tickets"]
        self.assertEqual((ticket["title_en"], ticket["where_it_stands"]), ("First", "Second"))
        self.assertEqual(B.by_id(data, 1)[1]["steps"], JOB["steps"])
        self.assertEqual(B.by_id(data, 2)[1]["steps"], ["Other"])
        self.assertEqual(data["next_id"], 3)

    def test_overlapping_additions_keep_published_number_and_opening_stamp(self):
        self.write({"new_tickets": [TICKET]})
        first, second, third = B.load(), B.load(), B.load()
        published = self.write({"new_items": [JOB]}, first)
        again = self.write({"new_items": [JOB]}, second, "2026-01-02T11:00:00+00:00")
        self.assertEqual(again, published)
        data = self.write({"new_items": [dict(JOB, steps=["Other"]), JOB, dict(JOB, after=2)],
                           "board": {"milestones": [{"id": "m", "name": "Test", "items": [2]}]}}, third,
                          "2026-01-03T11:00:00+00:00")
        self.assertEqual(len(B.items(data)), 3)
        self.assertEqual(B.by_id(data, 1)[1], B.by_id(published, 1)[1])
        self.assertEqual(B.by_id(data, 3)[1]["after"], 1)
        self.assertEqual(data["milestones"][0]["items"], [1])
        self.assertEqual({i["steps"][0] for _, i in B.items(data)}, {"Other", "Read the report"})

    def test_moved_item_keeps_number_and_concurrent_history(self):
        self.write({"new_tickets": [TICKET, {"id": "b", "ref": "B"}],
                    "new_items": [JOB, dict(JOB, ticket="B")]})
        one, two = B.load(), B.load()
        self.write({"items": {"1": {"ticket": "B"}}}, one)
        data = self.write({"items": {"1": {"state": "waiting", "who": "C"}}}, two)
        self.assertEqual(len(B.items(data)), 2)
        ticket, moved = B.by_id(data, 1)
        self.assertEqual(ticket["ref"], "B")
        self.assertEqual([e["state"] for e in moved["history"]], ["todo", "waiting"])

    def test_overlapping_sources_and_different_facts(self):
        self.write({"new_tickets": [TICKET], "threads": [{"ticket": "A", "url": "old"}]})
        one, two = B.load(), B.load()
        general = dict(EVENT, source_url="https://example.org/meeting")
        self.write({"events": [EVENT, general],
                    "threads": [{"ticket": "A", "url": URL, "label": "L"},
                                {"ticket": "A", "url": "old", "label": "Prior"},
                                {"ticket": "A", "url": "other"}]}, one)
        data = self.write({"events": [dict(EVENT, source_url=ALT, what="Ready for review"),
                                      general, dict(general, what="Another fact"), dict(EVENT, at="10:21")],
                           "threads": [{"ticket": "A", "url": ALT, "gist": "New"},
                                       {"ticket": "A", "url": "old", "gist": "Also new"}]}, two)
        ticket, = data["tickets"]
        self.assertCountEqual([e["what"] for e in ticket["events"]],
                              ["Ready for review", "Ready", "Another fact", "Ready"])
        threads = ticket["threads"]
        self.assertEqual(len(threads), 3)
        self.assertIn(("L", "New"), [(r.get("label"), r.get("gist")) for r in threads])
        self.assertIn(("Prior", "Also new"), [(r.get("label"), r.get("gist")) for r in threads])

    def test_message_aliases_and_separate_tabs(self):
        self.assertEqual(B.source_url(ALT), B.source_url("C123/p1234567890123456"))
        comment = "https://app.asana.com/1/111/task/222/comment/333"
        self.assertEqual(B.source_url(comment), B.source_url(comment.replace("/task/", "/project/444/task/")))
        self.assertNotEqual(B.source_url(comment), B.source_url(comment.replace("333", "555")))
        doc = "https://docs.google.com/document/d/example/edit?"
        self.assertEqual(B.source_url(doc + "tab=t.a"), B.source_url(doc + "usp=sharing&tab=t.a"))
        self.assertNotEqual(B.source_url(doc + "tab=t.a"), B.source_url(doc + "tab=t.b"))

    def test_repeat_message_requires_full_speaker_and_single_message(self):
        comment = dict(EVENT, who="Alex One", source_url="https://example.org/comment/111")
        more = dict(comment, what="Ready for review", source_url=comment["source_url"] + "?view=1")
        other = dict(comment, who="Alex Two")
        changes = {"new_tickets": [TICKET], "events": [comment, more, other],
                   "threads": [{"ticket": "A", "url": URL}, {"ticket": "A", "url": ALT}]}
        data = self.write(changes)
        self.assertEqual(data, self.write(changes))
        self.assertEqual(len(data["tickets"][0]["threads"]), 1)
        self.assertEqual([e["what"] for e in data["tickets"][0]["events"]], ["Ready for review", "Ready"])

    def test_direct_additions_leave_legacy_rows_and_numbered_items_intact(self):
        # Simulate an old file that predates write protection.
        ticket = dict(TICKET, items=[{"id": n, "title": "Existing"} for n in (1, 2)],
                      events=[{"what": "Old"}] * 2, threads=[{"url": URL, "label": "A"}] * 2)
        B.BOARD.write_text(json.dumps({"tickets": [ticket], "next_id": 3}), encoding="utf-8")
        data = B.load()
        current = data["tickets"][0]
        current["events"].extend([{"what": "Old"}, {"what": "New"}, {"what": "New"}])
        current["threads"].append({"url": ALT, "gist": "Updated"})
        B.save(data)
        self.assertEqual(current["events"], ticket["events"] + [{"what": "New"}])
        self.assertEqual(len(current["threads"]), 2)
        self.assertEqual(current["threads"][0]["gist"], "Updated")
        current["items"].append({"id": B.next_id(data), "title": "Existing"})
        with self.assertRaisesRegex(ValueError, "repeats active item"):
            B.save(data)
        self.assertEqual(B.load()["tickets"][0]["items"], ticket["items"])


if __name__ == "__main__":
    unittest.main()
