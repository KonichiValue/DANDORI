"""Run real page moves on a temporary board, without external writes."""

import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

import audit
import board
import calendar_sync
import digest
import scout
import serve
import settings


class PostedSync(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        today = datetime(2026, 1, 5, 10, 30, tzinfo=timezone.utc)
        self.now = today
        stack.enter_context(patch.multiple(settings, STATE_DIR=root, OUTPUT_DIR=root,
                                           now=lambda: today, today=today.date,
                                           auto_sweep_mins=lambda: 15, auto_asana_status=lambda: False))
        stack.enter_context(patch.multiple(board, BOARD=root / "board.json",
                                           LOCKFILE=root / "board.lock", _BASES={}))
        stack.enter_context(patch.multiple(serve, BOARD=board.BOARD, ASKS=root / "asks.json",
                                           _post_undo={}))
        stack.enter_context(patch.object(serve.keep, "keep"))
        stack.enter_context(patch.object(serve.notify, "sync_reminders_bg"))
        stack.enter_context(patch.object(serve, "_queue_rebuild"))
        self.full = stack.enter_context(patch.object(serve, "_rebuild_unlocked"))
        stack.enter_context(patch.object(calendar_sync, "load_raw", return_value={"events": []}))
        self.item = {
            "id": 1, "state": "todo", "title": "Request estimate", "urgency": "today",
            "steps": ["Send draft 1", "Send draft 2"],
            "draft": {"step": 1, "target": "Review team", "reply_from": "Review team",
                      "expects_reply": True, "body_en": "Can you estimate this?"},
            "drafts": [{"step": 2, "target": "Client", "expects_reply": False,
                        "body_en": "I asked for an estimate."}],
        }
        self.ticket = {"id": "1234567890123", "ref": "Example", "title_en": "Example",
                       "items": [self.item], "asana": {"completed": False}}
        self.data = {"tickets": [self.ticket], "checked_at": "2026-01-05T10:00:00+00:00", "next_id": 2}
        board.save(self.data)

    def move(self, verb="posted", **body):
        code, reply = serve.tick_from_page(dict(body, verb=verb, n=1))
        self.assertEqual(code, 200, reply.get("error"))
        self.assertIn("views", reply)
        self.full.assert_not_called()
        return reply

    def test_held_job_cannot_record_a_post(self):
        self.item.update(state="hold", hold={"until": "2026-02-01", "why": "Wait"})
        board.save(self.data)
        before = board.BOARD.read_bytes()
        code, result = serve.tick_from_page(dict(verb="posted", n=1, draft=1, close=True))
        self.assertEqual(code, 409)
        self.assertIn("hold", result["error"])
        self.assertEqual(board.BOARD.read_bytes(), before)

    def test_compact_move_is_guarded_and_skips_legacy_views(self):
        def revision():
            return board.BOARD.read_bytes().hex()
        with patch.object(serve.workspace_app, "delivery_revision", side_effect=revision):
            body = dict(verb="waiting", n=1, who="Jordan", compact=True, deliveryRevision=revision())
            code, result = serve.tick_from_page(body)
            self.assertEqual(code, 200, result.get("error"))
            self.assertNotIn("views", result)
            self.assertEqual(serve.tick_from_page(dict(body, verb="done"))[0], 409)
            code, undone = serve.tick_from_page(dict(verb="undo", n=1, compact=True, before=result["before"]))
            self.assertEqual(code, 200, undone.get("error"))
            self.assertNotIn("views", undone)
            self.assertEqual(board.by_id(board.load(), 1)[1]["state"], "todo")
            self.full.assert_not_called()

    def test_ordinary_move_undo_never_overwrites_a_new_draft(self):
        move = self.move("done")
        self.assertEqual(set(move["before"]), {"move"})
        self.assertNotIn("body_en", str(move["before"]))
        self.assertEqual(serve.undo_tick("1", {"state":"todo","draft":{"body_en":"wrong"}})[0], 409)
        latest = board.load()
        board.by_id(latest, 1)[1]["draft"]["body_en"] = "A newer draft"
        board.save(latest)
        self.assertEqual(serve.undo_tick("1", move["before"])[0], 409)
        self.assertEqual(board.by_id(board.load(), 1)[1]["draft"]["body_en"], "A newer draft")

    def test_reopen_restores_fields_once(self):
        self.item.update(waits_on=None)
        board.save(self.data)
        wait = self.move("waiting", who="Sam")
        self.assertEqual(board.by_id(board.load(),1)[1]["waits_on"]["who"], "Sam")
        self.move("undo", before=wait["before"])
        item = board.by_id(board.load(),1)[1]
        self.assertEqual(item["state"],"todo")
        self.assertIn("waits_on",item)
        self.assertIsNone(item["waits_on"])
        self.assertEqual(serve.undo_tick("1",wait["before"])[0],409)

    def test_invalid_move_numbers_are_rejected_before_loading(self):
        for key, verb in (("n", "done"), ("step", "step"), ("draft", "posted")):
            for bad in ("²", "1" * 5000):
                with self.subTest(key=key, value=bad[:2]), patch.object(board, "load") as load:
                    body = {"n": "1", "verb": verb, key: bad}
                    self.assertEqual(serve.tick_from_page(body)[0], 400)
                    load.assert_not_called()

    def test_old_step_index_cannot_complete_reordered_work(self):
        revision = serve.render.step_revision(self.item["steps"][0])
        self.item["steps"].reverse()
        board.save(self.data)
        body = dict(n=1, verb="step", step=1, stepRevision=revision)
        self.assertEqual(serve.tick_from_page(body)[0], 409)
        self.assertNotIn("steps_done", board.by_id(board.load(),1)[1])
        body.update(step=2)
        self.assertEqual(serve.tick_from_page(body)[0], 200)
        self.assertIn("Send draft 1", board.by_id(board.load(),1)[1]["steps_done"])

    def test_two_posts_wait_for_first_reply_then_undo(self):
        first = self.move(draft=1)
        self.assertEqual(first["status"]["state"], "todo")
        self.assertEqual(first["steps"], [1])
        self.assertIn('data-after="wait"', first["views"]["ticket"])
        self.assertNotRegex(first["views"]["ticket"], r'data-posted="1"\s+data-draft="1"')
        self.assertIn("Reply still due from Review team", first["views"]["ticket"])
        self.assertEqual(serve.tick_from_page(dict(n=1, verb="posted", draft=1))[0], 409)
        last = self.move(draft=2, board=first["board"])
        self.assertEqual(last["steps"], [2])
        self.assertEqual(last["status"]["state"], "waiting")
        item = board.by_id(board.load(), 1)[1]
        self.assertEqual(item["waits_on"]["chase_on"], "2026-01-07")
        for view in ("ticket", "todo"):
            self.assertIn('data-state="waiting"', last["views"][view])
        self.assertEqual(last["views"]["week"].count('data-week-job="1"'), 1)
        self.assertIn("With Review team", last["views"]["week"])
        self.assertEqual(serve.tick_from_page(dict(n=1, verb="undo", before=first["before"]))[0], 409)
        undone = self.move("undo", before=last["before"])
        self.assertIn('data-state="todo"', undone["views"]["ticket"])
        self.assertEqual(undone["views"]["week"], first["views"]["week"])
        self.assertEqual(self.move(draft=2)["status"]["state"], "waiting")

    def test_closed_and_reopened_job_and_flipped_week(self):
        self.item["drafts"] = []
        self.item["draft"]["expects_reply"] = False
        board.save(self.data)
        self.assertEqual(serve.tick_from_page(dict(n=1, verb="posted", draft=1, board="stale"))[0], 409)
        closed = self.move(draft=1)
        self.assertNotIn('data-week-job="1"', closed["views"]["week"])
        self.assertEqual(closed["views"]["mine"], 0)
        self.assertEqual(self.move("mine")["views"]["week"].count('data-week-job="1"'), 1)
        flipped = self.move("waiting", who="Review team", week=1)
        self.assertIn('data-offset="1"', flipped["views"]["week"])
        self.assertNotIn('data-week-job="1"', flipped["views"]["week"])

    def test_handover_uses_current_wait_and_flags_stale_summary(self):
        self.ticket["asana"]["assignee"] = "Unassigned"
        self.ticket["where_it_stands"] = "[2 Jan] Freshness check: chase 2026-01-03"
        self.item.update(state="waiting", waits_on={"who": "Review team", "chase_on": "2026-01-07"})
        board.save(self.data)
        report = audit.Report()
        audit.check_freshness(self.data, report)
        self.assertEqual(len(report.groups["Outdated ticket summaries"]), 2)
        with patch.object(settings, "owner_name", return_value="Owner"):
            card = serve.render_desk.render_ticket(self.ticket, "example")
        self.assertIn("1 waiting · Check Wed 7 Jan", card)
        self.assertIn("<b>Assignee</b>Unassigned", card)
        self.assertNotIn("tk-chip warn", card)
        self.assertNotIn("tk-reassigned", card)

    def test_delayed_status_sync_respects_undo_and_only_updates_this_ticket(self):
        self.ticket["asana"].update(assignee="Owner", status="New", status_should="Prior")
        self.item["draft"]["asana_status"] = "Review"
        opts = {"options": {"Review": {"gid": "55"}, "Prior": {"gid": "56"}}}
        with patch.multiple(settings, auto_asana_status=lambda: True, owner_aliases=lambda: {"owner"},
                            asana_status_field=lambda: opts), \
                patch.object(serve.threading, "Timer") as timer, \
                patch.object(serve.asana_status, "set_status", return_value={}) as update, \
                patch.object(serve, "rebuild"):
            board.save(self.data)
            reply = self.move(draft=1)
            delay, callback = timer.call_args.args
            self.assertGreater(delay, 6)
            self.move("undo", before=reply["before"])
            callback(*timer.call_args.kwargs["args"])
            update.assert_not_called()
            self.move(draft=1)
            callback(*timer.call_args.kwargs["args"])
            update.assert_called_once_with(self.ticket["id"])

    def test_post_wakes_scout_without_remote_modification(self):
        self.move(draft=1)
        data = board.load()
        seen = {"started_at": "2026-01-05T10:29:00+00:00"}
        with patch.object(scout, "load_seen", return_value=seen), \
                patch.object(scout, "daily_full_refresh_due", return_value=False), \
                patch.object(scout, "last_checked_at", return_value=seen["started_at"]):
            self.assertFalse(scout.due(self.now))
            self.assertTrue(scout.due(self.now.replace(minute=31)))
        posted = scout.posted_since_sweep(data)
        self.assertEqual([p["item"] for p in posted], [1])
        digest._lines.clear()
        refs = digest._delta_plan(data, {"changed": True, "posted": posted})
        self.assertIn("Example", refs)
        self.assertIn("1234567890123", "\n".join(digest._lines))
        data["checked_at"] = self.now.replace(minute=31).isoformat()
        self.assertFalse(scout.posted_since_sweep(data))


if __name__ == "__main__":
    unittest.main()
