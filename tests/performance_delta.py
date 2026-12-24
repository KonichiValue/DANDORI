"""Incremental rendering parity and reproducible local timing.

Run python3 tests/performance_delta.py --benchmark for 30 one-title edits.
This uses a temporary synthetic workspace. No live connections or user data.
"""
from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import board
import calendar_sync
import io_util
import render
import render_desk
import render_standup
import scout
import serve
import settings


def example(size):
    tickets = []
    for n in range(1, size + 1):
        ticket = {
            "ref": f"R{n}", "title_en": f"Test task {n}", "title_ja": "ラベル",
            "asana": {"status": "In progress"},
            "events": [{"who": "Jamie Jones", "on": "2026-01-01", "what": "Update"}
                       for _ in range(20)],
            "items": [{"id": n*10+i, "state": "done" if i else "todo",
                       "title": "Summarize 変更",
                       "draft": {"body_en": "Hello. Could you verify the change? "*9,
                                 "target": "Jamie", "reply_from": "Jamie Jones",
                                 "expects_reply": True}} for i in range(4)],
        }
        if n < 17:
            ticket["prep"] = {"script": [{"lines": [{"ja_ruby": "変更", "en": "Change"}
                                                    for _ in range(12)]}]}
        tickets.append(ticket)
    return {"checked_at": "2026-12-21T14:20:00+09:00", "tickets": tickets, "glossary": {"変更": "change"}}


class LiveUpdates(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(settings, CONFIG=root / "config.json", STATE_DIR=root,
                                           OUTPUT_DIR=root / "output", CLIENT_DIR=root))
        stack.enter_context(patch.multiple(calendar_sync, STORE=root / "calendar.json",
                                           SEEN=root / "calendar-seen.json"))
        stack.enter_context(patch.multiple(scout, SEEN=root / "scout-seen.json", DELTA=root / "delta.json"))
        stack.enter_context(patch.object(render, "PREFS", root / "prefs.json"))
        stack.enter_context(patch.multiple(serve, BOARD=root / "board.json", ASKS=root / "asks.json",
                                           _html_cache={"key": None}, _md_rendered_sig=None))
        self.data = example(40 if BENCHMARK else 5)
        self.save()
        self.page = serve.rebuild_response()[0]
        self.parts = serve.board_changes({})["parts"]

    def save(self):
        io_util.atomic_write_text(serve.BOARD, json.dumps(self.data, ensure_ascii=False), mode=0o600)

    def delta(self):
        return serve.board_changes({key: part[0] for key, part in self.parts.items()})

    def test_delivery_observer_handles_rename_replay_and_shutdown(self):
        import threading
        from desk_watch import DeskWatch
        calls = []
        ready = threading.Event()
        def wake(*, board_changed):
            calls.append(board_changed)
            ready.set()
        with DeskWatch(settings.STATE_DIR, wake) as observer:
            self.assertEqual(observer.wait(False, 0)[0], 400)
            self.assertFalse(observer.wait(0, 0)[1]["changed"])
            self.data["tickets"][0]["title_en"] = "New request"
            self.save()
            self.assertTrue(ready.wait(3))
            self.assertEqual(calls, [True])
            for _ in range(2):
                self.assertTrue(observer.wait(0, 0)[1]["changed"])
            self.assertTrue(self.delta()["parts"])
            ready.clear()
            previous = observer.generation
            io_util.atomic_write_text(calendar_sync.SEEN, "{}")
            self.assertTrue(ready.wait(3))
            self.assertEqual(calls, [True, False])
            self.assertTrue(observer.wait(previous, 0)[1]["changed"])
            self.assertFalse(observer.wait(observer.generation, 0)[1]["changed"])
        self.assertFalse(observer.thread.is_alive())

    def test_fallback_skips_unrelated_writes(self):
        from desk_watch import DeskWatch
        from unittest.mock import Mock
        callback = Mock()
        with patch.object(DeskWatch, "_native", side_effect=OSError):
            with DeskWatch(settings.STATE_DIR, callback) as observer:
                io_util.atomic_write_text(settings.STATE_DIR / "extra.json", "{}")
                self.assertFalse(observer.wait(0, .05)[1]["changed"])
                io_util.atomic_write_text(serve.ASKS, "{}")
                self.assertTrue(observer.wait(0, 3)[1]["changed"])
                callback.assert_not_called()

    def test_mixed_engine_versions_keep_last_loaded_renderers(self):
        with patch.object(serve,"_renderer_sig", (("old",0,0),)), \
             patch.object(serve,"_ENGINE_AT_BOOT", (("different",None),)), \
             patch.object(serve.importlib,"reload", side_effect=AssertionError("mixed engine")):
            self.assertEqual(serve._reload_renderers_if_changed(), (("old",0,0),))

    def test_title_change_reuses_unrelated_cards_and_skips_exports(self):
        self.data["tickets"][0]["title_en"] = "Revised title"
        self.save()
        with patch.object(render_desk, "render_ticket", wraps=render_desk.render_ticket) as work, \
                patch.object(render_standup, "render_ticket", wraps=render_standup.render_ticket) as speech, \
                patch.object(render_desk, "shell", side_effect=AssertionError("full page")), \
                patch.object(io_util, "atomic_write_text", side_effect=AssertionError("disk export")), \
                patch.object(serve.gzip, "compress", side_effect=AssertionError("gzip full page")):
            update = self.delta()
            self.assertEqual(work.call_count, 1)
            self.assertEqual(speech.call_count, 1)
            self.assertEqual(len([k for k in update["parts"] if k.startswith("speaking-s-")]), 1)
            self.assertNotIn("week", update["parts"])
            self.assertEqual(self.delta(), update)  # A dropped response replays exactly.
        self.assertIn("Revised title", serve.rebuild())
        self.assertIn("Revised title", (settings.OUTPUT_DIR / "desk.md").read_text())

    def test_replayed_edits_match_uncached_render(self):
        a, b, c = self.data["tickets"][:3]
        edits = [
            lambda: b["items"][0].update(after=10),
            lambda: c["items"][0].update(after=20),
            lambda: a["items"][0].update(title="Step A"),
            lambda: a["items"][0].update(state="done"),
            lambda: b["prep"]["script"][0]["lines"][0].update(en="New script"),
            lambda: c["events"].append({"who": "Jules Evans", "what": "Update", "on": "2026-01-06"}),
            lambda: self.data["glossary"].update({"変更": "revision"}),
            lambda: self.data["tickets"].remove(b),
            lambda: self.data.update(tickets=[]),
        ]
        fixed = datetime(2026, 1, 6, 10, 0, tzinfo=timezone.utc)
        with patch.multiple(settings, now=lambda: fixed, today=fixed.date):
            for edit in edits:
                edit()
                self.save()
                update = self.delta()
                self.parts.update(update["parts"])
                self.parts = {name: self.parts[name] for name in update["order"]}
                fresh = {}
                render_desk.render(render.apply_glossary(board.load(serve.BOARD, track_base=False)), live=fresh)
                self.assertEqual(list(self.parts), list(fresh["parts"]))
                for name, part in fresh["parts"].items():
                    self.assertEqual(self.parts[name][0], part[0], name)

    def test_missed_change_and_context_invalidation(self):
        self.data["tickets"][0]["title_en"] = "First"
        self.save()
        with patch.object(render, "stamps", return_value=("changed", "changed")):
            self.assertEqual(self.delta(), {"retry": True})
        settings.CONFIG.write_text('{"client":{"short":"Example"}}')
        with patch.object(render_desk, "render_ticket", wraps=render_desk.render_ticket) as work:
            self.delta()
            self.assertEqual(work.call_count, len(self.data["tickets"]))

    def test_glossed_steps_keep_their_original_identity(self):
        import render_path
        item = {"id":1, "steps":["Review 変更", "Send update"],
                "steps_done":{"Review 変更":"2026-01-05"}}
        render.apply_glossary({"tickets":[{"items":[item]}], "glossary":{"変更":"change"}})
        self.assertEqual(board.open_steps(item), ["Send update"])
        html = render_path.steps_list(item)
        self.assertIn("Review 変更 (change)", html)
        self.assertIn('data-step-revision="'+render.step_revision("Review 変更")+'"', html)
        self.assertIn("1 of 2 done", render_path.steps_count(item))

    def test_render_settings_do_not_hide_later_edits(self):
        settings.CONFIG.write_text('{"client":{"short":"One"}}')
        with settings.render_session():
            self.assertEqual(settings.client_short(),"One")
            io_util.atomic_write_text(settings.CONFIG, '{"client":{"short":"Two"}}')
            self.assertEqual(settings.client_short(),"One")
        self.assertEqual(settings.client_short(),"Two")

    def test_translation_reuse_tracks_earlier_mentions(self):
        prior = render.CardCache()
        def gloss(first, cache):
            item = {"title_en":first, "issue":"Check 変更"}
            render.apply_glossary({"tickets":[item], "glossary":{"変更":"change"}}, cache=cache)
            return item["issue"]
        self.assertEqual(gloss("Review 変更",prior), "Check 変更")
        self.assertEqual(gloss("New title",render.CardCache(prior)), "Check 変更 (change)")

    def test_pending_receipt_reconciles_independent_calendar_and_board_updates(self):
        import serve_agent
        import os
        current = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        calendar_sync.STORE.write_text('{"events":[]}')
        sample = {"title":"Gemini Notes", "url":"https://docs.google.com/document/d/test-doc-id/edit"}
        def count():
            return serve_agent.pending_documents(serve.BOARD, current)
        with patch.object(calendar_sync, "unread_notes", return_value=[{"notes":[sample]}]) as unread, \
                patch.object(calendar_sync, "standup_notes", return_value={"ready":True, "docs":[sample]}):
            self.assertEqual(count(), 1)
            self.assertEqual(count(), 1)
            self.assertEqual(unread.call_count, 1)
            info = calendar_sync.STORE.stat()
            io_util.atomic_write_text(calendar_sync.STORE, '{"events":[]}')
            os.utime(calendar_sync.STORE, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(count(), 1)
            self.assertEqual(unread.call_count, 2)
            self.save()
            unread.return_value = []
            with patch.object(calendar_sync, "standup_notes", return_value=None):
                self.assertEqual(count(), 0)
                self.assertEqual(unread.call_count, 3)

    def test_scout_receipt_only_keeps_live_snapshot(self):
        scout.SEEN.write_text('{"checked_at":"2026-12-21T14:25:00+09:00"}')
        with patch.object(render_desk, "render", side_effect=AssertionError("unnecessary redraw")):
            self.assertEqual(self.delta()["parts"], {})

    def timing(self):
        durations = []
        for i in range(30):
            self.data["tickets"][0]["title_en"] = f"New title {i}"
            self.save()
            start = time.perf_counter()
            update = self.delta()
            durations.append((time.perf_counter() - start)*1000)
            self.parts.update(update["parts"])
        print(f"30 title edits, {len(self.page)} bytes initially, "
              f"median {statistics.median(durations):.2f} ms, p95 {sorted(durations)[28]:.2f} ms")


BENCHMARK = __name__ == "__main__" and "--benchmark" in sys.argv
if __name__ == "__main__":
    if BENCHMARK:
        unittest.TextTestRunner().run(LiveUpdates("timing"))
    else:
        unittest.main()
