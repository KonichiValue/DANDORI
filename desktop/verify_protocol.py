"""Offline acceptance tests for native MCP policy, using only synthetic replies."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "tests")]
import connectors_test as fixtures
import connector_http as transport
import connectors


class Protocol(fixtures.Connections):
    def setUp(self):
        super().setUp()
        self.operations = []

        def policy(**control):
            self.operations.append(control)
            return self.native.protocol(**control)

        def session(*args, **kwargs):
            kwargs["protocol"] = kwargs.get("protocol") or policy
            return transport.Session(*args, **kwargs)

        patched = patch.object(connectors, "Session", session)
        patched.start()
        self.addCleanup(patched.stop)

    def test_native_control_boundary(self):
        cfg = fixtures.configured()
        cfg["capabilities"]["work"]["arguments"]["project"] = "project-private"
        rows = [dict(fixtures.TASK, name="record-private", internal="unapproved-private")]
        self.read(fixtures.catalog(), fixtures.content(2, data=rows, next_page={"offset":"cursor-private"}),
                  fixtures.content(3, data=[]), config=cfg)
        self.assertEqual({c["kind"] for c in self.operations}, {"input", "catalog", "page", "envelope", "http"})
        wire = json.dumps(self.operations)
        for private in ("project-private", "record-private", "unapproved-private", "cursor-private",
                        fixtures.ENDPOINT, fixtures.TOKEN, fixtures.TOOL["description"]):
            self.assertNotIn(private, wire)

    def test_sync_only_pins_selected_tool_but_scans_for_conflicts(self):
        catalog = [dict(fixtures.TOOL, name="read_other_" + str(i)) for i in range(300)]
        listing = dict(tools=catalog + [fixtures.TOOL], nextCursor="p2")
        self.error("incomplete", fixtures.ok(1, listing), fixtures.catalog(2))
        checked = [tool for op in self.operations if op["kind"] == "catalog" for tool in op["tools"]]
        self.assertEqual([t["name"] for t in checked], [fixtures.TOOL["name"]])
        self.assertEqual(self.http.request.call_count, 2)

    def test_worker_unavailable_does_not_replay(self):
        with patch.object(self.native, "protocol", side_effect=OSError(fixtures.TOKEN)):
            self.error("protocol", fixtures.catalog())
        self.assertEqual(self.http.request.call_count, 1)

    def test_handshake_fails_closed(self):
        for init in ({"protocolVersion": "1999-01-01", "capabilities": {}},
                     {"protocolVersion": "2025-06-18", "capabilities": []}):
            self.error("protocol", fixtures.Reply(b"", 400), fixtures.ok(2, init))
        self.assertEqual(self.http.request.call_count, 4)

    def test_no_ambiguous_or_unrelated_stream_results(self):
        for raw in (b'{"jsonrpc":"2.0","id":1,"id":1,"result":{"tools":[]}}',
                    b'{"jsonrpc":"2.0","id":true,"result":{"tools":[]}}',
                    b'{"jsonrpc":"2.0","id":1,"result":{"tools":[],"tools":[]}}',
                    b'{"jsonrpc":"2.0","id":1,"result":{"tools":[],"x":NaN}}'):
            self.error("protocol", fixtures.Reply(raw))
        sse = {"Content-Type":"text/event-stream"}
        self.error("protocol", fixtures.Reply(
            b'data: {"jsonrpc":"2.0","id":99,"result":{"tools":[]}}\n\n', headers=sse))
        self.error("limit", fixtures.Reply(
            b'data: {"method":"notifications/progress"}\n\n' * 257, headers=sse))

    def test_event_socket_retired_before_next_request(self):
        stream = b'data: ' + fixtures.catalog().getvalue() + b'\n\n'
        self.read(fixtures.Reply(stream, headers={"Content-Type":"text/event-stream"}),
                  fixtures.content(2, data=[]))
        sequence = [call[0] for call in self.http.method_calls]
        self.assertLess(sequence.index("close"), sequence.index("request", sequence.index("request") + 1))

    def test_stream_stops_at_first_result(self):
        stream = (b': ping\r\n\r\n' + b'data: {"jsonrpc":"2.0",\r\n'
                  + b'data: "id":2,"result":{"structuredContent":{"data":[]}}}\r\n\r\n'
                  + b'data: unread\r\n\r\n')
        answer = self.read(fixtures.catalog(), fixtures.Reply(
            stream, headers={"Content-Type":"text/event-stream; charset=UTF-8"}))
        self.assertEqual(answer, {"items":[], "cursor":None, "complete":True})

    def test_unreviewed_tool_and_enum_blocked(self):
        raw = dict(fixtures.TOOL, inputSchema={"type":"object", "x-mcp-header":"unreviewed"})
        self.error("schema", fixtures.ok(1, {"tools":[raw]}))
        tool = dict(fixtures.TOOL, inputSchema={"type":"object",
                    "properties":{"project":{"type":"string","enum":["other"]}}})
        cfg = fixtures.configured()
        cfg["capabilities"]["work"]["schema_hash"] = connectors._tool(tool)["schema_hash"]
        self.error("config", fixtures.ok(1, {"tools":[tool]}), config=cfg)
        self.assertEqual(self.http.request.call_count, 2)


if __name__ == "__main__":
    binary = Path(sys.argv.pop(1))
    if sys.platform == "win32" and not binary.suffix:
        binary = binary.with_suffix(".exe")
    sys._dandori_store = binary.resolve(strict=True)
    unittest.main()
