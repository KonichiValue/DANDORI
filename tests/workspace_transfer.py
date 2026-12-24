"""Round-trip only generated workspace fixtures. No credential store or network calls."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
import workspace_transfer as transfer
from workspace_store import DEFAULTS, Store

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None


@unittest.skipIf(Fernet is None, "Transfer requires the optional desktop cryptography package")
class Transfer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source = root / "source" / "state"
        self.target = root / "target"
        self.file = root / "desk.transfer"
        self.store = Store(self.source)
        self.store.configure(dict(DEFAULTS, role="ce", name="Test", ai="codex", alerts=True, share=True), 0, 1)
        self.store.edit("add", {"title": "Check the fix 修正"}, 2)
        task = self.store.detail(1)
        self.store.edit("note", dict(task, note="My note"), 3)
        self.store.edit("done", self.store.detail(1), 4)
        self.store.connect({"id": "team", "endpoint": "https://example.invalid"},
                           "chat", "chat", {"complete": True,
                           "items": [{"id": "from-provider", "title": "remote-only", "revision": "1"}],
                           "cursor": "private-cursor"}, None, 5)
        (self.source.parent / "plugin.py").write_text("raise Exception('never run')")
        (self.source.parent / "config.json").write_text('{"api_key":"excluded"}')
        (self.source / "board.json").write_text(
            json.dumps({"version": 1, "checked_at": "", "next_id": 88, "tickets": []}))

    def test_transfer_resolves_original_theme_without_exporting_other_settings(self):
        self.store.configure(dict(DEFAULTS,theme="desk"),1,6)
        (self.source/"prefs.json").write_text(json.dumps({"desk-theme":"sakura","other":"private-fold"}))
        key = transfer.export_file(self.source, self.file)
        self.assertNotIn(b"private-fold",Fernet(key).decrypt(self.file.read_bytes()))
        transfer.restore_file(self.target, self.file, key)
        self.assertEqual(Store(self.target/"state").snapshot()["prefs"]["theme"],"sakura")

    def test_restore_fresh_only(self):
        key = transfer.export_file(self.source, self.file)
        token = self.file.read_bytes()
        self.assertNotIn(b"My note", token)
        raw = Fernet(key).decrypt(token)
        for marker in (b"excluded", b"example.invalid", b"never run", b"private-cursor", b"remote-only"):
            self.assertNotIn(marker, raw)
        transfer.restore_file(self.target, self.file, key)
        target = Store(self.target / "state")
        snapshot = target.snapshot()
        self.assertEqual(snapshot["prefs"]["role"], "ce")
        self.assertEqual(snapshot["prefs"]["interval"], 0)
        self.assertEqual(snapshot["prefs"]["ai"], "off")
        self.assertFalse(snapshot["prefs"]["share"])
        self.assertEqual(snapshot["sources"], [])
        self.assertEqual(target.detail(1)["note"], "My note")
        self.assertTrue(snapshot["items"][0]["done"])
        self.assertEqual(json.loads((self.target / "state" / "board.json").read_bytes())["next_id"], 88)
        self.assertFalse((self.target / "config.json").exists())
        self.assertFalse((self.target / "plugin.py").exists())
        with self.assertRaises(FileExistsError):
            transfer.restore_file(self.target, self.file, key)
        with self.assertRaises(FileExistsError):
            transfer.export_file(self.source, self.file)
        self.assertEqual(self.file.read_bytes(), token)

    def test_delivery_edits_follow_the_job_across_devices(self):
        path = self.source / "board.json"
        path.write_bytes((ROOT / "core/setup/sample-board.json").read_bytes())
        self.store.shadow(path)
        item = next(r for r in self.store.snapshot()["items"] if r["job"] == "1")
        self.store.edit("note", dict(item, note="確認中"), 10)
        self.store.edit("done", self.store.detail(item["id"]), 11)
        key = transfer.export_file(self.source, self.file)
        transfer.restore_file(self.target, self.file, key)
        restored = Store(self.target / "state")
        match = [r for r in restored.snapshot()["items"] if r["job"] == "1"]
        self.assertEqual(len(match), 1)
        self.assertTrue(match[0]["done"])
        self.assertFalse(match[0]["stale"])
        self.assertEqual(restored.detail(match[0]["id"])["note"], "確認中")
        self.assertNotEqual(restored.identity, self.store.identity)
        raw = json.loads(Fernet(key).decrypt(self.file.read_bytes()))
        next(r for r in raw["records"] if r["job"])["revision"] = "0"*64
        self.file.write_bytes(Fernet(key).encrypt(json.dumps(raw).encode()))
        other = self.target.with_name("other")
        with self.assertRaises(ValueError):
            transfer.restore_file(other, self.file, key)
        self.assertFalse(other.exists())

    def test_previous_transfer(self):
        key = transfer.export_file(self.source, self.file)
        raw = json.loads(Fernet(key).decrypt(self.file.read_bytes()))
        raw["format"] = "dandori-transfer-1"
        for record in raw["records"]:
            del record["job"], record["revision"]
        self.file.write_bytes(Fernet(key).encrypt(json.dumps(raw).encode()))
        transfer.restore_file(self.target, self.file, key)
        self.assertEqual(Store(self.target / "state").detail(1)["note"], "My note")

    def test_preserve_notes_without_reconnecting(self):
        self.store.edit("note", dict(self.store.detail(2), note="Keep this thought"), 6)
        src = self.store.snapshot()["sources"][0]
        self.store.remove(src["id"], src["generation"], 7)
        key = transfer.export_file(self.source, self.file)
        transfer.restore_file(self.target, self.file, key)
        target = Store(self.target / "state")
        self.assertEqual(target.detail(2)["note"], "Keep this thought")
        self.assertEqual(target.detail(2)["source"], "local")
        self.assertTrue(target.detail(2)["stale"])
        self.assertNotIn("remote-only", str(target.detail(2)))

    def test_preserve_notes_after_provider_deletes_record(self):
        self.store.edit("note", dict(self.store.detail(2), note="Still mine"), 6)
        job = self.store.claim(8, "team.chat")
        self.store.finish(job, 9, {"complete": True, "items": [{"id": "from-provider", "deleted": True}]})
        key = transfer.export_file(self.source, self.file)
        transfer.restore_file(self.target, self.file, key)
        restored = Store(self.target / "state").detail(2)
        self.assertEqual(restored["source"], "local")
        self.assertEqual(restored["note"], "Still mine")
        self.assertNotIn("remote-only", str(restored))

    def test_corruption_and_foreign_configuration(self):
        key = transfer.export_file(self.source, self.file)
        with self.assertRaises(ValueError):
            transfer.restore_file(self.target, self.file, Fernet.generate_key().decode())
        self.assertFalse(self.target.exists())
        raw = json.loads(Fernet(key).decrypt(self.file.read_bytes()))
        raw["command"] = "unexpected setting"
        self.file.write_bytes(Fernet(key).encrypt(json.dumps(raw).encode()))
        with self.assertRaises(ValueError):
            transfer.restore_file(self.target, self.file, key)
        self.assertFalse(self.target.exists())
        self.file.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            transfer.restore_file(self.target, self.file, key)
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
