"""Bounded Streamable HTTP transport for the read-only connector adapter.

An endpoint must be explicitly paired with its token by the native credential
store or the process owner. Never follow redirects, read proxy settings, import
credentials from other clients, accept arbitrary headers, or echo remote errors.
"""
from __future__ import annotations

import base64
import email.utils
import io
import http.client
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
CLIENT = {"name": "dandori-read", "version": "1.0"}
MAX_BYTES = 4 * 1024 * 1024
MAX_SECONDS = 45
MAX_PAGES = 20


class ConnectorError(ValueError):
    """A user-safe failure. No exception contains server content or credentials."""

    def __init__(self, code: str, message: str, retry_after: int = 0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _protocol():
    return ConnectorError("protocol", "The connection returned an unsupported response.")


def _limit():
    return ConnectorError("limit", "The read exceeded a safety limit. Narrow its scope.")


def _retry_after(value):
    try:
        if value.isdigit():
            return max(min(int(value), 31536000), 1)
        return max(int(email.utils.parsedate_to_datetime(value).timestamp() - time.time()) + 1, 1)
    except (ValueError, OverflowError, TypeError, OSError):
        return 60


def _token(config, resolve_token):
    key = config["id"]
    endpoint = config["endpoint"]
    if resolve_token is not None:
        try:
            token = resolve_token(key, endpoint)
        except ConnectorError:
            raise
        except Exception:
            raise ConnectorError("auth", "Unlock credentials and reconnect this account.") from None
    else:
        prefix = "DANDORI_MCP_" + key.upper()
        token = os.getenv(prefix + "_TOKEN") if os.getenv(prefix + "_ENDPOINT") == endpoint else None
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~+/=-]{1,16384}", token):
        raise ConnectorError("auth", "Sign in to this approved connection before reading it.")
    return token


def _object(pairs):
    # A duplicate id, result or pagination flag must not override the first.
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError
        value[key] = item
    return value


def _invalid_number(_value):
    raise ValueError


def _decimal(raw):
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError
    return number


def decode_json(raw):
    return json.loads(raw, object_pairs_hook=_object, parse_float=_decimal, parse_constant=_invalid_number)


def _parse(raw):
    try:
        result = decode_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _protocol() from None
    if not isinstance(result, dict):
        raise _protocol()
    return result


class _OldServer(Exception):
    pass


def _native_binary():
    return getattr(sys, "_dandori_store", None)


def _network():
    return ConnectorError("network", "Could not reach the approved connection securely.")


def _expired():
    return ConnectorError("timeout", "The connection took too long to respond.")


class _NativeReply(io.BytesIO):
    def __init__(self, data):
        super().__init__(base64.b64decode(data["body"], validate=True))
        self.status = data["status"]
        self.headers = {"Content-Type": data["media"], "Retry-After": data["retry_after"]}
        # The actual legacy session token never leaves the HTTPS helper.
        if data["session"]:
            self.headers["Mcp-Session-Id"] = "active"

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class _Native:
    """Private, deadline-bounded pipe for a single approved HTTPS read pass."""

    def __init__(self, binary, endpoint, token, deadline):
        binary = Path(binary)
        if not binary.is_absolute() or binary.is_symlink() or not binary.is_file():
            raise _network()
        self.deadline = deadline
        if self.deadline <= time.monotonic():
            raise _expired()
        env = {k: v for k, v in os.environ.items() if k.upper() in {"WINDIR", "SYSTEMROOT"}}
        try:
            self.child = subprocess.Popen([str(binary), "--transport"], cwd=binary.parent, env=env,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise _network() from None
        self.guard = threading.Timer(max(0, deadline-time.monotonic()), self.child.kill)
        self.guard.daemon = True
        try:
            self.guard.start()
            self.send({"endpoint": endpoint, "token": token})
        except BaseException:
            self.close()
            raise

    def send(self, message):
        data = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) > 1024 * 1024:
            raise _limit()
        try:
            self.child.stdin.write(data)
            self.child.stdin.flush()
        except OSError:
            raise _network() from None

    def exchange(self, version, body=None):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise _expired()
        self.send({"version":version, "body":body, "release":body is None, "timeout_ms":remaining})
        try:
            line = self.child.stdout.readline(6 * 1024 * 1024)
            if not line:
                code = self.child.wait(timeout=1)
                if code == 2 or self.deadline <= time.monotonic():
                    raise _expired()
                if code == 3:
                    raise _limit()
                if code == 4:
                    raise _protocol()
                raise _network()
            if not line.endswith(b"\n"):
                raise _limit()
            data = decode_json(line)
            if not (data is None and body is None):
                return _NativeReply(data)
        except ConnectorError:
            raise
        except (OSError, subprocess.TimeoutExpired, KeyError, TypeError, ValueError, RecursionError):
            raise _network() from None

    def close(self):
        self.guard.cancel()
        try:
            self.child.stdin.close()
        except OSError:
            pass
        self.child.stdout.close()
        try:
            self.child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()


class Session:
    """One bounded read pass. The transport never handles tools from a model."""

    def __init__(self, config, resolve_token=None, *, timeout=MAX_SECONDS, protocol=None):
        self.protocol = protocol
        self._token = _token(config, resolve_token)
        self.url = urlsplit(config["endpoint"])
        self.version = MODERN
        self._session = ""
        self._seq = 0
        self._remaining = 4 * MAX_BYTES
        self._deadline = time.monotonic() + min(MAX_SECONDS, timeout)
        binary = _native_binary()
        self._native = None
        self._http = None
        if binary is None:
            self._http = http.client.HTTPSConnection(self.url.hostname, self.url.port, timeout=10)
        else:
            self._native = _Native(binary, config["endpoint"], self._token, self._deadline)
            self._token = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        # Release legacy sessions only, never DELETE an arbitrary source URL.
        try:
            if self._session:
                self._timeout()
                if self._native:
                    self._native.exchange(self.version)
                else:
                    self._http.request("DELETE", self.url.path or "/", headers=self._headers())
                    self._http.getresponse().close()
        except (OSError, http.client.HTTPException, ConnectorError):
            pass
        finally:
            (self._native or self._http).close()

    def _timeout(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise _expired()
        if self._native:
            return
        self._http.timeout = min(10, left)
        if self._http.sock:
            self._http.sock.settimeout(self._http.timeout)

    def _headers(self):
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": self.version}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        return headers

    def policy(self, kind, **control):
        # Never fall back or replay a read when the native worker fails.
        try:
            return self.protocol(kind=kind, **control)
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            raise _protocol() from None

    def _status(self, method, status, media):
        if self.protocol is not None:
            return self.policy("http", method=method, seq=self._seq, status=status,
                               media=media if media in ("application/json", "text/event-stream") else "")
        if status in (401, 403):
            return "auth" if status == 401 else "permission"
        if status in (429, 503):
            return "rate_limit"
        if status in (410, 412):
            return "cursor"
        if method == "tools/list" and self._seq == 1 and status == 400:
            return "probe"
        if method == "notifications/initialized":
            return "accepted" if status == 202 else "http"
        if status != 200:
            return "http"
        return {"application/json":"json", "text/event-stream":"sse"}.get(media, "protocol")

    def _reply(self, reply, method, stream):
        # Keep header values, response bodies and session identifiers in this
        # process. Only bounded protocol metadata is needed to validate a reply.
        identifier = reply.get("id")
        result = reply.get("result")
        number = identifier if type(identifier) is int and 0 < identifier <= 2**53 else None
        if stream and "id" not in reply and ("result" in reply or not isinstance(reply.get("method"), str)):
            raise _protocol()
        if self.protocol is not None:
            info = {}
            if method == "initialize" and isinstance(result, dict):
                version = result.get("protocolVersion")
                info.update(capabilities=isinstance(result.get("capabilities"), dict),
                            negotiated=version if isinstance(version, str) and re.fullmatch(
                                r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version) else None)
            action = self.policy("envelope", seq=self._seq, id=number, method=method, sse=stream,
                                 version="2.0" if reply.get("jsonrpc") == "2.0" else None,
                                 has_id="id" in reply, has_error="error" in reply,
                                 has_method="method" in reply, result=isinstance(result, dict), **info)
            if action == "progress" and stream:
                return None
            if action != "result":
                raise _protocol()
        elif stream and "id" not in reply and "method" in reply and "error" not in reply and "result" not in reply:
            return None
        elif (reply.get("jsonrpc") != "2.0" or number != self._seq or "error" in reply
              or "method" in reply or not isinstance(result, dict)
              or (method == "initialize" and (result.get("protocolVersion") not in LEGACY
                  or not isinstance(result.get("capabilities"), dict)))):
            raise _protocol()
        return result

    def _read(self, response, method=None, stream=False):
        # Don't wait for SSE to disconnect after the final result has arrived.
        data = bytearray()
        size = 0
        progress = 0
        while True:
            self._timeout()
            line = (response.readline(MAX_BYTES + 1 - size) if stream else
                    response.read1(min(MAX_BYTES + 1 - size, 65536)))
            size += len(line)
            self._remaining -= len(line)
            if size > MAX_BYTES or self._remaining < 0:
                raise _limit()
            if not stream:
                if not line:
                    return self._reply(_parse(data), method, False) if method else bytes(data)
                data.extend(line)
            elif not line:
                raise _protocol()
            elif line.startswith(b"data:"):
                data.extend(line[5:])
            elif data and not line.strip():
                result = self._reply(_parse(data), method, True)
                if result is not None:
                    # An SSE response may continue forever. Never reuse a
                    # socket whose next bytes belong to the previous request.
                    if self._http:
                        self._http.close()
                    return result
                progress += 1
                if progress > 256:
                    raise _limit()
                data.clear()

    def _post(self, method, params):
        self._seq += 1
        if self.version == MODERN:
            params = dict(params, _meta={
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientInfo": CLIENT,
                "io.modelcontextprotocol/clientCapabilities": {},
            })
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        notification = method == "notifications/initialized"
        if not notification:
            message["id"] = self._seq
        self._timeout()
        if self._native:
            result = self._native.exchange(self.version, json.dumps(message, separators=(",", ":")))
        else:
            headers = self._headers()
            if self.version == MODERN:
                headers["Mcp-Method"] = method
                if method == "tools/call":
                    headers["Mcp-Name"] = params["name"]
            self._http.request("POST", self.url.path or "/", json.dumps(message).encode(), headers)
            result = self._http.getresponse()
        with result as response:
            media = response.getheader("Content-Type", "").split(";")[0].strip().lower()
            action = self._status(method, response.status, media)
            if action in ("auth", "permission"):
                raise ConnectorError(action, "Check this account’s sign-in and read permissions.")
            if action == "rate_limit":
                raise ConnectorError("rate_limit", "The provider asked us to retry later.",
                                     _retry_after(response.getheader("Retry-After", "")))
            if action == "cursor":
                raise ConnectorError("cursor", "This source needs a new checkpoint.")
            if action == "probe":
                raw = self._read(response)
                try:
                    error = _parse(raw).get("error")
                except ConnectorError:
                    error = None
                code = error.get("code") if isinstance(error, dict) else None
                if type(code) is float and code.is_integer():
                    code = int(code)
                if self.protocol is not None:
                    if self.policy("probe", code=code if type(code) is int and abs(code) < 2**31 else None) != "legacy":
                        raise _protocol()
                elif code in (-32020, -32021, -32022):
                    raise _protocol()
                raise _OldServer()
            if action == "accepted":
                self._read(response)
                return {}
            if action == "http":
                raise ConnectorError("http", "The approved endpoint did not accept this request.")
            if action not in ("json", "sse"):
                raise _protocol()
            if method == "initialize":
                session = response.getheader("Mcp-Session-Id", "")
                if session and not re.fullmatch(r"[!-~]{1,512}", session):
                    raise _protocol()
                self._session = session
            return self._read(response, method, stream=action == "sse")

    def request(self, method, params):
        if method not in ("tools/list", "tools/call"):
            raise _protocol()
        try:
            try:
                return self._post(method, params)
            except _OldServer:
                self.version = LEGACY[0]
                result = self._post("initialize", {"protocolVersion": self.version,
                                                   "clientInfo": CLIENT, "capabilities": {}})
                self.version = result["protocolVersion"]
                self._post("notifications/initialized", {})
                return self._post(method, params)
        except (OSError, http.client.HTTPException):
            raise _network() from None
