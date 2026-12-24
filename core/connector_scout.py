"""Optional direct transport for the existing CDL scout and calendar reads.

DANDORI_SCOUT_MCP is admin-provisioned JSON. Its workspace is the resolved
absolute client directory. Its servers map asana, slack, google and notion to
{id, endpoint, tools: {server_local_name: reviewed_schema_hash}}. These are
the hashes returned by connectors.discover. Credentials stay outside the policy.
When enabled, every query must match a reviewed source, tool and input schema.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re

import connectors as C
from connector_http import ConnectorError, MAX_PAGES, Session
import settings

_ALLOWED = {
    "asana": {"get_task", "search_tasks"},
    "slack": {"slack_read_thread", "slack_read_channel", "slack_read_canvas",
              "slack_search_public_and_private"},
    "google": {"gmail_search_messages", "calendar_search_events"},
    "notion": {"notion-query-meeting-notes"},
}
_CALENDAR = "calendar_search_events"


def _policy_error():
    return ConnectorError("config", "Review the direct scout workspace, tools and connection policy.")


def policy():
    raw = os.getenv("DANDORI_SCOUT_MCP")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if (not isinstance(data, dict) or set(data) != {"workspace", "servers"}
                or not isinstance(data["workspace"], str)
                or not Path(data["workspace"]).is_absolute()):
            raise _policy_error()
        if Path(data["workspace"]).resolve() != settings.CLIENT_DIR.resolve():
            return {}  # an approved account must never cross workspaces
        servers = data["servers"]
        if not isinstance(servers, dict) or not servers or set(servers) - set(_ALLOWED):
            raise _policy_error()
        for name, server in servers.items():
            if not isinstance(server, dict) or set(server) != {"id", "endpoint", "tools"}:
                raise _policy_error()
            C.validate({"id": server["id"], "endpoint": server["endpoint"]})
            tools = server["tools"]
            if (not isinstance(tools, dict) or not tools or set(tools) - _ALLOWED[name]
                    or any(not isinstance(pin, str) or not re.fullmatch("[0-9a-f]{64}", pin)
                           for pin in tools.values())):
                raise _policy_error()
        return servers
    except (ValueError, OSError, RecursionError):
        raise _policy_error() from None


def calendar_enabled(servers):
    return _CALENDAR in servers.get("google", {}).get("tools", {})


def scout_enabled(servers):
    return any(set(s["tools"]) - {_CALENDAR} for s in servers.values())


def _session(server, timeout):
    # Imported lazily so disabled deployments have no dependency on desktop
    # credential state, and sign-in follows the same path as Settings.
    from workspace_app import resolve_token

    return Session(server, resolve_token, timeout=timeout)


def _review(session, server, calls):
    tools = {t["name"]: t for t in C._catalog(session)}
    for name, args in calls:
        if name not in tools or tools[name]["schema_hash"] != server["tools"].get(name):
            raise ConnectorError("schema", "A direct scout tool changed. Review the approved mapping.")
        C._check_args(args)
        C._check_input(tools[name]["inputSchema"], args)
    return tools


def _call(session, name, args):
    result = session.request("tools/call", {"name": name, "arguments": args})
    if result.get("isError") or result.get("is_error"):
        raise C._incomplete()
    if "structuredContent" in result:
        return C._json(result["structuredContent"]).decode("utf-8")
    content = result.get("content")
    if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
            or content[0].get("type") != "text" or not isinstance(content[0].get("text"), str)):
        raise C._incomplete()
    return content[0]["text"]


def _group(server, calls, timeout):
    reads = []
    with _session(server, timeout) as session:
        _review(session, server, [(name, query["args"]) for _, name, query in calls])
        for index, name, query in calls:
            raw = _call(session, name, query["args"])
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                obj = None
            if isinstance(obj, dict) and any(obj.get(k) for k in (
                    "nextCursor", "next_page", "next_cursor", "has_more", "truncated",
                    "nextPageToken", "next_page_token", "@odata.nextLink")):
                raise C._incomplete()
            if name == "slack_read_thread" and query["args"].get("oldest"):
                import compact
                oldest = query["args"]["oldest"]
                if isinstance(obj, dict) and isinstance(obj.get("messages"), str):
                    obj["messages"] = compact.trim_slack_thread(obj["messages"], oldest)
                    raw = C._json(obj).decode("utf-8")
                elif obj is None:
                    raw = compact.trim_slack_thread(raw, oldest)
            if name == "search_tasks":
                if not isinstance(obj, dict) or not isinstance(obj.get("data"), list):
                    raise C._incomplete()
                for row in obj["data"]:
                    if not isinstance(row, dict) or not row.get("gid") or not row.get("modified_at"):
                        raise C._incomplete()
            reads.append((index, raw))
    return reads


def dispatch(servers, queries, timeout):
    """One shared session per provider. No credential or body crosses provider boundaries."""
    groups = {}
    for i, query in enumerate(queries):
        parts = query["tool"].split("__")
        if (len(parts) != 3 or parts[0] != "mcp" or parts[1] not in servers
                or parts[2] == _CALENDAR or parts[2] not in servers[parts[1]]["tools"]):
            raise _policy_error()
        groups.setdefault(parts[1], []).append((i, parts[2], query))
    if not groups or len(queries) > 500:
        raise _policy_error()
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        futures = [pool.submit(_group, servers[key], group, timeout) for key, group in groups.items()]
        received = {i: text for future in futures for i, text in future.result()}
    return [(query, received[i]) for i, query in enumerate(queries)]


def calendar(servers, expected, timeout):
    """Retrieve a full primary-calendar window. Never interpret a result as a local filename."""
    server = servers["google"]
    args = dict(expected, page_size=250)
    tokens = set()
    rows = []
    with _session(server, timeout) as session:
        tools = _review(session, server, [(_CALENDAR, args)])
        for _ in range(MAX_PAGES):
            C._check_input(tools[_CALENDAR]["inputSchema"], args)
            try:
                data = json.loads(_call(session, _CALENDAR, args))
            except ConnectorError:
                raise
            except (ValueError, RecursionError):
                raise C._incomplete() from None
            if (not isinstance(data, dict) or data.get("error") or data.get("isError")
                    or not isinstance(data.get("items"), list) or data.get("truncated")):
                raise C._incomplete()
            for event in data["items"]:
                if (not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]
                        or (event.get("status") != "cancelled" and not isinstance(event.get("start"), str))):
                    raise C._incomplete()
                for key in ("attendees", "attachments"):
                    entries = event.get(key) or []
                    if not isinstance(entries, list) or any(not isinstance(v, dict) for v in entries):
                        raise C._incomplete()
                rows.append(event)
            token = C._cursor(data.get("next_page_token") or data.get("nextPageToken"))
            if not token:
                if data.get("has_more") or data.get("nextCursor"):
                    raise C._incomplete()
                return rows
            if token in tokens:
                raise C._incomplete()
            tokens.add(token)
            args = dict(args, page_token=token)
    raise C._incomplete()
