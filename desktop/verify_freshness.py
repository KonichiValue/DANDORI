"""Deterministic offline recovery and freshness checks for both workspace stores."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from connector_http import ConnectorError
from native_store import NativeStore
from workspace_store import DEFAULTS, Store


def page(*items, cursor="checkpoint"):
    return {"complete": True, "cursor": cursor, "items": list(items)}


def event(i, end, status="confirmed"):
    return {"id": str(i), "revision": "v1", "title": "Calendar item",
            "ends_at": end, "status": status}


class Freshness(unittest.TestCase):
    engine = Store

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dandori-freshness-")
        self.addCleanup(tmp.cleanup)
        self.store = self.engine(Path(tmp.name))
        if isinstance(self.store, NativeStore):
            self.addCleanup(self.store.close)
        self.store.configure(dict(DEFAULTS, interval=30), 0, 0)

    def connect(self, feature, *items):
        self.store.connect({"id": "demo"}, feature, feature, page(*items), None, 0)

    def test_notes_connected_after_calendar(self):
        self.connect("calendar", event(1, "1970-01-01T09:00:00+09:00"))
        self.connect("meetings")
        self.assertEqual(self.store.next_check(), 120)

    def test_large_calendar_finds_upcoming_meeting_by_end_not_import_order(self):
        self.connect("meetings")
        old = [event(i, "1969-01-01T00:00:00Z") for i in range(800)]
        self.connect("calendar", *old, event(900, "1970-01-01T09:00:13+09:00"))
        self.assertEqual(self.store.next_check(), 133)
        self.assertIsNone(self.store.claim(132))
        notes = self.store.claim(133)
        self.assertEqual(notes["feature"], "meetings")
        self.store.finish(notes, 134, page())
        self.assertEqual(self.store.next_check(), 434)

    def test_bad_calendar_values_do_not_delay_other_records(self):
        self.connect("meetings")
        self.connect("calendar", event(1, None), event(2, "1970-01-01T00:00:01"),
                     event(3, "1970-01-01T00:00:02Z", "CANCELLED"),
                     event(4, "1970-01-01T00:00:09.300Z"))
        self.assertEqual(self.store.next_check(), 130)

    def test_stale_response_cannot_erase_data_before_replacement(self):
        self.connect("work", {"id": "item", "revision": "v1", "title": "Existing"})
        job = self.store.claim(10, "demo.work")
        seq = self.store.snapshot()["seq"]
        self.store.finish(job, 190, error=ConnectorError("auth", "Stale response"))
        self.assertTrue(self.store.snapshot(seq).get("same"))
        self.assertEqual(self.store.snapshot()["items"][0]["title"], "Existing")

    def test_abandoned_manual_read_reclaimed_before_normal_deadline(self):
        self.connect("work")
        first = self.store.claim(10, "demo.work")
        self.assertEqual(self.store.schedule(189, 3), ([], 190))
        jobs, _ = self.store.schedule(190, 3)
        self.assertEqual(len(jobs), 1)
        self.assertNotEqual(first["lease"], jobs[0]["lease"])
        self.assertEqual(jobs[0]["cursor"], "checkpoint")

    def test_expired_delta_prompts_one_snapshot_without_repeated_full_reads(self):
        self.connect("work", {"id": "item", "revision": "v1", "title": "Existing"})
        job = self.store.claim(1800)
        expired = ConnectorError("cursor", "Expired")
        self.store.finish(job, 1801, error=expired)
        self.assertEqual(self.store.next_check(), 1801)
        rebuild = self.store.claim(1801)
        self.assertIsNone(rebuild["cursor"])
        self.assertEqual(rebuild["checked"], 0)
        self.store.finish(rebuild, 1802, error=expired)
        deadline = self.store.next_check()
        self.assertGreaterEqual(deadline, 1832)
        self.assertIsNone(self.store.claim(deadline - 1))
        self.assertEqual(self.store.snapshot()["items"][0]["title"], "Existing")
        self.store.finish(self.store.claim(deadline), deadline + 1, page(cursor="new"))
        self.assertEqual(self.store.claim(deadline + 1801)["cursor"], "new")

    def test_calendar_nudge_preserves_provider_cooldown(self):
        self.connect("meetings")
        self.store.finish(self.store.claim(1, "demo.meetings"), 2,
                          error=ConnectorError("rate_limit", "Delayed", 900))
        self.connect("calendar", event(1, "1970-01-01T00:00:00Z"))
        self.assertGreaterEqual(self.store.next_check(), 902)
        self.assertIsNone(self.store.claim(901, "demo.meetings"))


class NativeFreshness(Freshness):
    engine = NativeStore


if __name__ == "__main__":
    binary = Path(sys.argv.pop(1))
    if sys.platform == "win32" and not binary.suffix:
        binary = binary.with_suffix(".exe")
    sys._dandori_store = binary.resolve(strict=True)
    unittest.main()
