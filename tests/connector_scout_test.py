"""Replay the direct and legacy transports without live tools or a paid model."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import agent
import calendar_sync
import connector_scout as direct
import connectors
import scout
import serve_agent
import settings


def schema(name, keys):
    fields = {k: {"type": v} for k, v in keys.items()}
    return {"name": name, "annotations": {"readOnlyHint": True},
            "inputSchema": {"type": "object", "properties": fields}}


TASKS = schema("search_tasks", {"assignee_any": "string", "completed": "boolean"})
THREAD = schema("slack_read_thread", {"channel_id": "string", "message_ts": "string"})
CALENDAR = schema("calendar_search_events", {"calendar_id": "string", "time_min": "string",
                                            "time_max": "string", "page_size": "integer", "page_token": "string"})
QUERIES = [
    {"tag": "census", "tool": "mcp__asana__search_tasks", "args": {"assignee_any": "me", "completed": False}},
    {"tag": "thread:C123:1", "tool": "mcp__slack__slack_read_thread",
     "args": {"channel_id": "C123", "message_ts": "1"}},
]
META = {"excl_gids": set(), "stories_since": "2026-01-01", "thread_meta": {}, "checked_urls": []}


def server(id_, tool):
    return {"id": id_, "endpoint": f"https://{id_}.example.org/",
            "tools": {tool["name"]: connectors._tool(tool)["schema_hash"]}}


class FakeSession:
    def __init__(self, name, tool, fixture):
        self.name = name
        self.tool = tool
        self.fixture = fixture
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def request(self, method, params):
        if method == "tools/list":
            return {"tools": [self.tool]}
        self.calls.append(params)
        result = self.fixture.pop(0)
        if isinstance(result, Exception):
            raise result
        return {"structuredContent": result}


class DirectScout(unittest.TestCase):
    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.servers = {"asana": server("tasks", TASKS), "slack": server("threads", THREAD),
                        "google": server("calendar", CALENDAR)}
        self.raw = json.dumps({"workspace": str(self.root), "servers": self.servers})
        self.patch(mock.patch.dict(os.environ, {"DANDORI_SCOUT_MCP": self.raw}))
        self.patch(mock.patch.multiple(settings, CLIENT_DIR=self.root, STATE_DIR=self.root,
                                       CONFIG=self.root / "config", conf=lambda: {}))
        self.patch(mock.patch.multiple(scout, LOCK=self.root / "scout.lock", LOG=self.root / "log",
                                       SEEN=self.root / "scout.json", DELTA=self.root / "delta.json",
                                       build_queries=lambda *args: (QUERIES, META), _recent=()))
        self.patch(mock.patch.multiple(calendar_sync, LOCK=self.root / "calendar.lock",
                                       STORE=self.root / "calendar.json", SEEN=self.root / "calendar-seen",
                                       load_raw=lambda: {}, unread_notes=lambda b: [], standup_notes=lambda b: None))
        self.patch(mock.patch.object(scout.B, "BOARD", self.root / "board.json"))
        scout.B.BOARD.write_text(json.dumps({"tickets": [], "brief": {"for_date": settings.today().isoformat()}}))
        self.pick = self.patch(mock.patch.object(agent, "pick", return_value=None))
        self.sessions = {
            "tasks": FakeSession("tasks", TASKS, [{"data": []}]),
            "threads": FakeSession("threads", THREAD, [{"messages": "no new replies"}]),
            "calendar": FakeSession("calendar", CALENDAR, [{"items": []}]),
        }
        self.session = self.patch(mock.patch.object(direct, "_session",
                                  side_effect=lambda cfg, timeout: self.sessions[cfg["id"]]))

    def test_direct_zero_tokens_same_coverage(self):
        got = scout.check(check_calendar=False)
        self.assertFalse(got.get("error"), got)
        self.assertFalse(got["changed"])
        self.assertEqual(got["calls"], 2)
        self.assertEqual(got["usage"], {"input_tokens": 0, "output_tokens": 0})
        self.assertEqual(scout.load_seen()["last_stats"]["transport"], "direct")
        self.assertTrue(scout.load_seen()["verified_clean_at"])
        self.assertFalse(scout.DELTA.exists())
        self.pick.assert_not_called()
        for query, name in zip(QUERIES, ("tasks", "threads")):
            self.assertEqual(self.sessions[name].calls[0]["arguments"], query["args"])

    def test_direct_change_creates_evidence_delta(self):
        self.sessions["tasks"].fixture = [{"data": [{"gid": "123", "name": "New assignment",
                                                   "modified_at": "2026-11-10T11:00:00Z"}]}]
        got = scout.check(check_calendar=False)
        self.assertTrue(got.get("changed"), got)
        self.assertEqual(got["transport"], "direct")
        self.assertFalse(scout.load_seen().get("verified_clean_at"))
        self.assertEqual(json.loads(scout.DELTA.read_text())["census_added"][0]["gid"], "123")

    def test_partial_or_rate_limited_does_not_touch_existing_delta(self):
        scout.DELTA.write_text("pending")
        scout.SEEN.write_text('{"verified_clean_at":"past"}')
        for value in ({"data": [], "next_page": {"offset": "later"}}, {"data": [{}]},
                      connectors.ConnectorError("rate_limit", "wait", 1500)):
            self.sessions["tasks"].fixture = [value]
            self.sessions["threads"].fixture = [{"messages": ""}]
            got = scout.check(check_calendar=False)
            self.assertIn("error", got)
            self.assertEqual(scout.DELTA.read_text(), "pending")
            self.assertEqual(scout.SEEN.read_text(), '{"verified_clean_at":"past"}')
        self.assertEqual(got["retry_after"], 1500)
        self.pick.assert_not_called()

    def test_bad_scope_or_missing_tool(self):
        for invalid in ({"tools": {"create_task": "c" * 64}}, {"endpoint": "http://unapproved"}):
            bad = dict(self.servers["asana"], **invalid)
            os.environ["DANDORI_SCOUT_MCP"] = json.dumps({"workspace": str(self.root), "servers": {"asana": bad}})
            self.assertIn("error", scout.check(check_calendar=False))
        os.environ["DANDORI_SCOUT_MCP"] = json.dumps({"workspace": str(self.root),
                                                     "servers": {"asana": self.servers["asana"]}})
        self.assertIn("error", scout.check(check_calendar=False))
        self.session.assert_not_called()
        self.pick.assert_not_called()

    def test_changed_input_schema(self):
        self.sessions["tasks"].tool = schema("search_tasks", {"changed": "string"})
        got = scout.check(check_calendar=False)
        self.assertIn("error", got)
        self.assertFalse(self.sessions["tasks"].calls)

    def test_disabled_or_different_workspace_is_legacy(self):
        with mock.patch.object(settings, "CLIENT_DIR", self.root / "other"):
            self.assertFalse(scout.direct_enabled())
            self.assertFalse(scout.direct_calendar())
        os.environ.pop("DANDORI_SCOUT_MCP")
        self.assertIn("Claude", scout.check(check_calendar=False)["error"])
        self.pick.assert_called_once_with("claude")
        self.session.assert_not_called()

    def test_direct_calendar_paged(self):
        self.sessions["calendar"].fixture = [
            {"items": [], "nextPageToken": "p2"},
            {"items": [{"id": "event", "summary": "Review", "start": "2026-12-24T10:00:00+00:00",
                        "end": "2026-12-24T10:30:00+00:00"}]},
        ]
        result = calendar_sync.fetch()
        self.assertEqual(result["events"], 1)
        self.assertEqual(self.sessions["calendar"].calls[1]["arguments"]["page_token"], "p2")
        self.assertTrue(calendar_sync.STORE.exists())
        self.pick.assert_not_called()

    def test_incomplete_calendar_does_not_overwrite(self):
        calendar_sync.STORE.write_text("prior")
        self.sessions["calendar"].fixture = [{"items": [], "next_page_token": "same"}] * 2
        self.assertIn("error", calendar_sync.fetch())
        self.assertEqual(calendar_sync.STORE.read_text(), "prior")
        self.assertFalse(calendar_sync.SEEN.exists())

    def test_legacy_grant_does_not_block_read_only_coverage(self):
        with mock.patch.object(serve_agent, "unavailable", return_value={"account", "asana", "google"}), \
             mock.patch.object(scout, "daily_full_refresh_due", return_value=False), \
             mock.patch.object(calendar_sync, "due", return_value=True), \
             mock.patch.object(serve_agent, "read_calendar") as reader:
            got = serve_agent._check_for_changes(False, False)
        self.assertFalse(got["changed"])
        reader.assert_called_once()
        self.pick.assert_not_called()

    def test_rate_limit_honoured_on_manual_refresh(self):
        before = time.time()
        with mock.patch.object(serve_agent, "scout_state", {"state": "idle"}), \
             mock.patch.object(serve_agent, "request_check"), \
             mock.patch.object(serve_agent, "lock_held", return_value=False), \
             mock.patch.object(serve_agent, "_board_path", return_value=scout.B.BOARD), \
             mock.patch.object(serve_agent, "_check_for_changes") as check:
            serve_agent._finish_scout({"error": "wait", "retry_after": 1234}, False, time.monotonic(), "")
            self.assertGreaterEqual(serve_agent.scout_state["limited_until"], before + 1234)
            serve_agent.run_scout(force=True)
            check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
