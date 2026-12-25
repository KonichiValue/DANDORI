"""Native transfer compatibility. Never read an installed profile, key or server.

Run python desktop/verify_transfer.py path/to/dandori-store [--app path/to/DANDORI.app]
The optional Mac test drives the combined app from a private pseudo-terminal.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]


def suite(binary):
    sys.path.insert(0, str(ROOT / "core"))
    sys._dandori_store = binary
    import workspace_transfer as transfer
    import native_store
    spec = importlib.util.spec_from_file_location("transfer_contract", ROOT / "tests/workspace_transfer.py")
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)

    class NativeTransfer(fixtures.Transfer):
        def test_cross_engine_round_trip(self):
            path = self.source / "board.json"
            path.write_bytes((ROOT / "core/setup/sample-board.json").read_bytes())
            self.store.shadow(path)
            desk = next(i for i in self.store.snapshot()["items"] if i["job"]=="1")
            self.store.edit("note", dict(desk, note="引継ぎ"), 8)
            self.store.edit("note", dict(self.store.detail(desk["id"]), note="確認中"), 9)
            self.store.edit("note", dict(self.store.detail(2), note="Private note"), 10)
            self.store.edit("done", self.store.detail(desk["id"]), 11)
            reference = transfer._snapshot(self.source)
            for export_native in (False, True):
                destination = self.target.with_name("to-source" if export_native else "to-native")
                file = self.file.with_name(destination.name+".dandori")
                with patch.object(sys, "_dandori_store", binary if export_native else None):
                    key = transfer.export_file(self.source, file)
                observed = json.loads(Fernet(key).decrypt(file.read_bytes()))
                self.assertEqual(reference, observed)
                with patch.object(sys, "_dandori_store", None if export_native else binary):
                    transfer.restore_file(destination, file, key)
                state = destination / "state"
                restored = fixtures.Store(state)
                self.assertNotEqual(restored.identity, self.store.identity)
                self.assertEqual(json.loads((state/"board.json").read_bytes()), reference["board"])
                self.assertEqual(restored.detail(2)["note"], "Private note")
                self.assertEqual(restored.detail(2)["source"], "local")
                with restored.open() as db:
                    self.assertTrue(restored.mirror_current(db))
                    row = db.execute("SELECT note,previous,done FROM records WHERE src='desk' AND remote='1'").fetchone()
                    self.assertEqual(tuple(row), ("確認中","引継ぎ",1))
                    self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0],0)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")

        def test_no_source_store_access_or_secrets_in_worker_environment(self):
            with patch.object(transfer,"_snapshot",side_effect=AssertionError("Python export")), \
                 patch.object(transfer,"_import",side_effect=AssertionError("Python import")), \
                 patch.dict(os.environ,{"DANDORI_MCP_TEST_TOKEN":"do-not-pass"}), \
                 patch.object(subprocess,"run",wraps=subprocess.run) as run:
                key = transfer.export_file(self.source,self.file)
                transfer.restore_file(self.target,self.file,key)
                for call in run.call_args_list:
                    self.assertNotIn(key,repr(call.args))
                    self.assertNotIn("do-not-pass",repr(call.kwargs.get("env")))
                    self.assertNotIn(key.encode(),call.kwargs["input"])

        def test_board_only_export_never_creates_source_db(self):
            original = self.target / "state"
            original.mkdir(parents=True)
            (original / "board.json").write_bytes((ROOT/"core/setup/sample-board.json").read_bytes())
            (original / "prefs.json").write_text('{"desk-theme":"christmas"}')
            key = transfer.export_file(original,self.file)
            self.assertFalse((original / "workspace.sqlite3").exists())
            payload = json.loads(Fernet(key).decrypt(self.file.read_bytes()))
            self.assertEqual(payload["prefs"]["theme"],"christmas")
            self.assertEqual(payload["records"],[])

        def test_invalid_record_never_publishes_stage(self):
            original = transfer._snapshot(self.source)
            key = Fernet.generate_key()
            f = Fernet(key)
            row = original["records"][0]
            for change in ({"id":True},{"id":2**53},{"stamp":-1},{"done":1},{"title":""},
                           {"note":"x"*20001},{"revision":"x"*64},{"foreign":"sql"}):
                with self.subTest(fields=list(change)):
                    value = dict(original, records=[{**row,**change}])
                    self.file.write_bytes(f.encrypt(json.dumps(value).encode()))
                    with self.assertRaises(ValueError):
                        transfer.restore_file(self.target,self.file,key.decode())
                    self.assertFalse(self.target.exists())
                    self.assertFalse(list(self.target.parent.glob(".transfer-*")))
            self.file.write_bytes(f.encrypt(json.dumps(dict(original,records=[row,row])).encode()))
            with self.assertRaises(ValueError):
                transfer.restore_file(self.target,self.file,key.decode())

        def test_shadow_failure_discards_entire_stage(self):
            key = transfer.export_file(self.source,self.file)
            with patch.object(native_store.NativeStore,"shadow",side_effect=OSError("injected failure")):
                with self.assertRaises(OSError):
                    transfer.restore_file(self.target,self.file,key)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.target.parent.glob(".transfer-*")))

        def test_stale_desk_note_is_not_detached_or_silently_lost(self):
            board = self.source / "board.json"
            board.write_bytes((ROOT / "core/setup/sample-board.json").read_bytes())
            self.store.shadow(board)
            desk = next(i for i in self.store.snapshot()["items"] if i["job"]=="1")
            self.store.edit("note", dict(desk, note="Preserve"), 8)
            board.write_bytes(board.read_bytes()+b" ")
            with self.assertRaises(ValueError):
                transfer.export_file(self.source,self.file)
            self.assertFalse(self.file.exists())

    return unittest.defaultTestLoader.loadTestsFromTestCase(NativeTransfer)


def mac_test(app, root):
    import pty
    import select
    import time
    from workspace_store import Store
    executable = app / "Contents/MacOS/DANDORI"
    assert sys.platform=="darwin" and executable.is_file()

    def terminal(home, action, password=None):
        home.mkdir(exist_ok=True)
        master, slave = pty.openpty()
        text = bytearray()
        try:
            with subprocess.Popen([str(executable),"--transfer",action,str(root/"sample.dandori")],
                                  stdin=slave,stdout=slave,stderr=slave,cwd=home,
                                  start_new_session=True,env={"PATH":"/usr/bin:/bin","HOME":str(home),
                                                               "TMPDIR":str(home)}) as child:
                try:
                    limit = time.monotonic()+25
                    while time.monotonic()<limit:
                        if select.select([master],[],[],0.1)[0]:
                            text.extend(os.read(master,4096))
                            if password and b"Transfer key" in text:
                                os.write(master,password+b"\n")
                                password=None
                        elif child.poll() is not None:
                            break
                finally:
                    if child.poll() is None:
                        child.kill()
                if child.wait(timeout=3)!=0:
                    raise AssertionError(f"Combined app failed isolated {action}")
        finally:
            os.close(master)
            os.close(slave)
        return bytes(text)

    source = root / "from"
    checkout = source / "Projects/DANDORI"
    (checkout / "core").mkdir(parents=True)
    (checkout / "core/serve.py").touch()
    client = checkout / "clients/example"
    store = Store(client / "state")
    (client / "config.json").write_text("{}")
    (client.parent / "active").write_text("example")
    store.edit("add",{"title":"練習"},1)
    agents = source / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.DANDORI.serve.plist").write_bytes(plistlib.dumps({
        "ProgramArguments":[sys.executable,str(checkout/"core/serve.py"),"--port","49168"],
        "WorkingDirectory":str(checkout),"Label":"com.DANDORI.serve"}))
    output = terminal(source,"export")
    match = re.search(rb"(?m)^([A-Za-z0-9_-]{43}=)\r?$",output)
    if not match:
        raise AssertionError("Transfer missing interactive key")
    to = root/"to"
    reply = terminal(to,"restore",match[1])
    assert match[1] not in reply
    store = Store(to/"Library/Application Support/DANDORI/clients/default/state",readonly=True)
    assert store.detail(1)["title"]=="練習"
    print("Combined app passed managed export and fresh-device restore in disposable Mac homes.")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worker",type=Path)
    parser.add_argument("--app",type=Path)
    args=parser.parse_args()
    if os.name=="nt" and not args.worker.suffix:
        args.worker=args.worker.with_suffix(".exe")
    with tempfile.TemporaryDirectory(prefix="dandori-transfer-tests-") as directory:
        base=Path(directory).resolve()
        sys._dandori_home=base/"fixtures"
        os.environ.pop("DANDORI_CLIENT",None)
        os.environ.update(HOME=str(base),USERPROFILE=str(base))
        if not unittest.TextTestRunner().run(suite(args.worker.resolve(strict=True))).wasSuccessful():
            raise SystemExit(1)
        if args.app:
            mac_test(args.app.resolve(strict=True),base)
