"""Offline regressions for delivery evidence. Never connect to a workspace."""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import notify
import release_updates
import scout


def task(gid, upstream=(), downstream=(), done=False):
    return dict(gid=gid, completed=done, modified_at="2026-01-01",
                dependencies=[dict(gid=i) for i in upstream],
                dependents=[dict(gid=i) for i in downstream])


def walk(roots, tasks):
    q = dict(tag="census", args=dict(opt_fields=scout.LINK_FIELDS))
    reads = [(q, json.dumps(dict(data=roots)))]
    def fetch(batch):
        return [(item, json.dumps(tasks[item["args"]["task_id"]])) for item in batch
                if item["args"]["task_id"] in tasks]
    return scout._linked_work(reads, set(), fetch)


class Evidence(unittest.TestCase):
    def test_chain_cycle_shared_and_closed(self):
        roots = [task("1", ["2"], ["4"]), task("5", ["2"])]
        rows = {"2": task("2", ["3"], ["6"]), "3": task("3", ["2"]),
                "4": task("4", [], ["7"], True), "7": task("7", [], ["4"])}
        links, gaps = walk(roots, rows)
        self.assertEqual(gaps, 0)
        self.assertEqual(set(links), {"1:dependencies:2", "1:dependencies:3",
                                     "1:dependents:4", "1:dependents:7", "5:dependencies:2", "5:dependencies:3"})
        rows["3"]["modified_at"] = "2026-01-02"
        changes = scout._related_changes(walk(roots, rows)[0], links, {})
        self.assertEqual({r["root"] for r in changes}, {"1", "5"})
        self.assertEqual(scout._related_changes(links, links, {}), [])
        self.assertEqual(walk(roots, {})[1], 2)
        del roots[0]["dependencies"]
        self.assertGreater(walk(roots, rows)[1], 0)

    def test_linked_chat_replies(self):
        channel = "D123456789"
        url = "https://example.slack.com/archives/" + channel + "/p1700000000000000"
        now = datetime.fromtimestamp(1700000200, timezone.utc)
        board = {"tickets": [dict(ref="Book", id="123", events=[dict(source_url=url)])]}
        anchors = scout._dm_anchors(board, now)
        body = "\n".join(f"=== Message from Alex at 10:00 ===\nMessage TS: {stamp}.000000\n> {text}"
                         for stamp, text in [(1700000102, "yes"), (1700000101, "same timing?"),
                                             (1700000100, "test the ticket above")])
        tool = "mcp__slack__slack_read_channel"
        self.assertTrue(scout._complete_slack(tool, body, None))
        self.assertFalse(scout._complete_slack(tool, body + "\n=== Message from Alex at 10:01 ===", None))
        messages = [dict(m, source="linked_dm:demo") for m in scout._parse_channel_messages(body, channel)]
        result = scout._contextual_messages(messages + messages, anchors)
        self.assertEqual(len(result), 3)
        self.assertTrue(result[-1]["text"].endswith("yes"))
        self.assertEqual(result[-1]["candidates"][0]["ticket"], "Book")
        self.assertEqual(scout._contextual_messages(messages[:1], anchors), messages[:1])
        with patch.object(scout.settings, "now", return_value=now):
            pending = scout._unlinked(board, {}, result)
            self.assertEqual(len(pending), 3)
            board["tickets"][0]["events"].append(dict(source_url=result[-1]["url"]))
            self.assertEqual(len(scout._unlinked(board, dict(unlinked_dm=pending), [])), 2)

    def test_standalone_delivery_update_hours_after_ticket_link(self):
        channel = "D123456789"
        url = "https://example.slack.com/archives/" + channel + "/p1700000000000000"
        board = {"tickets": [dict(ref="Books", id="123", events=[dict(source_url=url)])]}
        anchors = scout._dm_anchors(board, datetime.fromtimestamp(1700020000, timezone.utc))
        for text in ("Perfect, merged now.", "Fixed", "Released", "Unblocked", "Rolled back",
                     "Tested", "PR approved", "マージ済み", "version monitor"):
            body = f"=== Message from Alex at 14:00 ===\nMessage TS: 1700010000.123456\n> {text}"
            rows = [dict(m, source="linked_dm:demo") for m in scout._parse_channel_messages(body, channel)]
            self.assertEqual(len(rows), 1)
            self.assertEqual(scout._contextual_messages([dict(rows[0], text="See you at lunch")], anchors), [])
            result = scout._contextual_messages(rows, anchors)
            self.assertEqual(result[0]["candidates"][0]["ticket"], "Books")
            self.assertTrue(result[0]["url"].endswith("/p1700010000123456"))

    def test_dm_offer_recovers_earlier_link_even_without_open_jobs(self):
        import digest
        channel = "D123456789"
        url = "https://example.slack.com/archives/" + channel + "/p1700000000000000"
        board = {"tickets": [dict(ref="Books", id="123", items=[], events=[dict(source_url=url)])]}
        anchors = scout._dm_anchors(board, datetime.fromtimestamp(1700440000, timezone.utc))
        body = "\n".join(f"=== Message from Alex at 10:00 ===\nMessage TS: {stamp}.000000\n> {msg}"
                         for stamp, msg in [(1700432000, "Deployed on prod and test"),
                                            (1700433000, "Do you need support testing it?")])
        messages = [dict(m, source="linked_dm:demo") for m in scout._parse_channel_messages(body, channel)]
        result = scout._contextual_messages(messages, anchors)
        with patch.object(digest, "_lines", []):
            expanded = digest._delta_plan(board, dict(changed=True, slack_messages=result))
            output = "\n".join(digest._lines)
        self.assertIn("Books", expanded)
        self.assertEqual(output.count("slack_read_channel channel_id=" + channel), 1)
        self.assertIn("latest=1700433001", output)
        self.assertIn("zero open jobs", output)
        self.assertIn("one reply draft", output)

    def test_review_queue_does_not_hide_sync_failures_or_block_a_fresh_desk(self):
        import serve_agent
        now = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)
        seen = dict(unlinked_dm=2, verified_clean_at=now.isoformat())
        with patch.object(serve_agent, "board_checked_at", return_value=""), \
                patch.object(scout.settings, "now", return_value=now), \
                patch.object(scout, "pending_sync", return_value=False) as pending:
            label, tone = serve_agent.sync_status_info(seen)
            self.assertIn("Slack", label)
            self.assertEqual(tone, "ok")
            self.assertEqual(serve_agent.sync_status_info(dict(seen, link_gaps=1))[1], "warn")
            self.assertEqual(serve_agent.sync_status_info(dict(seen, verified_clean_at=""))[1], "warn")
            self.assertEqual(serve_agent.sync_status_info(dict(seen, verified_clean_at="2026-03-30T12:00:00Z"))[1], "warn")
            pending.return_value = True
            self.assertEqual(serve_agent.sync_status_info(seen), ("Changes pending", "warn"))

    def test_handoff_limits_review_warning_to_its_ticket(self):
        import mcp_server
        seen = dict(verified_clean_at=scout.settings.now().isoformat(), unlinked_dm={
            "private": dict(refs=["Book"], url="private-url"),
            "other": dict(refs=["Unrelated"], text="private-body")})
        with patch.object(scout, "load_seen", return_value=seen), patch.object(scout, "pending_sync", return_value=False):
            result = " ".join(mcp_server._freshness({}, {"ref": "Book"}))
            self.assertIn("awaiting review: 1", result)
            for secret in ("private", "Unrelated", "no changes"):
                self.assertNotIn(secret, result)
            unrelated = " ".join(mcp_server._freshness({}, {"ref": "Other"}))
            self.assertNotIn("Slack", unrelated)
            self.assertIn("no changes", unrelated)
            seen["link_gaps"] = 2
            self.assertIn("incomplete", " ".join(mcp_server._freshness({}, {"ref": "Other"})))

    def test_receipt_hides_drafts(self):
        def snapshot(status, draft):
            b = dict(tickets=[dict(ref="Book", asana=dict(status=status),
                                   items=[dict(id=3, draft=draft)])])
            return notify.change_snapshot(b)[0]["Book"]
        lines = notify._describe(snapshot("Open", "first"), snapshot("Waiting", "secret"))
        self.assertIn("Status Open → Waiting", lines)
        self.assertNotIn("secret", str(lines))

    def test_status_poll_keeps_evidence_out_of_public_banner(self):
        record = dict(ref="Book", lines=["Private note"], removed=False, at="2026-01-01T10:00")
        with patch.object(notify._activity, "load", return_value=dict(text="1 ticket updated", recent=[record])):
            self.assertNotIn("Private", str(notify.activity_summary()))
            self.assertEqual(notify.activity_summary("2026-01-01")["labels"]["Book"], "Private note")
            self.assertFalse(notify.activity_summary("2026-01-02")["labels"])
        with patch.object(scout.io_util.CachedJson, "load", return_value={"unlinked_dm": {"private": {}}}):
            status = scout.load_seen(status_only=True)
            self.assertEqual(status["unlinked_dm"], 1)
            self.assertNotIn("private", str(status))

    def test_watcher_rearms_on_first_setup(self):
        import desk_watch
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "default"
            current.mkdir()
            changes = []
            watcher = desk_watch.DeskWatch(lambda: current, lambda **kw: changes.append(kw))
            seen = []
            def observe():
                nonlocal current
                seen.append(watcher.directory())
                if len(seen) == 1:
                    current = current.rename(root / "selected")
                    (current / "board.json").write_text("{}")
                    raise OSError("directory replaced")
            try:
                with patch.object(desk_watch.select, "kqueue", create=True), patch.object(watcher, "_native", observe):
                    watcher._run()
                self.assertEqual(seen, [root / "default", root / "selected"])
                self.assertEqual(changes, [{"board_changed": True}])
            finally:
                watcher.reader.close()
                watcher.writer.close()

    def test_editor_acknowledgements_out_of_order(self):
        tab = "sample-test-tab"
        release_updates.editor(tab, True, 3)
        release_updates.editor(tab, False, 2)
        self.assertIn(tab, release_updates._editors)
        release_updates.editor(tab, False, 4)
        release_updates.editor(tab, True, 3)
        release_updates.editor(tab, True, 4)
        release_updates.editor(tab, True)
        self.assertNotIn(tab, release_updates._editors)


if __name__ == "__main__":
    unittest.main()
