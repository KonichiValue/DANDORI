"""Read-only, version-pinned MCP mappings for DANDORI.

Server trust comes from an exact endpoint approved outside the client profile,
a scoped read-only credential, and the user's reviewed tool mapping. MCP hints
are one extra check, never evidence of trust on their own. Tool arguments are
fixed JSON, with only opaque pagination and delta cursors allowed to vary.
No code or expression supplied by the server is ever evaluated.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from urllib.parse import urlsplit

from connector_http import ConnectorError, MAX_PAGES, Session, decode_json

CAPABILITIES = ("work", "chat", "calendar", "meetings", "reviews", "knowledge")
_FIELDS = {"id", "title", "text", "url", "updated_at", "author", "revision", "status",
           "starts_at", "ends_at", "assignee", "thread_id", "meeting_id", "deleted"}
_ARG = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}")
_PATH = re.compile(r"[A-Za-z0-9_@-]+(?:\.[A-Za-z0-9_@-]+){0,11}")
_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}")
_READ = {"read", "get", "find", "list", "search", "fetch", "history", "replies", "lookup"}
_WRITE = {"add", "create", "delete", "deleteall", "put", "post", "send", "edit", "modify",
          "patch", "write", "update", "install", "execute", "remove", "run",
          "publish", "upload", "set", "grant", "revoke", "mutate", "invoke",
          "sql", "shell", "command", "eval", "action"}
_SECRET = re.compile(r"secret|password|credential|authorization|api[_-]?key|cookie|token|^headers?$", re.I)


# Mappings describe common API-shaped results. They do not grant access or
# assume that every MCP server exposes the same API or even the same fields.
PRESETS = {
    "Asana": {"capability": "work", "items": "data", "page_arg": "offset",
              "next_field": "next_page.offset",
              "fields": {"id": "gid", "title": "name", "url": "permalink_url",
                         "assignee": "assignee.name", "updated_at": "modified_at"}},
    "Jira": {"capability": "work", "items": "issues", "page_arg": "nextPageToken",
             "next_field": "nextPageToken",
             "fields": {"id": "id", "title": "fields.summary", "text": "key",
                        "status": "fields.status.name", "assignee": "fields.assignee.displayName",
                        "updated_at": "fields.updated"}},
    "Slack": {"capability": "chat", "items": "messages", "page_arg": "cursor",
              "next_field": "response_metadata.next_cursor",
              "fields": {"id": "ts", "text": "text", "author": "user",
                         "updated_at": "edited.ts", "thread_id": "thread_ts"}},
    "Teams": {"capability": "chat", "items": "value",
              "fields": {"id": "id", "text": "body.content", "author": "from.user.displayName",
                         "updated_at": "lastModifiedDateTime", "url": "webUrl", "thread_id": "chatId"}},
    "Outlook": {"capability": "calendar", "items": "value",
                "fields": {"id": "id", "title": "subject", "starts_at": "start.dateTime",
                           "ends_at": "end.dateTime", "url": "webLink", "updated_at": "lastModifiedDateTime"}},
    "Google Calendar": {"capability": "calendar", "items": "items", "page_arg": "pageToken",
                        "next_field": "nextPageToken",
                        "fields": {"id": "id", "title": "summary", "starts_at": "start.dateTime",
                                   "ends_at": "end.dateTime", "url": "htmlLink", "updated_at": "updated",
                                   "status": "status"}},
    "Google Drive notes": {"capability": "meetings", "items": "files", "page_arg": "pageToken",
                           "next_field": "nextPageToken",
                           "fields": {"id": "id", "title": "name", "url": "webViewLink",
                                      "updated_at": "modifiedTime"}},
    "Teams transcripts": {"capability": "meetings", "items": "value",
                          "fields": {"id": "id", "title": "createdDateTime",
                                     "meeting_id": "meetingId", "updated_at": "endDateTime"}},
    "GitHub": {"capability": "reviews", "items": "items",
               "fields": {"id": "id", "title": "title", "url": "html_url", "author": "user.login",
                          "updated_at": "updated_at", "status": "state"}},
    "Knowledge": {"capability": "knowledge", "items": "results",
                  "fields": {"id": "id", "title": "title", "text": "snippet", "url": "url"}},
}


def _invalid():
    return ConnectorError("config", "Check the connection ID, HTTPS endpoint and read-only tool mapping.")


def _incomplete():
    return ConnectorError("incomplete", "The provider returned incomplete data. Check the mapping and scope.")


def _json(obj):
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise _invalid() from None


def _read_name(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return False
    words = set(re.split(r"[_.-]", re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower()))
    return name == "notion-query-meeting-notes" or (bool(words & _READ) and not (words & _WRITE))


def _check_args(value, depth=0):
    if depth > 8:
        raise _invalid()
    if isinstance(value, dict):
        for key, child in value.items():
            if (not isinstance(key, str) or not _ARG.fullmatch(key) or _SECRET.search(key)
                    or key.lower() in {"url", "method", "command", "sql", "body", "script"}):
                raise _invalid()
            # Generic HTTP fetch tools may only read known, relative user resources.
            if key.lower() == "path" and (not isinstance(child, str) or not re.fullmatch(
                    r"/me/(?:chats/[\w:@.-]+/messages|calendarView|events|messages)", child)):
                raise _invalid()
            _check_args(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _check_args(child, depth + 1)
    elif isinstance(value, str):
        if re.search(r"(?:https?://|bearer\s+)", value, re.I):
            raise _invalid()
    elif value is not None and type(value) not in (int, float, bool):
        raise _invalid()


def _check_mapping(binding):
    if (not isinstance(binding, dict)
            or set(binding) - {"tool", "arguments", "schema_hash", "fields", "items",
                               "page_arg", "next_field", "cursor_arg", "cursor_field"}
            or not _read_name(binding.get("tool"))
            or not isinstance(binding.get("schema_hash"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", binding["schema_hash"])):
        raise _invalid()
    fields = binding.get("fields")
    if (not isinstance(fields, dict) or set(fields) - _FIELDS or "id" not in fields
            or not {"title", "text"}.intersection(fields)):
        raise _invalid()
    paths = list(fields.values())
    if binding.get("items") != "":
        paths.append(binding.get("items"))
    arguments = binding.get("arguments", {})
    if not isinstance(arguments, dict) or len(_json(arguments)) > 8192:
        raise _invalid()
    _check_args(arguments)
    if binding["tool"].lower() == "fetch" and "path" not in arguments:
        raise _invalid()
    reserved = set(arguments)
    for arg, field in (("page_arg", "next_field"), ("cursor_arg", "cursor_field")):
        if arg in binding or field in binding:
            name = binding.get(arg)
            if (not isinstance(name, str) or not _ARG.fullmatch(name) or name in reserved
                    or not re.search("page|cursor|offset|token|since|after|delta", name, re.I)
                    or re.search("auth|secret|password|bearer|access|refresh", name, re.I)):
                raise _invalid()
            reserved.add(name)
            paths.append(binding.get(field))
    if any(not isinstance(p, str) or len(p) > 160 or not _PATH.fullmatch(p) for p in paths):
        raise _invalid()


def mapping(preset, tool, arguments=None):
    """Create a suggested binding from a tool selected during discovery."""
    if not isinstance(preset, str) or preset not in PRESETS or not isinstance(tool, dict):
        raise _invalid()
    binding = copy.deepcopy(PRESETS[preset])
    del binding["capability"]
    binding.update(tool=tool.get("name"), schema_hash=tool.get("schema_hash"),
                   arguments={} if arguments is None else arguments)
    _check_mapping(binding)
    return binding


def validate(config):
    """Validate untrusted settings without contacting the server or reading a secret."""
    if (not isinstance(config, dict) or set(config) - {"id", "endpoint", "capabilities"}
            or not isinstance(config.get("id"), str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", config["id"])):
        raise _invalid()
    endpoint = config.get("endpoint")
    if (not isinstance(endpoint, str) or len(endpoint) > 1024 or not re.fullmatch(
            r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9._~/-]*)?", endpoint)):
        raise _invalid()
    try:
        url = urlsplit(endpoint)
        if url.port == 0 or not url.hostname or any(p in (".", "..") for p in url.path.split("/")):
            raise ValueError
    except ValueError:
        raise _invalid() from None
    capabilities = config.get("capabilities", {})
    if not isinstance(capabilities, dict) or set(capabilities) - set(CAPABILITIES):
        raise _invalid()
    for binding in capabilities.values():
        _check_mapping(binding)
    return {"id": config["id"], "endpoint": endpoint, "capabilities": copy.deepcopy(capabilities)}


def _tool(definition):
    if not isinstance(definition, dict) or not _read_name(definition.get("name")):
        return None
    hints = definition.get("annotations")
    schema = definition.get("inputSchema")
    if (not isinstance(hints, dict) or hints.get("readOnlyHint") is not True
            or hints.get("destructiveHint") is True or not isinstance(schema, dict)
            or schema.get("type") != "object" or not isinstance(schema.get("properties", {}), dict)
            or b'"x-mcp-header"' in _json(schema)):
        return None
    return _pin(definition)


def _pin(definition):
    # Keep the original canonical serialization so approved pins and numeric
    # defaults in older profiles remain valid across upgrades.
    schema = definition["inputSchema"]
    pinned = {key: definition.get(key) for key in ("name", "description", "inputSchema",
                                                    "outputSchema", "annotations")}
    return {"name": definition["name"], "schema_hash": hashlib.sha256(_json(pinned)).hexdigest(),
            "inputSchema": schema, "outputSchema": definition.get("outputSchema")}


def _cursor(value):
    if value is None or value == "":
        return None
    if (not isinstance(value, str) or len(value) > 8192 or not value.isprintable()
            or re.search(r"https?://", value, re.I)):
        raise _incomplete()
    return value


def _tool_metadata(definition):
    name = definition["name"]
    hints = definition.get("annotations")
    schema = definition.get("inputSchema")
    if not isinstance(hints, dict) or not isinstance(schema, dict):
        return None
    return {"name": name if len(name) <= 128 and name.isascii() else "",
            "read_only": hints.get("readOnlyHint") is True,
            "destructive": hints.get("destructiveHint") is True,
            "object": schema.get("type") == "object",
            "properties": isinstance(schema.get("properties", {}), dict),
            "header": b'"x-mcp-header"' in _json(schema)}


def _catalog(session, selected=None):
    """Scan every name for conflicts. On sync only pin the selected tool."""
    tools = []
    names = set()
    pages = set()
    page = None
    for _ in range(MAX_PAGES):
        result = session.request("tools/list", {"cursor": page} if page else {})
        if not isinstance(result.get("tools"), list):
            raise _incomplete()
        for definition in result["tools"]:
            if not isinstance(definition, dict) or not isinstance(definition.get("name"), str):
                raise _incomplete()
            name = definition["name"]
            if name in names or len(names) >= 1000:
                raise _incomplete()
            names.add(name)
        definitions = result["tools"]
        if selected is not None:
            definitions = [d for d in definitions if d["name"] == selected]
        if definitions and getattr(session, "protocol", None) is not None:
            enabled = session.policy("catalog", tools=[_tool_metadata(d) for d in definitions])
            if (not isinstance(enabled, list) or len(enabled) != len(definitions)
                    or any(type(v) is not bool for v in enabled)):
                raise _incomplete()
            tools.extend(_pin(d) for d, allowed in zip(definitions, enabled) if allowed)
        else:
            tools.extend(filter(None, map(_tool, definitions)))
        page = _cursor(result.get("nextCursor"))
        if not page:
            return tools
        if page in pages:
            break
        pages.add(page)
    raise _incomplete()


def discover(config, *, resolve_token=None, protocol=None):
    """List eligible read tools. Do not invoke any tool during discovery."""
    with Session(validate(config), resolve_token, protocol=protocol) as session:
        return _catalog(session)


def _field(row, path):
    if path == "":
        return row
    if isinstance(row, dict) and path in row:
        return row[path]
    for key in path.split("."):
        if not isinstance(row, dict) or key not in row:
            return None
        row = row[key]
    return row


def _mapped(row, fields):
    """Project only the reviewed fields. Never forward raw provider responses."""
    if not isinstance(row, dict):
        raise _incomplete()
    item = {}
    for name, path in fields.items():
        value = _field(row, path)
        if value is None:
            continue
        if name == "deleted":
            if type(value) is not bool:
                raise _incomplete()
        elif type(value) is int:
            # Provider IDs can exceed JSON's portable numeric range.
            value = str(value)
        elif not isinstance(value, str):
            raise _incomplete()
        item[name] = value
    return item


def _validate_link(value):
    if not value:
        return
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.port == 0 or any(c.isspace() or ord(c) < 32 or 127 <= ord(c) < 160 for c in value)
                or "\\" in value):
            raise ValueError
    except (ValueError, TypeError):
        raise _incomplete() from None


def _local_record(item):
    """Compatibility path for a source installation without the desktop worker."""
    for name, value in item.items():
        if name == "deleted":
            continue
        value = value.strip()
        if len(value) > {"id": 512, "text": 100000}.get(name, 4096):
            raise _incomplete()
        item[name] = value
    if (not item.get("id") or not (item.get("title") or item.get("text") or item.get("deleted"))):
        raise _incomplete()
    # Same provider timestamp can cover multiple edits. Digest all mapped fields.
    try:
        item["revision"] = hashlib.sha256(_json(item)).hexdigest()
    except ConnectorError:
        raise _incomplete() from None
    if not item.get("title"):
        item["title"] = item.get("text", "")[:140]
    return item


def _records(rows, fields, normalize):
    mapped = [_mapped(row, fields) for row in rows]
    if normalize is None:
        items = [_local_record(item) for item in mapped]
    else:
        # One pure command per page. A worker error never causes a second
        # network read, a fallback to a different validator or a partial commit.
        try:
            patches = normalize(mapped)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            raise _incomplete() from None
        if not isinstance(patches, list) or len(patches) != len(mapped):
            raise _incomplete()
        items = []
        for row, patch in zip(mapped, patches):
            # Keep long, already-verified text on this side of the pipe.
            if (not isinstance(patch, dict) or "revision" not in patch
                    or not patch.keys() <= _FIELDS):
                raise _incomplete()
            items.append(row | patch)
    for record in items:
        if (not isinstance(record.get("id"), str) or not record["id"].isprintable()
                or not record["id"] or not isinstance(record.get("title"), str)
                or not isinstance(record.get("revision"), str)
                or not re.fullmatch("[0-9a-f]{64}", record["revision"])):
            raise _incomplete()
        _validate_link(record.get("url"))
    return items


def _payload(result):
    if result.get("isError") or result.get("is_error"):
        raise ConnectorError("tool", "The provider declined the read. Check permissions and scope.")
    if "structuredContent" in result:
        return result["structuredContent"]
    content = result.get("content")
    if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
            or content[0].get("type") != "text" or not isinstance(content[0].get("text"), str)):
        raise _incomplete()
    try:
        return decode_json(content[0]["text"])
    except (ValueError, RecursionError):
        raise _incomplete() from None


def _check_input(schema, args, session=None):
    required = schema.get("required", [])
    props = schema.get("properties", {})
    if not isinstance(required, list) or any(not isinstance(k, str) for k in required):
        raise _invalid()
    kinds = {str: "string", bool: "boolean", int: "integer", float: "number", list: "array",
             dict: "object", type(None): "null"}
    if getattr(session, "protocol", None) is not None:
        # The worker checks types and required keys, never copies of user
        # choices, schema defaults, enum values or opaque provider cursors.
        metadata = {}
        for name, value in args.items():
            prop = props.get(name)
            if not isinstance(prop, dict):
                metadata[name] = {"declared": False}
                continue
            choices = prop.get("enum")
            kind = prop.get("type")
            expected = kind if kind in kinds.values() else "unknown"
            metadata[name] = {"declared": True, "actual": kinds[type(value)],
                              "expected": expected if isinstance(kind, str) else None,
                              "allowed": "enum" not in prop or (isinstance(choices, list) and value in choices)}
        # Unknown required names are represented as a single missing key.
        keys = list(dict.fromkeys(key if key in args else None for key in required))
        if session.policy("input", required=keys, args=metadata) is not True:
            raise _invalid()
        return
    if any(k not in args for k in required) or args.keys() - props.keys():
        raise _invalid()
    for name, value in args.items():
        prop = props[name]
        if not isinstance(prop, dict):
            raise _invalid()
        kind = prop.get("type")
        if isinstance(kind, str) and kinds[type(value)] != kind and not (type(value) is int and kind == "number"):
            raise _invalid()
        if "enum" in prop and (not isinstance(prop["enum"], list) or value not in prop["enum"]):
            raise _invalid()


def _page(session, binding, body, seen):
    rows = _field(body, binding["items"])
    if not isinstance(rows, list):
        raise _incomplete()
    page = _cursor(_field(body, binding["next_field"])) if "next_field" in binding else None
    delta = "cursor_field" in binding
    token = _cursor(_field(body, binding["cursor_field"])) if not page and delta else None
    flags = body if isinstance(body, dict) else {}
    more = any(_field(flags, k) for k in (
        "nextPageToken", "nextCursor", "@odata.nextLink", "next_page",
        "response_metadata.next_cursor", "has_more", "next_cursor", "hasMore"))
    if session.protocol is not None:
        if session.policy("page", rows=len(rows), seen=seen, page=bool(page), delta=delta,
                          checkpoint=bool(token), more=more, last=flags.get("isLast") is not False,
                          error=bool(flags.get("error")), ok=flags.get("ok") is not False,
                          truncated=bool(flags.get("truncated")),
                          partial=bool(flags.get("incomplete_results"))) is not True:
            raise _incomplete()
    elif (len(rows) + seen > 5000 or flags.get("error") or flags.get("ok") is False
          or flags.get("truncated") or flags.get("incomplete_results")
          or not page and (more or flags.get("isLast") is False or delta and not token)):
        raise _incomplete()
    return rows, page, token


def fetch(config, capability, cursor=None, *, resolve_token=None, normalize=None, protocol=None):
    """Read a complete scoped snapshot or delta, with no partial checkpoint on error.

    A cursor is a provider change token, never the next page of a scan. No
    missing row should be inferred as a deletion without an explicit tombstone.
    """
    cfg = validate(config)
    if not isinstance(capability, str) or capability not in cfg["capabilities"]:
        raise _invalid()
    binding = cfg["capabilities"][capability]
    fixed = binding.get("arguments", {}).copy()
    if cursor is not None:
        if not _cursor(cursor) or "cursor_arg" not in binding:
            raise _invalid()
        fixed[binding["cursor_arg"]] = cursor
    with Session(cfg, resolve_token, protocol=protocol) as session:
        tool = next(iter(_catalog(session, binding["tool"])), None)
        if not tool or tool["schema_hash"] != binding["schema_hash"]:
            raise ConnectorError("schema", "This read tool changed or is unavailable. Review it in Settings.")
        records = {}
        pages = set()
        page = None
        for _ in range(MAX_PAGES):
            args = fixed.copy()
            if page:
                args[binding["page_arg"]] = page
            _check_input(tool["inputSchema"], args, session)
            body = _payload(session.request("tools/call", {"name": tool["name"], "arguments": args}))
            rows, page, token = _page(session, binding, body, len(records))
            for record in _records(rows, binding["fields"], normalize):
                if records.get(record["id"], record) != record:
                    raise _incomplete()
                records[record["id"]] = record
            if not page:
                return {"items": list(records.values()), "cursor": token, "complete": True}
            if page in pages:
                break
            pages.add(page)
    raise _incomplete()
