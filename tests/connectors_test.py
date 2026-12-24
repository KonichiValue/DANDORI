"""Sanitised, offline MCP transport and mapping acceptance tests."""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import connector_http as H  # noqa: E402
import connectors as C  # noqa: E402

ENDPOINT = "https://tools.example.org/org/mcp"
CONFIG = {"id": "team", "endpoint": ENDPOINT}
TOKEN = "redacted-for-test"
TOOL = {
    "name": "asana_list_tasks", "description": "List assignments in one project",
    "annotations": {"readOnlyHint": True},
    "inputSchema": {"type": "object", "properties": {
        "offset": {"type": "string"}, "project": {"type": "string"},
        "syncToken": {"type": "string"},
    }, "required": ["project"]},
}
TASK = {"gid": "123", "name": "Check replies", "assignee": {"name": "Sam"},
        "permalink_url": "https://example.org/t/123", "internal": "excluded"}


def configured():
    return dict(CONFIG, capabilities={"work": C.mapping("Asana", C._tool(TOOL), {"project": "p1"})})


class Reply(io.BytesIO):
    def __init__(self, data=None, status=200, headers=None):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.status = status
        self.headers = {"Content-Type": "application/json", **(headers or {})}

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


def ok(i, result, **kwargs):
    return Reply({"jsonrpc": "2.0", "id": i, "result": result}, **kwargs)


def catalog(i=1):
    return ok(i, {"tools": [TOOL]})


def content(i, **data):
    return ok(i, {"structuredContent": data})


class Connections(unittest.TestCase):
    native = None

    @classmethod
    def setUpClass(cls):
        # The native package harness sets this to its verified worker. Run
        # exactly the same transport fixtures through either implementation.
        if getattr(sys, "_dandori_store", None):
            from native_store import NativeStore
            work = tempfile.TemporaryDirectory()
            cls.addClassCleanup(work.cleanup)
            cls.native = NativeStore(Path(work.name) / "state")
            cls.addClassCleanup(cls.native.close)

    def setUp(self):
        # These fixtures always use a fake socket. Native HTTPS uses its
        # own isolated loopback TLS tests, never this synthetic provider URL.
        adapter = mock.patch.object(H, "_native_binary", return_value=None)
        adapter.start()
        self.addCleanup(adapter.stop)
        patcher = mock.patch.object(H.http.client, "HTTPSConnection")
        self.client = patcher.start()
        self.addCleanup(patcher.stop)
        self.http = self.client.return_value
        self.resolve = mock.Mock(return_value=TOKEN)

    def read(self, *replies, config=None, cursor=None):
        self.http.getresponse.side_effect = list(replies)
        return C.fetch(config or configured(), "work", cursor, resolve_token=self.resolve,
                       normalize=self.native.normalize if self.native else None)

    def error(self, code, *replies, **kwargs):
        with self.assertRaises(C.ConnectorError) as err:
            self.read(*replies, **kwargs)
        self.assertEqual(code, err.exception.code)
        self.assertNotIn(TOKEN, str(err.exception))
        return err.exception

    def test_mapping_and_content_hash(self):
        value = self.read(catalog(), content(2, data=[TASK]))
        self.assertTrue(value["complete"])
        self.assertIsNone(value["cursor"])
        record, = value["items"]
        self.assertEqual(record["assignee"], "Sam")
        self.assertNotIn("internal", record)
        changed = self.read(catalog(), content(2, data=[dict(TASK, name="Done")]))
        self.assertNotEqual(record["revision"], changed["items"][0]["revision"])
        self.resolve.assert_called_with("team", ENDPOINT)

    def test_workspace_batches_only_the_reviewed_mapping(self):
        import workspace_app
        adapter = mock.Mock()
        adapter.normalize.side_effect = self.native.normalize if self.native else (
            lambda rows: [C._local_record(dict(item)) for item in rows])
        self.http.getresponse.side_effect = [
            catalog(), content(2, data=[TASK, dict(TASK, gid=124)], unrelated=TOKEN),
        ]
        with mock.patch.object(workspace_app, "store", return_value=adapter), \
                mock.patch.object(workspace_app, "resolve_token", self.resolve):
            result = workspace_app._fetch(configured(), "work")
        sent, = adapter.normalize.call_args.args
        adapter.normalize.assert_called_once()
        self.assertEqual(len(sent), 2)
        self.assertEqual(set(sent[0]), {"id", "title", "url", "assignee"})
        self.assertNotIn(TOKEN, str(sent))
        self.assertNotIn(ENDPOINT, str(sent))
        self.assertEqual([item["id"] for item in result["items"]], ["123", "124"])

    def test_normalization_failure_never_retries_or_returns_a_delta(self):
        for failure in [ValueError(TOKEN), [], [{"title": "Missing revision"}]]:
            self.http.getresponse.side_effect = [catalog(), content(2, data=[TASK])]
            adapter = mock.Mock()
            if isinstance(failure, Exception):
                adapter.side_effect = failure
            else:
                adapter.return_value = failure
            with self.assertRaises(C.ConnectorError) as err:
                C.fetch(configured(), "work", resolve_token=self.resolve, normalize=adapter)
            self.assertEqual(err.exception.code, "incomplete")
            self.assertNotIn(TOKEN, str(err.exception))
            adapter.assert_called_once()
        self.assertEqual(self.http.request.call_count, 6)

    def test_unicode_normalization_revision_and_tombstones(self):
        cfg = configured()
        cfg["capabilities"]["work"]["fields"] = {"id": "gid", "text": "message", "author": "person",
                                                "updated_at": "date", "revision": "rev", "deleted": "gone"}
        body = [{"gid": 123, "message": "\x1c 会議📝　", "person": "Sam", "date": "00:02", "rev": "provider"},
                {"gid": "deleted", "gone": True}, {"gid": 10**30, "message": "📝" * 141}]
        result = self.read(catalog(), content(2, data=body), config=cfg)
        first, removed, long = result["items"]
        self.assertEqual(first["revision"], "08cd6f0c3dc7156c308ef131b1144fedde59c5dbbbcffaab16d75fed20f16f85")
        self.assertEqual(first["title"], "会議📝")
        self.assertTrue(removed["deleted"])
        self.assertEqual(long["id"], str(10**30))
        self.assertEqual(long["title"], "📝" * 140)
        self.assertEqual(result["items"], C._records(body, cfg["capabilities"]["work"]["fields"], None))

    def test_invalid_fields_and_conflicting_duplicates(self):
        for modified in [
            {"gid": "hidden\u200bID"}, {"name": False}, {"gid": 2.3},
            {"name": "字" * 4097}, {"name": {}},
            {"permalink_url": "https://foo:99999/a"},
            {"permalink_url": "https://user@example.org/a"},
            {"permalink_url": "https://foo\x00/a"},
            {"permalink_url": "https://foo/\x90"},
        ]:
            with self.subTest(fields=list(modified)):
                self.error("incomplete", catalog(), content(2, data=[dict(TASK, **modified)]))
        self.error("incomplete", catalog(), content(2, data=[TASK, dict(TASK, name="conflicting edit")]))

    def test_modern_envelope(self):
        self.read(catalog(), content(2, data=[]))
        self.client.assert_called_once_with("tools.example.org", None, timeout=10)
        method, path, raw, headers = self.http.request.call_args.args
        self.assertEqual((method, path), ("POST", "/org/mcp"))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Mcp-Name"], TOOL["name"])
        self.assertEqual(headers["Mcp-Method"], "tools/call")
        self.assertNotIn(TOKEN.encode(), raw)
        meta = json.loads(raw)["params"]["_meta"]
        self.assertEqual(meta["io.modelcontextprotocol/protocolVersion"], headers["MCP-Protocol-Version"])

    def test_legacy_session(self):
        init = ok(2, {"capabilities": {"tools": {}}, "protocolVersion": "2025-06-18"},
                  headers={"Mcp-Session-Id": "ephemeral"})
        self.read(Reply(b"", 400), init, Reply(b"", 202), catalog(4), content(5, data=[]), Reply(b"", 204))
        calls = self.http.request.call_args_list
        self.assertEqual([json.loads(c.args[2])["method"] for c in calls[:-1]],
                         ["tools/list", "initialize", "notifications/initialized", "tools/list", "tools/call"])
        self.assertEqual(calls[3].args[3]["Mcp-Session-Id"], "ephemeral")
        self.assertEqual(calls[4].args[3]["MCP-Protocol-Version"], "2025-06-18")
        self.assertEqual(calls[5].args[0], "DELETE")

    def test_no_replay_of_modern_errors(self):
        self.error("protocol", Reply({"error": {"code": -32020}}, 400))
        self.assertEqual(self.http.request.call_count, 1)

    def test_sse_and_text_json(self):
        event = {"jsonrpc": "2.0", "id": 2, "result": {"content": [
            {"type": "text", "text": json.dumps({"data": [TASK]})}]}}
        chunk = b': heartbeat\n\ndata: {"method":"notifications/progress"}\n\ndata: ' + json.dumps(event).encode() + b'\n\n'
        self.assertEqual(self.read(catalog(), Reply(chunk, headers={"Content-Type": "text/event-stream"}))
                         ["items"][0]["id"], "123")

    def test_scoped_token_without_redirect_or_fallback(self):
        with mock.patch.dict(os.environ, {"DANDORI_MCP_TEAM_TOKEN": TOKEN,
                                         "DANDORI_MCP_TEAM_ENDPOINT": ENDPOINT}):
            for url in (ENDPOINT + "/other", "https://other.example.org/"):
                with self.assertRaises(C.ConnectorError):
                    C.discover(dict(CONFIG, endpoint=url))
            with self.assertRaises(C.ConnectorError):
                C.discover(CONFIG, resolve_token=lambda *args: None)
            self.client.assert_not_called()
            self.http.getresponse.return_value = Reply(b"", 302, headers={"Location": "https://other.example.org"})
            with self.assertRaises(C.ConnectorError):
                C.discover(CONFIG)
            self.assertEqual(self.http.request.call_count, 1)

    def test_secrets_and_invalid_inputs(self):
        invalid = [dict(CONFIG, token=TOKEN), dict(CONFIG, id="../team"), dict(CONFIG, id=[])]
        for url in ("http://example.org", "https://a@b", ENDPOINT + "?token=x", ENDPOINT + "#x",
                    ENDPOINT + "\r\nHost: bad", "https://x:65536", "https://a/../path"):
            invalid.append(dict(CONFIG, endpoint=url))
        for args in ({"accessToken": TOKEN}, {"args": [{"api_key": TOKEN}]},
                     {"path": "/me/other"}, {"url": ENDPOINT}, {"headers": {}},
                     {"script": "something"}, {"filter": float("nan")}):
            config = configured()
            config["capabilities"]["work"]["arguments"] = args
            invalid.append(config)
        for config in invalid:
            with self.assertRaises(C.ConnectorError):
                C.validate(config)
        self.client.assert_not_called()

    def test_discovery_filters_and_pages(self):
        names = ["set_status", "listAndDelete", "create_post", "invoke_get", "read\n", "run_sql"]
        disabled = [dict(TOOL, name=name) for name in names]
        disabled.append(dict(TOOL, name="get_untagged", annotations={}))
        disabled.append(dict(TOOL, name="get_mutable", annotations={"readOnlyHint": True, "destructiveHint": True}))
        self.http.getresponse.side_effect = [ok(1, {"tools": disabled, "nextCursor": "abc"}), catalog(2)]
        tools = C.discover(CONFIG, resolve_token=self.resolve)
        self.assertEqual([t["name"] for t in tools], [TOOL["name"]])
        self.assertEqual(json.loads(self.http.request.call_args.args[2])["params"]["cursor"], "abc")
        self.assertTrue(all(c.args[3]["Mcp-Method"] == "tools/list" for c in self.http.request.call_args_list))

    def test_schema_pin_detects_scope_and_permission_changes(self):
        for changed in (dict(TOOL, description="Different"),
                        dict(TOOL, annotations={"readOnlyHint": False}),
                        dict(TOOL, inputSchema={"type": "object"})):
            self.error("schema", ok(1, {"tools": [changed]}))
        self.assertEqual(self.http.request.call_count, 3)

    def test_reject_missing_required_or_wrong_type(self):
        for args in ({}, {"project": 42}, {"project": "ok", "unreviewed": True}):
            config = configured()
            config["capabilities"]["work"]["arguments"] = args
            self.error("config", catalog(), config=config)
        self.assertEqual(self.http.request.call_count, 3)

    def test_atomic_pagination_and_change_cursor(self):
        cfg = configured()
        cfg["capabilities"]["work"].update(cursor_arg="syncToken", cursor_field="newSyncToken")
        value = self.read(catalog(), content(2, data=[TASK], next_page={"offset": "p2"}),
                          content(3, data=[TASK, dict(TASK, gid="124")], next_page=None,
                                  newSyncToken="now"), cursor="yesterday", config=cfg)
        self.assertEqual([row["id"] for row in value["items"]], ["123", "124"])
        self.assertEqual(value["cursor"], "now")
        args = json.loads(self.http.request.call_args.args[2])["params"]["arguments"]
        self.assertEqual(args, {"syncToken": "yesterday", "offset": "p2", "project": "p1"})
        self.error("incomplete", catalog(), content(2, data=[]), config=cfg)

    def test_never_return_partial_results(self):
        one = {"data": [TASK], "next_page": {"offset": "p2"}}
        self.error("incomplete", catalog(), content(2, **one), content(3, **one))
        self.error("incomplete", catalog(), content(2, **one), content(3, data=[dict(TASK, name="conflict")]))
        for body in ({"data": [], "has_more": True}, {"data": [], "@odata.nextLink": ENDPOINT},
                     {"data": [{"not_id": 1}]}, {"data": [dict(TASK, permalink_url="javascript:x")]},
                     {"data": [], "ok": False}, {"data": "array expected"}, {}, {"data": [], "truncated": True}):
            self.error("incomplete", catalog(), content(2, **body))

    def test_retry_after_and_errors(self):
        for status, code in ((401, "auth"), (403, "permission"), (410, "cursor"), (500, "http")):
            self.error(code, Reply(TOKEN.encode(), status))
        err = self.error("rate_limit", Reply(b"", 429, {"Retry-After": "173"}))
        self.assertEqual(err.retry_after, 173)
        self.error("protocol", catalog(), ok(73, {}))
        self.error("tool", catalog(), ok(2, {"isError": True, "content": [{"text": TOKEN}]}))
        self.error("network", OSError(TOKEN))
        with mock.patch.object(H, "MAX_BYTES", 2048):
            self.error("limit", catalog(), Reply(b"x" * 2049))

    def test_presets(self):
        self.assertEqual({m["capability"] for m in C.PRESETS.values()}, set(C.CAPABILITIES))
        baseline = copy.deepcopy(C.PRESETS)
        for name, preset in C.PRESETS.items():
            binding = C.mapping(name, C._tool(TOOL))
            cfg = C.validate(dict(CONFIG, capabilities={preset["capability"]: binding}))
            self.assertEqual(cfg["capabilities"][preset["capability"]], binding)
        self.assertEqual(C.PRESETS, baseline)


if __name__ == "__main__":
    unittest.main()
