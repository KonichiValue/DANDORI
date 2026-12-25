"""Approved native OAuth sign-in for read-only MCP connections.

The administrator provisions DANDORI_MCP_<ID>_OAUTH as JSON with endpoint,
issuer, authorization_endpoint, token_endpoint, client_id and scope. Register a
public native client supporting S256 and http://127.0.0.1:<port>/oauth/callback.
The loopback port varies per sign-in. The issuer and resource must publish
matching OAuth metadata. No endpoint or client secret comes from a web page.
"""

from __future__ import annotations

import atexit
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import connectors
import credential_store
import settings
from connector_http import ConnectorError

_CALLBACK = "/oauth/callback"
_TIMEOUT = 180
_guard = threading.Lock()
_locks = {}
_pending = {}
_errors = {}


def _auth():
    return ConnectorError("auth", "Sign in again to the approved account.")


def _policy():
    return ConnectorError("config", "Check the approved OAuth metadata and read permissions.")


def _store_error():
    return ConnectorError("auth", "Unlock the OS credential store and try again.")


def profile(connection_id):
    """Read public metadata from a trusted launcher or workspace directory only."""
    if not re.fullmatch("[a-z][a-z0-9_]{0,47}", connection_id):
        raise _policy()
    prefix = "DANDORI_MCP_" + connection_id.upper()
    raw = os.environ.get(prefix + "_OAUTH")
    if raw or os.getenv(prefix + "_ENDPOINT") or os.getenv("DANDORI_MANAGED") == "1":
        return raw
    folder = settings.CLIENT_DIR / "connections"
    path = folder / (connection_id + ".json")
    if not path.is_file() or folder.is_symlink() or path.is_symlink():
        return None
    if path.stat().st_size > 16384:
        raise _policy()
    return path.read_text(encoding="utf-8")


def _config(connection_id, endpoint):
    connectors.validate({"id": connection_id, "endpoint": endpoint})
    raw = profile(connection_id)
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except (ValueError, RecursionError):
        raise _policy() from None
    if (not isinstance(cfg, dict) or set(cfg) != {"endpoint", "issuer", "authorization_endpoint",
                                                 "token_endpoint", "client_id", "scope"}
            or any(not isinstance(v, str) or not v or len(v) > 2048 for v in cfg.values())
            or cfg["endpoint"] != endpoint):
        raise _policy()
    for field_name in ("issuer", "authorization_endpoint", "token_endpoint"):
        connectors.validate({"id": connection_id, "endpoint": cfg[field_name]})
    if (not re.fullmatch("[!-~]+", cfg["client_id"]) or not re.fullmatch(r"[a-zA-Z0-9_:./ -]+", cfg["scope"])
            or re.search(r"(write|admin|modify|manage|send|delete|edit|create)", cfg["scope"], re.I)
            or not cfg["scope"].strip()):
        raise _policy()
    return cfg


def _identity(connection_id, endpoint):
    key = json.dumps(["dandori-oauth-v1", str(settings.CLIENT_DIR.resolve()), connection_id, endpoint])
    with _guard:
        return key, _locks.setdefault(key, threading.RLock())


def _stamp(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def _request(url, form=None):
    """Only call pre-approved locations. No redirects, proxy, cookies or remote error text."""
    parsed = urlsplit(url)
    client = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=8)
    try:
        headers = {"Accept": "application/json", "Cache-Control": "no-store"}
        body = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(form).encode("ascii")
        client.request("GET" if form is None else "POST", parsed.path or "/", body, headers)
        with client.getresponse() as response:
            if response.status == 404 and form is None:
                return None
            if response.status in (429, 503):
                from connector_http import _retry_after
                raise ConnectorError("rate_limit", "The identity provider asked us to retry later.",
                                     _retry_after(response.getheader("Retry-After", "")))
            if response.status != 200:
                if response.status == 408 or response.status >= 500:
                    raise ConnectorError("network", "The identity provider is unavailable.")
                raise _auth() if form is not None else _policy()
            if response.getheader("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                raise _policy()
            data = response.read(65537)
            if len(data) > 65536:
                raise _policy()
            try:
                value = json.loads(data.decode("utf-8"))
            except (ValueError, RecursionError):
                raise _policy() from None
            if not isinstance(value, dict):
                raise _policy()
            return value
    except (OSError, http.client.HTTPException):
        raise ConnectorError("network", "Could not reach the approved identity provider securely.") from None
    finally:
        client.close()


def _metadata(cfg):
    """Discover only under trusted origins, and compare rather than follow remote URLs."""
    resource = urlsplit(cfg["endpoint"])
    base = "https://" + resource.netloc + "/.well-known/oauth-protected-resource"
    info = _request(base + resource.path.rstrip("/"))
    if info is None and resource.path.rstrip("/"):
        info = _request(base)
    if (not info or info.get("resource") != cfg["endpoint"]
            or not isinstance(info.get("authorization_servers"), list)
            or cfg["issuer"] not in info["authorization_servers"]):
        raise _policy()
    issuer = urlsplit(cfg["issuer"])
    host = "https://" + issuer.netloc
    suffix = issuer.path.rstrip("/")
    candidates = [host + "/.well-known/oauth-authorization-server" + suffix,
                  host + "/.well-known/openid-configuration" + suffix,
                  cfg["issuer"].rstrip("/") + "/.well-known/openid-configuration"]
    for location in dict.fromkeys(candidates):
        meta = _request(location)
        if meta is not None:
            break
    if (not meta or any(meta.get(k) != cfg[k] for k in ("issuer", "authorization_endpoint", "token_endpoint"))
            or not isinstance(meta.get("code_challenge_methods_supported"), list)
            or "S256" not in meta["code_challenge_methods_supported"]):
        raise _policy()
    return meta.get("authorization_response_iss_parameter_supported") is True


# Store large credentials in the same OS vault as the atomic pointer. Windows
# generic credentials have a 2560-byte limit. Never split them onto the disk.
def _chunks(key, raw):
    if not raw.startswith("parts:"):
        return []
    if not re.fullmatch(r"parts:[a-f0-9]{32}:[0-9]{1,2}", raw):
        raise _store_error()
    return [key + ":" + raw + ":" + str(i) for i in range(int(raw.split(":")[-1]))]


def _clear(keys):
    for k in keys:
        try:
            credential_store.remove(k)
        except OSError:
            pass  # old partial records are no longer referenced


def _save(key, data):
    new = []
    try:
        previous = _chunks(key, credential_store.get(key))
        raw = json.dumps(data, separators=(",", ":"))
        if len(raw) > 2400:
            parts = [raw[i:i + 2400] for i in range(0, len(raw), 2400)]
            raw = "parts:" + secrets.token_hex(16) + ":" + str(len(parts))
            new = _chunks(key, raw)
            for k, part in zip(new, parts):
                credential_store.set_secret(k, part)
        credential_store.set_secret(key, raw)
        _clear(previous)
    except (ValueError, OSError):
        _clear(new)
        raise _store_error() from None


def _load(key, cfg):
    try:
        raw = credential_store.get(key)
        if not raw:
            return {}
        chunks = _chunks(key, raw)
        if chunks:
            raw = "".join(credential_store.get(k) for k in chunks)
        data = json.loads(raw)
        if (not isinstance(data, dict) or type(data.get("expires")) not in (int, float)
                or type(data.get("margin")) not in (int, float)
                or not isinstance(data.get("token"), str) or not isinstance(data.get("refresh"), str)):
            raise _store_error()
        return data if data.get("stamp") == _stamp(cfg) else {}
    except (OSError, ValueError, RecursionError):
        raise _store_error() from None


def _exchange(cfg, form):
    if getattr(sys, "_dandori_store", None):
        if form.get("grant_type") != "refresh_token":
            raise _policy()
        return _native_refresh(cfg, form["refresh_token"])
    reply = _request(cfg["token_endpoint"], {**form, "client_id": cfg["client_id"],
                                            "resource": cfg["endpoint"]})
    token = reply.get("access_token")
    refresh = reply.get("refresh_token", form.get("refresh_token", ""))
    validity = reply.get("expires_in")
    scopes = reply.get("scope", cfg["scope"])
    if (not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~+/=-]{1,16384}", token)
            or not isinstance(refresh, str) or len(refresh) > 16384 or (refresh and not refresh.isprintable())
            or type(validity) is not int or validity <= 0 or validity > 31536000
            or str(reply.get("token_type", "")).lower() != "bearer"
            or not isinstance(scopes, str) or set(scopes.split()) - set(cfg["scope"].split())):
        raise _auth()
    return {"stamp": _stamp(cfg), "token": token, "refresh": refresh,
            "expires": time.time() + validity, "margin": min(validity / 4, 90)}


@dataclass
class _Grant:
    cfg: dict
    redirect: str
    require_issuer: bool
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(48))
    deadline: float = field(default_factory=lambda: time.monotonic() + _TIMEOUT)
    done: threading.Event = field(default_factory=threading.Event)

    def link(self):
        proof = hashlib.sha256(self.verifier.encode()).digest()
        return self.cfg["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code", "client_id": self.cfg["client_id"],
            "scope": self.cfg["scope"], "resource": self.cfg["endpoint"],
            "redirect_uri": self.redirect, "state": self.state, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(proof).decode().rstrip("="),
        })


def _finish(key, lock, grant, query):
    try:
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
    except ValueError:
        return False
    supplied = params.get("state", [""])[0]
    if (any(len(v) != 1 for v in params.values()) or not supplied.isascii()
            or not hmac.compare_digest(supplied, grant.state)):
        return False
    with lock:
        if _pending.get(key) is not grant or time.monotonic() >= grant.deadline:
            return False
        try:
            code = params.get("code", [""])[0]
            if (not code or not code.isprintable() or len(code) > 8192 or "error" in params
                    or ((grant.require_issuer or "iss" in params) and params.get("iss") != [grant.cfg["issuer"]])):
                raise _auth()
            token = _exchange(grant.cfg, {"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": grant.redirect, "code_verifier": grant.verifier})
            _save(key, token)
            _errors.pop(key, None)
            return True
        except ConnectorError as ex:
            _errors[key] = str(ex)
            return False
        finally:
            _pending.pop(key, None)
            grant.done.set()


class _Local(HTTPServer):
    allow_reuse_address = False

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(2)
        return conn, peer

    def handle_error(self, request, client_address):
        pass  # no redirect URL or OAuth code in diagnostics


class _Callback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        expected = "127.0.0.1:" + str(self.server.server_port)
        path, _, query = self.path.partition("?")
        if (self.client_address[0] != "127.0.0.1" or self.headers.get_all("Host") != [expected]
                or path != _CALLBACK):
            self.send_error(404)
            return
        ok = self.server.finish(query)
        text = ("Connected to DANDORI. You can close this tab." if ok else
                "Could not sign in. Return to DANDORI Settings.")
        body = text.encode("utf-8")
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)


def _listen(server, key, lock, grant):
    try:
        with server:
            while not grant.done.is_set() and time.monotonic() < grant.deadline:
                server.handle_request()
    finally:
        with lock:
            if _pending.get(key) is grant:
                _pending.pop(key, None)
                _errors[key] = "Sign-in timed out. Try again."


def _interrupted():
    return ConnectorError("network", "The secure sign-in session was interrupted. Try again.")


class _Session:
    """Single-use native OAuth child, separate from SQLite and model execution."""

    def __init__(self, cfg, mode, **fields):
        helper = Path(sys._dandori_store)
        if not helper.is_absolute() or helper.is_symlink() or not helper.is_file():
            raise _interrupted()
        env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR")}
        try:
            self.child = subprocess.Popen(
                [str(helper), "--oauth"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env, cwd=helper.parent,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            raise _interrupted() from None
        try:
            self.send(json.dumps(dict(mode=mode, cfg=cfg, **fields)).encode("ascii"))
        except BaseException:
            self.close()
            raise

    def send(self, data):
        try:
            self.child.stdin.write(data + b"\n")
            self.child.stdin.flush()
        except (OSError, ValueError):
            raise _interrupted() from None

    def receive(self, timeout):
        # The isolated helper has its own transport and callback deadlines.
        # A separate host deadline also covers a failed or wedged helper.
        alarm = threading.Timer(timeout, self.cancel)
        alarm.daemon = True
        alarm.start()
        try:
            raw = self.child.stdout.readline(131073)
            if not raw.endswith(b"\n") or len(raw) > 131072:
                raise _interrupted()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise _interrupted()
        except ConnectorError:
            raise
        except (OSError, ValueError, RecursionError):
            raise _interrupted() from None
        finally:
            alarm.cancel()
        error = data.get("error")
        if not error:
            return data
        if error == "config":
            raise _policy()
        if error == "auth":
            raise _auth()
        if error == "rate_limit":
            from connector_http import _retry_after
            raise ConnectorError("rate_limit", "The identity provider asked us to retry later.",
                                 _retry_after(str(data.get("retry", ""))))
        if error == "timeout":
            raise ConnectorError("timeout", "Sign-in timed out. Try again.")
        raise _interrupted()

    def cancel(self):
        try:
            if self.child.poll() is None:
                self.child.kill()
        except OSError:
            pass

    def close(self):
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.cancel()
            self.child.wait()
        finally:
            self.child.stdout.close()


def _native_token(cfg, result):
    grant = result.get("grant")
    if not isinstance(grant, dict):
        raise _interrupted()
    validity = grant.get("validity")
    token, refresh = grant.get("token"), grant.get("refresh")
    if (type(validity) is not int or not 1 <= validity <= 31536000
            or not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~+/=-]{1,16384}", token)
            or not isinstance(refresh, str) or len(refresh) > 16384 or (refresh and not refresh.isprintable())):
        raise _interrupted()
    return {"stamp": _stamp(cfg), "token": token, "refresh": refresh,
            "expires": time.time() + validity, "margin": min(validity / 4, 90)}


def _native_refresh(cfg, refresh):
    session = _Session(cfg, "refresh", refresh=refresh)
    try:
        return _native_token(cfg, session.receive(15))
    finally:
        session.close()


@dataclass
class _NativeGrant:
    cfg: dict
    session: _Session
    url: str
    deadline: float = field(default_factory=lambda: time.monotonic() + _TIMEOUT)

    def link(self):
        return self.url


def _cancel(grant):
    if isinstance(grant, _NativeGrant):
        grant.session.cancel()
    else:
        grant.done.set()


@atexit.register
def _cancel_callbacks():
    for grant in list(_pending.values()):
        if isinstance(grant, _NativeGrant):
            grant.session.cancel()


def _native_callback(key, lock, grant):
    session = grant.session
    try:
        token = _native_token(grant.cfg, session.receive(_TIMEOUT + 15))
        with lock:
            if _pending.get(key) is not grant:
                return
            _save(key, token)
            _errors.pop(key, None)
            _pending.pop(key, None)
            # A network failure after a successful save must never replay a
            # single-use code or roll back a rotated refresh token.
            session.send(b"saved")
    except ConnectorError as exc:
        with lock:
            if _pending.get(key) is grant:
                _pending.pop(key, None)
                _errors[key] = str(exc)
    finally:
        session.close()


def _native_start(key, lock, cfg):
    session = _Session(cfg, "start")
    try:
        # Two metadata candidates for the resource and three for its issuer.
        url = session.receive(45).get("link")
        if (not isinstance(url, str) or not url.startswith(cfg["authorization_endpoint"] + "?")
                or not url.isascii() or not url.isprintable()):
            raise _interrupted()
        grant = _NativeGrant(cfg, session, url)
        _pending[key] = grant
        _errors.pop(key, None)
        threading.Thread(target=_native_callback, args=(key, lock, grant), name="dandori-sign-in",
                         daemon=True).start()
        return url
    except BaseException:
        _pending.pop(key, None)
        session.cancel()
        session.close()
        raise


def start(connection_id, endpoint):
    """Begin browser sign-in on explicit request from Settings."""
    cfg = _config(connection_id, endpoint)
    if not cfg:
        raise _policy()
    key, lock = _identity(connection_id, endpoint)
    with lock:
        existing = _pending.get(key)
        if existing and existing.cfg == cfg and existing.deadline > time.monotonic():
            return existing.link()
        if existing:
            _pending.pop(key, None)
            _cancel(existing)
        if getattr(sys, "_dandori_store", None):
            return _native_start(key, lock, cfg)
        require_issuer = _metadata(cfg)
        try:
            server = _Local(("127.0.0.1", 0), _Callback)
        except OSError:
            raise ConnectorError("network", "Cannot open the local sign-in callback on this device.") from None
        grant = _Grant(cfg, f"http://127.0.0.1:{server.server_port}{_CALLBACK}", require_issuer)
        _pending[key] = grant
        _errors.pop(key, None)
        server.timeout = 0.5
        server.finish = lambda query: _finish(key, lock, grant, query)
        threading.Thread(target=_listen, args=(server, key, lock, grant), daemon=True).start()
        return grant.link()


def status(connection_id, endpoint):
    cfg = _config(connection_id, endpoint)
    if not cfg:
        return {"configured": False, "state": "unconfigured", "error": ""}
    key, lock = _identity(connection_id, endpoint)
    with lock:
        if key in _pending:
            state = "pending"
        elif key in _errors:
            state = "failed"
        else:
            data = _load(key, cfg)
            state = ("signed_out" if not data else
                     "expired" if data["expires"] <= time.time() else "connected")
        return {"configured": True, "state": state, "error": _errors.get(key, "")}


def resolver(connection_id, endpoint):
    """Return a scoped token, serialising refresh to protect rotating grants."""
    cfg = _config(connection_id, endpoint)
    if not cfg:
        return ""
    key, lock = _identity(connection_id, endpoint)
    with lock:
        data = _load(key, cfg)
        if not data:
            return ""
        if data["expires"] <= time.time() + data["margin"]:
            if not data["refresh"]:
                return data["token"] if data["expires"] > time.time() else ""
            try:
                data = _exchange(cfg, {"grant_type": "refresh_token", "refresh_token": data["refresh"]})
            except ConnectorError as ex:
                if ex.code == "auth":
                    data["refresh"] = ""
                    data["expires"] = 0
                    _save(key, data)
                raise
            _save(key, data)
        return data["token"]


def disconnect(connection_id, endpoint):
    """Cancel any pending exchange and forget all local OAuth material for this account."""
    connectors.validate({"id": connection_id, "endpoint": endpoint})
    key, lock = _identity(connection_id, endpoint)
    with lock:
        grant = _pending.pop(key, None)
        if grant:
            _cancel(grant)
        _errors.pop(key, None)
        try:
            old = _chunks(key, credential_store.get(key))
            credential_store.remove(key)
            _clear(old)
        except OSError:
            raise _store_error() from None
