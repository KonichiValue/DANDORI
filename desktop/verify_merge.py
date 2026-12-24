"""Exercise the packaged board writer on disposable boards, without provider access."""
from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"tests"))
import board_duplicates as fixtures
import board
import settings
import workspace_app


class NativeMerge(fixtures.BoardDuplicates):
    def setUp(self):
        super().setUp()
        directory = patch.object(settings, "STATE_DIR", board.BOARD.parent)
        directory.start()
        self.addCleanup(directory.stop)
        self.addCleanup(workspace_app.shutdown)
        self.owner = workspace_app.store()
        self.assertEqual(self.owner.backend, "rust")
        self.assertIs(board._native_writer(board.BOARD), self.owner)
        # A passing case must exercise the Rust implementation, even if the
        # reference implementation happens to produce identical JSON.
        for name in ("merge", "_check_additions", "vanished", "keep_earlier", "prune_ticked"):
            hook = patch.object(board, name, side_effect=AssertionError("Used reference writer"))
            hook.start()
            self.addCleanup(hook.stop)

    def initial(self):
        self.write({"new_tickets":[fixtures.TICKET,{"id":"B","ref":"B"},{"id":"C","ref":"C"}],
                    "new_items":[fixtures.JOB]})

    def test_old_writer_retains_its_base_across_many_other_loads(self):
        self.initial()
        stale, current = board.load(), board.load()
        current["headline"] = "Published"
        board.save(current)
        for _ in range(board._BASES_KEPT + 2):
            board.load()
        stale["tickets"][0]["items"][0]["progress_note"] = "調査中"
        board.save(stale)
        result = board.load()
        self.assertEqual(result["headline"], "Published")
        self.assertEqual(result["tickets"][0]["items"][0]["progress_note"], "調査中")
        self.assertEqual(result, stale)
        self.assertNotIn("_base_text", result)

    def test_direct_replay_does_not_invalidate_the_projection(self):
        self.initial()
        data = board.load()
        before = self.owner._board_signature()
        with patch.object(board.io_util, "atomic_write_text", side_effect=AssertionError("Rewrote file")), \
                patch.object(board, "check", side_effect=AssertionError("Repeated validation")):
            board.save(data)
        self.assertEqual(self.owner._board_signature(), before)

    def test_disappeared_board_is_not_recreated_from_memory(self):
        self.initial()
        old = board.load()
        board.BOARD.unlink()
        with self.assertRaisesRegex(ValueError, "disappeared"):
            board.save(old)
        self.assertFalse(board.BOARD.exists())

    def test_rehoming_and_both_histories(self):
        self.initial()
        one, two = board.load(), board.load()
        for doc, dest in ((one, 1), (two, 2)):
            item = doc["tickets"][0]["items"].pop()
            doc["tickets"][dest].setdefault("items", []).append(item)
            item["history"].append({"note":str(dest)})
            item[f"custom_{dest}"] = "進捗"
            board.save(doc)
        (ticket, job), = board.items(board.load())
        self.assertEqual(ticket["ref"],"C")
        self.assertEqual(job["id"],1)
        self.assertEqual(job["custom_1"],job["custom_2"])
        self.assertCountEqual([line["note"] for line in job["history"]],["opened","1","2"])

    def test_local_references_follow_their_own_allocation(self):
        self.initial()
        one, two = board.load(), board.load()
        for doc, title in ((one,"First"),(two,"Second")):
            jobs = doc["tickets"][0]["items"]
            jobs.append(dict(id=board.next_id(doc),title=title))
            jobs.append(dict(id=board.next_id(doc),title=title+" follow-up",after=2))
            doc["milestones"] = [{"id":title,"name":title,"items":[2],"phases":[{"what":"Test","items":[3]}]}]
            doc["brief"] = {"lines":[{"what":title,"items":[2,3]}]}
            board.save(doc)
        result = board.load()
        ids = {job["title"]:job["id"] for _,job in board.items(result)}
        for title in ("First","Second"):
            _, follow = board.by_id(result, ids[title+" follow-up"])
            self.assertEqual(follow["after"],ids[title])
            section = next(m for m in result["milestones"] if m["id"]==title)
            self.assertEqual(section["items"], [ids[title]])
            self.assertEqual(section["phases"][0]["items"], [follow["id"]])
        self.assertEqual(ids["First"],2)
        self.assertEqual(result["brief"]["lines"][0]["items"],[ids["Second"],ids["Second follow-up"]])

    def test_prune_preserve_and_protect(self):
        self.initial()
        data = board.load()
        item = board.by_id(data,1)[1]
        item.update(steps_done={"Missing":"10:00","Read the report":"11:00"},
                    prepared={"findings":["共有済み","Next"],"notes":[{"heading":"Who","body":"Alex"}],
                              "earlier":[{"text":"Before"}]})
        board.save(data)
        self.assertEqual(item["steps_done"], {"Read the report":"11:00"})
        item.update(steps=[],prepared={"findings":["Next"]})
        board.save(data)
        self.assertNotIn("steps_done", item)
        self.assertEqual([v["text"] for v in item["prepared"]["earlier"]],["共有済み","Who: Alex","Before"])
        safe = board.BOARD.read_bytes()
        data["tickets"][0]["items"].clear()
        with self.assertRaisesRegex(ValueError,"would lose"):
            board.save(data)
        self.assertEqual(board.BOARD.read_bytes(),safe)

    def test_disappearing_worker_never_uses_unverified_fallback(self):
        self.initial()
        edit = board.load()
        original = board.BOARD.read_bytes()
        edit["headline"]="Proposed"
        with patch.object(self.owner,"merge_board",side_effect=OSError("Disconnected")):
            with self.assertRaises(OSError):
                board.save(edit)
        self.assertEqual(board.BOARD.read_bytes(), original)

    def test_native_publish_and_lost_reply(self):
        self.initial()
        initial = board.load()
        initial["headline"] = "契約内容を確認"
        publish = self.owner.merge_board

        def lose_reply(**fields):
            result = publish(**fields)
            self.assertTrue(result["published"])
            raise OSError("Lost response after publication")

        with patch.object(board.io_util, "atomic_write_text", side_effect=AssertionError("Python publication")), \
                patch.object(self.owner, "merge_board", side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, "Lost response"):
                board.save(initial)
        self.assertEqual(board.load()["headline"], "契約内容を確認")
        self.assertFalse(list(board.BOARD.parent.glob(".board.*.tmp")))

    def test_first_publish_cannot_replace_a_racing_writer(self):
        self.assertFalse(board.BOARD.exists())
        local = board.load()
        local["headline"] = "mine"
        publish = self.owner.merge_board
        other = dict(local, headline="other")

        def compete(**fields):
            board.BOARD.write_text(json.dumps(other), encoding="utf-8")
            return publish(**fields)

        with patch.object(self.owner, "merge_board", side_effect=compete):
            with self.assertRaisesRegex(ValueError, "changed"):
                board.save(local)
        self.assertEqual(board.load(), other)

    def test_race_at_publish_preserves_the_new_file(self):
        self.initial()
        local=board.load()
        local["headline"]="Local"
        other=copy.deepcopy(local)
        other["headline"]="External"
        read=self.owner.merge_board
        def replace(**fields):
            answer=read(**fields)
            new=board.BOARD.with_suffix(".replacement")
            new.write_text(json.dumps(other), encoding="utf-8")
            new.replace(board.BOARD)
            return answer
        with patch.object(self.owner,"merge_board",side_effect=replace):
            with self.assertRaisesRegex(ValueError,"changed"):
                board.save(local)
        self.assertEqual(board.load(),other)

    def test_overlapping_writers_never_lose_jobs_or_events(self):
        self.initial()
        barrier = threading.Barrier(8)
        def update(i):
            data = board.load()
            ticket = data["tickets"][0]
            ticket["items"].append(dict(id=board.next_id(data),title=f"Work {i}"))
            ticket.setdefault("events",[]).append({"what":f"議題 {i}"})
            barrier.wait(timeout=10)
            board.save(data)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(update,range(8)))
        result = board.load()
        self.assertEqual(sorted(job["id"] for _,job in board.items(result)),list(range(1,10)))
        self.assertCountEqual([event["what"] for event in result["tickets"][0]["events"]],
                              [f"議題 {i}" for i in range(8)])
        self.assertEqual(result["next_id"],10)


if __name__=="__main__":
    binary = Path(sys.argv.pop(1))
    if sys.platform=="win32" and not binary.suffix:
        binary = binary.with_suffix(".exe")
    sys._dandori_store = binary.resolve(strict=True)
    unittest.main()
