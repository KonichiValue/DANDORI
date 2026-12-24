"""Offline migration, crash recovery and repeatable storage benchmarks.

Pass the locally compiled dandori-store executable. Isolated synthetic profiles
exercise both implementations of the same workspace contract.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "tests")]
import workspace_app
from workspace_store import DEFAULTS, Store, Conflict, SCHEMA
from native_store import NativeStore


class Parity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dandori-contract-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = Store(self.root)
        self.old.configure(dict(DEFAULTS, theme="sakura"), 0, 1)
        self.old.edit("add", {"title": "Before the rewrite"}, 2)
        self.old.edit("note", dict(self.old.detail(1), note="非公開"), 3)
        self.new = NativeStore(self.root)
        self.addCleanup(self.new.close)

    def test_migrate_and_return_to_previous_engine(self):
        schema = (ROOT/"desktop/engine/src/schema.sql").read_text()
        self.assertEqual(SCHEMA.strip(),schema.strip())
        self.assertEqual(self.new.identity,self.old.identity)
        self.assertEqual(self.old.snapshot(),self.new.snapshot())
        self.new.edit("add",{"title":"From Rust 進捗"},4)
        self.new.configure(dict(DEFAULTS,theme="yoru"),1,5)
        self.assertEqual(self.new.snapshot(),self.old.snapshot())
        self.assertEqual(self.new.detail(2),self.old.detail(2))
        self.new.close()
        reopened = Store(self.root)
        self.assertEqual(reopened.detail(1)["note"],"非公開")
        self.assertEqual(reopened.detail(2)["title"],"From Rust 進捗")
        self.assertEqual(reopened.current_preferences()[1]["theme"],"yoru")

    def test_today_one_trip_per_delta_detail_edit_and_profile(self):
        from unittest.mock import patch
        path = self.root / "board.json"
        path.write_bytes((ROOT/"core/setup/sample-board.json").read_bytes())
        self.new.shadow(path)
        with patch.object(workspace_app, "store", return_value=self.new), \
             patch.object(workspace_app, "legacy", return_value=False), \
             patch.object(self.new, "_request", wraps=self.new._request) as called:
            def once(action, **fields):
                called.reset_mock()
                result = workspace_app.command(dict(fields,action=action), desktop=True)
                self.assertEqual([c.args[0] for c in called.call_args_list],["today"])
                return result
            # Untrusted extra fields cannot choose SQL operations or supply host metadata.
            first = once("state", op="remove", today="old", legacy=True,
                         desktop=False, expected_board=None, limit=1)
            self.assertEqual(first["deliveryRevision"],workspace_app.delivery_revision())
            self.assertFalse(first["legacy"])
            self.assertTrue(first["desktop"])
            self.assertGreater(len(first["items"]),1)
            self.assertNotIn("非公開",str(first))
            self.assertFalse(self.new.wait_after(first["seq"],timeout=.01))
            self.assertTrue(once("state",after=first["seq"])["same"])
            item = once("detail", id=1)
            self.assertEqual(item["note"],"非公開")
            once("note",id=1,edit=item["edit"],revision=item["revision"],note="Revised")
            self.assertTrue(self.new.wait_after(first["seq"],timeout=.01))
            delta = once("state",after=first["seq"])
            self.assertEqual([row["id"] for row in delta["items"]],[1])
            self.assertNotIn("Revised",str(delta))
            once("prefs",rev=first["rev"],prefs=dict(first["prefs"],ai="chatgpt"))
            self.assertEqual(once("state",after=delta["seq"])["prefs"]["ai"],"chatgpt")
            with self.assertRaises(ValueError):
                once("state", after=True)
            with self.assertRaises(Conflict):
                once("note",id=1,edit=item["edit"],revision=item["revision"],note="Stale")
            self.assertEqual(once("detail",id=1)["note"],"Revised")

    def test_today_approval_yields_only_sanitized_data_and_expires_on_change(self):
        self.new.today(dict(action="prefs",prefs=dict(DEFAULTS, ai="claude-code"),rev=1),9)
        self.new.today(dict(action="add",title="Review https://private.invalid"),10)
        item = self.new.detail(2)
        body = dict(id=2,edit=item["edit"],revision=item["revision"],profile=2,
                    question="Check token=secret-string",approved=True)
        request = self.new.today(dict(action="packet",**body),11)
        result = self.new.today(dict(action="ask",**body),11)
        self.assertEqual(request,result["packet"])
        self.assertNotIn("private.invalid",str(result))
        self.assertNotIn("secret-string",str(result))
        confirm = dict(action="confirm",id=2,stamp=result["stamp"])
        self.new.today(confirm,11)
        self.new.today(dict(action="note",**body,note="Changed"),12)
        with self.assertRaises(Conflict):
            self.new.today(confirm,13)
        with self.assertRaises(Conflict):
            self.new.today(dict(action="ask",**body),13)

    def test_today_reconciles_once_and_detects_file_replacement_before_mutation(self):
        from unittest.mock import patch
        path = self.root / "board.json"
        path.write_bytes((ROOT/"core/setup/sample-board.json").read_bytes())
        body = dict(action="detail",id=1)
        with patch.object(self.new, "shadow", wraps=self.new.shadow) as shadow:
            item = self.new.today(body,1)
            shadow.assert_called_once()
        signature = self.new._board_signature()
        path.write_bytes(path.read_bytes()+b" ")
        edit = dict(action="note",id=1,edit=item["edit"],revision=item["revision"],note="Unsafe")
        with self.assertRaises(Conflict):
            self.new._call("today",body=edit,now=13,expected_board=signature)
        self.assertEqual(self.new.detail(1)["note"],"非公開")
        path.unlink()
        with self.assertRaises(Conflict):
            self.new.today(edit,14)

    def test_consistent_backup_while_wal_is_open(self):
        target = self.root / "snapshot.sqlite3"
        self.new.backup(target)
        original = target.read_bytes()
        self.new.edit("add", {"title": "later"}, 5)
        with self.assertRaises(FileExistsError):
            self.new.backup(target)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".backup-*")), [])
        restore = self.root / "restore"
        restore.mkdir()
        target.rename(restore / "workspace.sqlite3")
        restored = Store(restore)
        self.assertEqual(len(restored.snapshot()["items"]), 1)
        self.assertEqual(restored.detail(1)["note"], "非公開")
        self.assertEqual(restored.identity, self.new.identity)
        self.assertFalse(hasattr(self.new, "open"))

    def test_waiters_observe_commits_and_never_dirty_reads(self):
        seq = self.new.snapshot()["seq"]
        self.assertFalse(self.new.wait_after(seq, timeout=.01))
        with self.assertRaises(Conflict):
            self.new.edit("note", dict(self.old.detail(1), edit=50, note="conflict"), 3)
        self.assertFalse(self.new.wait_after(seq, timeout=.01))
        with ThreadPoolExecutor(max_workers=3) as pool:
            listeners = [pool.submit(self.new.wait_after, seq, 2) for _ in range(3)]
            self.new.edit("add", {"title": "An update"}, 4)
            self.assertTrue(all(f.result() for f in listeners))
        self.assertTrue(self.new.wait_after(seq, timeout=0))
        recent = self.new.snapshot(seq)
        self.assertEqual(len(recent["items"]), 1)
        self.assertFalse(self.new.wait_after(recent["seq"], timeout=.01))
        self.new.close()
        self.assertTrue(self.new.wait_after(recent["seq"], timeout=0))

    def test_two_tabs_do_not_consume_each_others_delivery_changes(self):
        seq = self.new.snapshot()["seq"]
        cursor = self.new.delivery_cursor
        self.assertFalse(self.new.wait_after(seq, 0, delivery=cursor))
        self.new.delivery_changed()
        self.assertTrue(self.new.wait_after(seq, 0, delivery=cursor))
        # A receipt-only change doesn't move SQLite's sequence.
        self.assertTrue(self.new.snapshot(seq)["same"])
        self.assertTrue(self.new.wait_after(seq, 0, delivery=cursor))
        self.assertFalse(self.new.wait_after(seq, 0, delivery=self.new.delivery_cursor))

    def test_recovery_after_worker_loss(self):
        data = self.new.snapshot()
        identity = self.new.identity
        self.new._child.kill()
        self.new._child.wait(timeout=5)
        self.assertEqual(self.new.snapshot(),data)
        self.assertEqual(self.new.identity,identity)
        self.assertEqual(self.new.detail(1)["note"],"非公開")
        self.assertNotIn("非公開",str(data))

    def test_competing_writers(self):
        current = self.old.detail(1)
        def update(i):
            try:
                (self.new if i % 2 else self.old).edit("note",dict(current,note=str(i)),10)
                return 1
            except Conflict:
                return 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(update,range(24))),1)
        self.assertEqual(self.new.detail(1),self.old.detail(1))

    def test_handoff_matches_source_without_a_second_board_load(self):
        from unittest.mock import patch
        import mcp_server, serve_ai
        doc = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        ticket, job = mcp_server.B.by_id(doc, 7)
        job["drafts"] = [{"body_en":"Hidden body","target":"Other"},
                         {"body_en":"Sent body","sent":True,"target":"Earlier"}]
        ticket["events"] = [{"on":"2026-10-21","what":"Omitted old text"}] + [
            {"on":"2026-10-20","what":str(i)} for i in range(10)]
        job["prepared"] = {"built_at":"2026-10-01","conclusion":"Test","earlier":[{"at":"2026-09-01","text":"Old research"}],
                           "files":[{"path":"LocalFile"}]}
        other = next(j for t in doc["tickets"] for j in t["items"] if j["id"]!=7)
        other["prepared"] = {"files":[{"path":"LocalFile"}]}
        path = self.root / "board.json"
        path.write_text(json.dumps(doc,sort_keys=True))
        doc = json.loads(path.read_bytes())
        with patch.object(mcp_server, "_freshness", return_value=["verified"]), \
             patch.object(mcp_server.B, "load", side_effect=AssertionError("unexpected board reload")), \
             patch.object(workspace_app, "current_native_store", return_value=self.new), \
             patch.object(workspace_app, "delivery_revision", return_value="latest"):
            for portable in [True,False]:
                for ref,mode,n in [("item:7","work",1), ("item:7","work",0),
                                   ("ticket:TARIFF-BACKDATE","script",0),
                                   ("item:"+str(other["id"]),"work",0)]:
                    with self.subTest(portable=portable,ref=ref,mode=mode,draft=n):
                        selected = self.new.handoff(ref,n,mode,portable)
                        self.assertEqual(len(selected["tickets"]),1)
                        self.assertNotIn("Omitted old text",str(selected))
                        self.assertNotIn("Old research",str(selected))
                        self.assertNotIn("Sent body",str(selected))
                        if portable:
                            self.assertNotIn("LocalFile",str(selected))
                        if n:
                            self.assertNotIn("Hidden body",str(selected))
                        def brief(data):
                            return mcp_server.build_context_bundle(ref,draft_num=n,snapshot=data,
                                portable=portable,speaking=mode=="script",include_prep=mode=="script")
                        self.assertEqual(brief(doc),brief(selected))
            result, response = serve_ai.open_in_ai(dict(target="chatgpt",ref="item:7",draft=1,
                                                       deliveryRevision="latest"))
            self.assertEqual(result,200,response.get("error"))
            self.assertNotIn("Hidden body",response["brief"])
            self.assertIn("2026-10-21 after research",response["brief"])
        with self.assertRaises(ValueError):
            self.new.handoff("item:7",99,"work",True)
        sig = self.new._board_signature()
        path.write_text(path.read_text()+" ")
        self.new.shadow(path)
        with self.assertRaises(Conflict):
            self.new._call("handoff", expected_board=sig, focus="item:7", draft=1,
                           mode="work",portable=True)

    def test_draft_projection_and_revision_equivalence(self):
        doc = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        path = self.root/"board.json"
        ref = Store(self.root/"other")
        job = next(j for t in doc["tickets"] for j in t["items"]
                   if j.get("state","todo")=="todo" and j.get("draft"))
        for n in range(10):
            job["draft"]["body_ja"]=f"準備中 · {n}"
            path.write_text(json.dumps(doc,ensure_ascii=False),encoding="utf-8")
            (ref.path.parent/"board.json").write_bytes(path.read_bytes())
            self.new.shadow(path)
            ref.shadow(ref.path.parent/"board.json")
            def keyed(s):
                return {r["job"]:r for r in s.snapshot()["items"] if r["source"]=="desk"}
            got, expected = keyed(self.new),keyed(ref)
            self.assertEqual(got.keys(),expected.keys())
            for number in got:
                self.assertEqual(got[number]["revision"],expected[number]["revision"])
                for show in (True,False):
                    a = self.new.detail(got[number]["id"],with_drafts=show)
                    b = ref.detail(expected[number]["id"],with_drafts=show)
                    del a["id"],b["id"]
                    self.assertEqual(a,b)

    def test_delivery_views_match_source_and_support_closed_jobs(self):
        doc = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        doc["milestones"] = [{"id":"sample", "name":"Sample", "items":[1,2,3,8],
                              "tickets":[{"ref":"TARIFF-BACKDATE"}],
                              "phases":[{"what":"Check","items":[4]}]}]
        doc["milestones"].append({"id":"other","in_huddle":False,"name":"PRIVATE"})
        doc["huddle"] = {"for_date":"2026-10-19", "milestones":[{"id":"sample","update":"Test in progress"},
            {"id":"other","update":"PRIVATE"}], "blockers":["No blockers.",{"blocker":"Requires review","other":"PRIVATE"}],
            "plate":["Delivery review"]}
        doc["brief"] = {"for_date":"2026-10-19","lines":[{"what":"Verify","items":[1,1,2]}]}
        doc["other_notes"] = [{"title":"Catch-up","date":"2026-10-15","gist":"Latest","private":"PRIVATE"}]
        doc["meeting_note"] = {"date":"2026-10-18","found":False}
        doc["sessions"][0]["notes"] = [{"say_ja":"{確認|かくにん}します","private":"PRIVATE"}]
        doc["xws"] = {"for_date":"2026-10-18", "raised":[{"ref":"READ-GAP", "say":[
            {"ja_ruby":"{確認|かくにん}しています。","en":"Checking.","private":"PRIVATE"}]}]}
        doc["prioritization"] = {"builds":[{"kt":"KT-00042", "wave":"One", "ticket":"READ-GAP"}]}
        doc["script"]["before_start"] = ["Check calendar", {"label":"Review","what":"notes","ref":"READ-GAP"}]
        doc["sessions"][0].update(agenda=[{"topic":"Decisions","owner":"Jordan"}],
                                  timetable=[{"at":"12:00","what":"Break","mine":False}],
                                  bring=["Papers"])
        path = self.root/"board.json"
        path.write_text(json.dumps(doc))
        self.new.shadow(path)
        sig = self.new._board_signature()
        self.assertIsNone(self.new.ticket_view(sig,None,"2026-10-20")["brief"])
        self.assertEqual(self.new.ticket_view(sig,None,"2026-10-19")["brief"]["lines"][0]["items"],["1","2"])
        for today in ("2026-10-19","2026-10-23","2026-10-24"):
            for offset in (-1,0,1):
                self.assertEqual(self.new.ticket_view(sig,None,today,"week",offset),
                                 self.old.ticket_view(sig,None,today,"week",offset))
        for room in ("rollup","huddle","notes"):
            actual = self.new.ticket_view(sig,None,"2026-10-19",room)
            self.assertEqual(actual, self.old.ticket_view(sig,None,"2026-10-19",room))
            self.assertNotIn("PRIVATE", str(actual))
            self.assertEqual(actual["room"]["stale"],room == "rollup")
        for ref in [None]+[t["ref"] for t in doc["tickets"]]:
            with self.subTest(ref=ref):
                self.assertEqual(self.new.ticket_view(sig, ref, "2026-10-19"),
                                 self.old.ticket_view(sig, ref, "2026-10-19"))
        for store in (self.old, self.new):
            with self.assertRaises(Conflict):
                store.ticket_view("obsolete", None, "2026-10-19")

    def test_verified_poll_and_unavailable_board(self):
        path = self.root / "board.json"
        sample = (ROOT / "core/setup/sample-board.json").read_bytes()
        path.write_bytes(sample)
        data = self.new.verified_snapshot(0)
        self.assertTrue(any(item["source"] == "desk" for item in data["items"]))
        self.assertTrue(self.new.verified_snapshot(data["seq"])["same"])
        original = self.old.detail(1)
        path.unlink()
        with self.assertRaises(Conflict):
            self.new.verified_snapshot(data["seq"])
        with self.assertRaises(Conflict):
            self.new.edit("note", dict(original, note="lost"), 10)
        self.assertEqual(original, self.old.detail(1))
        path.write_bytes(sample)
        self.assertEqual(data["items"], self.new.verified_snapshot(0)["items"])

    def test_engine_isolation_and_due_dates(self):
        conf={"id":"acme","endpoint":"https://example.org/mcp"}
        batch={"complete":True,"cursor":"never expose","items":[]}
        self.new.connect(conf,"meetings","Notes",batch,None,20)
        self.assertEqual(self.new.next_check(),320)
        self.assertIsNone(self.new.claim(319))
        job=self.new.claim(320)
        self.assertTrue(self.new.has_active_checks(321))
        self.assertEqual(self.new.next_check(),500)
        self.assertFalse(self.new.claim(321))
        self.new.finish(job,323,batch)
        self.assertEqual(self.new.next_check(),623)
        self.assertFalse(self.new.has_active_checks(324))
        self.assertNotIn("never expose",str(self.new.snapshot()))
        self.new.configure(dict(DEFAULTS,interval=0),1,325)
        self.assertIsNone(self.new.next_check())

    def test_invalid_board_never_replaces_the_verified_copy(self):
        from copy import deepcopy
        from unittest.mock import patch
        import board
        path = self.root/"board.json"
        sample = json.loads((ROOT/"core/setup/sample-board.json").read_bytes())
        path.write_text(json.dumps(sample))
        with patch.object(board, "check", side_effect=AssertionError("Called Python parser")), \
             patch.object(Path, "read_bytes", side_effect=AssertionError("Read entire board in Python")):
            self.new.shadow(path)
        sig = self.new._board_signature()
        seq = self.new.snapshot()["seq"]
        bad = [
            lambda data, t, j: data.update(next_id=1),
            lambda data, t, j: data["tickets"].append(dict(t, items=[])),
            lambda data, t, j: t["items"].append(dict(j,state="done")),
            lambda data, t, j: j.update(steps=[{}]),
            lambda data, t, j: j.update(prepared={"findings":[{}]}),
            lambda data, t, j: j.update(remind={"on":"2026-01-05","at":"25:10","why":"Today"}),
            lambda data, t, j: j.update(urgency="this week"),
            lambda data, t, j: j.update(waits_on={"chase_on":"tomorrow"}),
            lambda data, t, j: j.update(state="todo",draft={"body_ja":"https://example.org/t/…"}),
            lambda data, t, j: j.update(draft={"body_unknown":"確認する"}),
            lambda data, t, j: t.update(prep={"script":[{"lines":[{"say_ja":"進捗"}]}]}),
            lambda data, t, j: data.update(milestones=[{"name":"Release","id":"test","items":[9988]}]),
            lambda data, t, j: data.update(huddle={"blockers":[{"blocker":"x","status":"unknown"}]}),
            lambda data, t, j: data.update(prioritization={"builds":[{"kt":"KT-123","wave":[]}]}),
        ]
        for k, corrupt in enumerate(bad):
            doc = deepcopy(sample)
            t = next(t for t in doc["tickets"] if t.get("items"))
            corrupt(doc,t,t["items"][0])
            with self.subTest(case=k):
                self.assertTrue(board.check(doc))
                path.write_text(json.dumps(doc))
                with self.assertRaises(ValueError):
                    self.new.shadow(path)
                self.assertEqual(self.new._call("signature"),sig)
                self.assertTrue(self.new.snapshot(seq)["same"])
        path.write_text('{"tickets":[')
        with self.assertRaises(ValueError):
            self.new.shadow(path)
        self.assertEqual(self.new._call("signature"),sig)
        self.assertTrue(self.new.snapshot(seq)["same"])
        path.write_text(json.dumps(sample))
        self.new.shadow(path)
        self.assertTrue(self.new.verified())

    def test_no_arbitrary_operations_or_sql(self):
        with self.assertRaises(ValueError):
            self.new._call("query",sql="SELECT 1")
        self.assertEqual(len(self.new.snapshot()["items"]),1)


def measure():
    with tempfile.TemporaryDirectory() as tmp:
        old = Store(Path(tmp))
        source={"id":"test","endpoint":"https://example.org/mcp"}
        items=[{"id":str(i),"title":f"Work {i} 確認", "text":"sample "*50,"revision":str(i)}
               for i in range(1000)]
        old.connect(source,"work","Test",{"complete":True,"items":items},None,10)
        seq=old.snapshot()["seq"]
        old.edit("note",dict(old.detail(1),note="sample"),20)
        new=NativeStore(Path(tmp))
        try:
            for name,after,count in (("idle",seq+1,200),("one change",seq,150),("full",0,20)):
                reference=old.snapshot(after)
                assert new.snapshot(after)==reference
                print(name,len(json.dumps(reference,ensure_ascii=False).encode()),"bytes")
                for store in (old,new):
                    samples=[]
                    for _ in range(count):
                        t=time.perf_counter_ns()
                        store.snapshot(after)
                        samples.append((time.perf_counter_ns()-t)/1e6)
                    print(f"{store.__class__.__name__} median {statistics.median(samples):.3f} ms "
                          f"p95 {sorted(samples)[int(count*.95)-1]:.3f} ms")
        finally:
            new.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary",type=Path)
    parser.add_argument("--benchmark",action="store_true")
    args=parser.parse_args()
    if sys.platform == "win32" and not args.binary.suffix:
        args.binary = args.binary.with_suffix(".exe")
    sys._dandori_store=args.binary.resolve(strict=True)
    from workspace_test import Workspace
    from connectors_test import Connections
    from posted_sync import PostedSync

    class NativeDelivery(PostedSync):
        def setUp(self):
            super().setUp()
            self.addCleanup(workspace_app.shutdown)
            self.assertIsInstance(workspace_app.store(), NativeStore)


        def test_native_retention_and_unwritable_history(self):
            import board, serve
            path = board.BOARD
            old = path.read_bytes()
            folder = path.parent / "history"
            folder.write_text("not a folder")
            def move():
                return serve.tick_from_page(dict(verb="step",step="1",n="1",compact=True,
                    deliveryRevision=workspace_app.delivery_revision()))
            code,reply=move()
            self.assertEqual(code,409)
            self.assertIn("recovery",reply["error"])
            self.assertEqual(path.read_bytes(),old)
            folder.unlink()
            if sys.platform != "win32":
                elsewhere = path.parent / "elsewhere"
                elsewhere.mkdir()
                folder.symlink_to(elsewhere)
                self.assertEqual(move()[0],409)
                self.assertEqual(list(elsewhere.iterdir()),[])
                self.assertEqual(path.read_bytes(),old)
                folder.unlink()
            folder.mkdir()
            for i in range(40):
                (folder/f"board-20250101-0000{i:02d}-tick.json").write_text("old")
            (folder/"board-personal.json").write_text("untouched")
            self.assertEqual(move()[0],200)
            self.assertFalse((folder/"board-20250101-000000-tick.json").exists())
            self.assertEqual(len(list(folder.glob("board-2*.json"))),40)
            self.assertEqual((folder/"board-personal.json").read_text(),"untouched")
            self.assertEqual(next(folder.glob("*-tick-*.json")).read_bytes(),old)

        def test_native_job_patch_preserves_unrelated_data_and_rejects_stale_edits(self):
            import board, serve, settings
            from unittest.mock import patch
            path = board.BOARD
            untouched = '{"id":"other","ref":"unchanged","items":[],"extension":{ "text":"別の案件" }}'
            doc = json.loads(path.read_bytes())
            doc["version"] = 1
            text = json.dumps(doc,ensure_ascii=False)
            text = text.replace('"tickets": [', '"tickets": ['+untouched+',', 1)
            path.write_text(text, encoding="utf-8")
            store = workspace_app.store()
            with patch.object(board,"load",side_effect=AssertionError("Loaded full board")), \
                 patch.object(board,"save",side_effect=AssertionError("Saved full board")), \
                 patch.object(settings, "owner_aliases",return_value={"owner"}):
                def update(verb, **fields):
                    folder = path.parent / "history"
                    copies = set(folder.glob("board-*.json"))
                    saved = path.read_bytes()
                    code, response = serve.tick_from_page(dict(verb=verb,n="1",compact=True,
                        deliveryRevision=workspace_app.delivery_revision(), **fields))
                    self.assertEqual(code,200,response.get("error"))
                    self.assertIn(untouched,path.read_text(encoding="utf-8"))
                    created, = set(folder.glob("board-*.json")) - copies
                    self.assertIn("-undo-" if verb=="undo" else "-tick-",created.name)
                    self.assertEqual(created.read_bytes(),saved)
                    if sys.platform != "win32":
                        self.assertEqual(created.stat().st_mode & 0o077,0)
                    return response
                for verb, kwargs in (("step",dict(step="1")), ("posted",dict(draft="1")),
                                     ("waiting",dict(who="Jordan")), ("done",{})):
                    with self.subTest(verb=verb):
                        original = json.loads(path.read_bytes())
                        reply = update(verb, **kwargs)
                        self.assertNotIn("body_en",str(reply))
                        update("undo",before=reply["before"])
                        current = json.loads(path.read_bytes())
                        old, new = [board.by_id(data,1)[1] for data in (original,current)]
                        self.assertGreater(len(new.pop("history")),len(old.pop("history",[])))
                        self.assertEqual(current,original)
                isolated, save = serve._page_job("1",True)
                self.assertEqual(len(isolated["tickets"]),1)
                self.assertNotIn("unchanged",str(isolated))
                current["tickets"][0]["title_en"]="Other edit"
                path.write_text(json.dumps(current))
                raced = path.read_bytes()
                with self.assertRaises(Conflict):
                    save("tick")
                self.assertEqual(path.read_bytes(),raced)
                self.assertFalse(list(path.parent.glob(".board.*.tmp")))
                sig,_ = store.job_target("1")
                with self.assertRaises(ValueError):
                    store.commit_job(sig,"1",fields={"title":"forbidden"},append=[],receipts=[])
                self.assertEqual(path.read_bytes(),raced)

        def test_move_sequences_match_the_reference(self):
            from copy import deepcopy
            from unittest.mock import patch
            import tick

            self.item["draft"]["body_ja"] = "見積もりをお願いします。"
            self.item["custom"] = {"keep": True}
            self.item["waits_on"] = None
            cases = [
                [{"draft": 1}, {"draft": 2}, {"chase": "2026-01-15"}, {"mine": True}],
                [{"draft": 2}, {"draft": 1, "waiting": "Alex"}],
                [{"draft": 1}, {"draft": 2, "sent": True}],
                [{"step_num": 1}, {"step_num": 1, "undo": True}, {"step_num": 2}],
                [{"waiting": "Alex", "note": "確認中"}, {"chase": "next cycle"}, {"undo": True}],
                [{"chase": "2026-01-08"}], [{"dropped": True}], [{"sent": True}], [{}],
            ]
            with patch.object(tick.B, "save"):
                for sequence in cases:
                    reference, native = deepcopy(self.data), deepcopy(self.data)
                    for move in sequence:
                        with self.subTest(sequence=sequence, move=move):
                            for data, worker in ((reference, None), (native, workspace_app.store())):
                                ok, err, _ = tick.apply_move(["1"], data=data, native=worker,
                                                            remind=False, rebuild_fn=lambda: None, **move)
                                self.assertTrue(ok, err)
                            self.assertEqual(native, reference)

    class NativeWorkspace(Workspace):
        def setUp(self):
            super().setUp()
            self.addCleanup(workspace_app.shutdown)
            self.assertIsInstance(self.s,NativeStore)

    suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(t)
                             for t in (NativeWorkspace, Parity, Connections, NativeDelivery))
    result=unittest.TextTestRunner().run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    if args.benchmark:
        measure()
