"""Private command bridge for the native loopback server.

Rust validates requests and serves the embedded workspace. Only framed
commands cross into the application. No second port or loopback proxy.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

import settings

_PREFIX = struct.Struct(">II")
_METADATA = 64 * 1024
_REQUEST = 25 * 1024 * 1024
_RESPONSE = 128 * 1024 * 1024


def _read(stream, count):
    data = stream.read(count)
    if len(data) != count:
        raise EOFError
    return data


def _receive(stream):
    size, length = _PREFIX.unpack(_read(stream, _PREFIX.size))
    if not 0 < size <= _METADATA or length > _REQUEST:
        raise ValueError("Unexpected native command size")
    meta = json.loads(_read(stream, size))
    if not isinstance(meta, dict):
        raise ValueError("Invalid native command")
    return meta, _read(stream, length)


def _write(stream, meta, body=b""):
    header = json.dumps(meta, separators=(",", ":")).encode()
    if len(header) > _METADATA or len(body) > _RESPONSE:
        raise ValueError("Native reply too large")
    stream.write(_PREFIX.pack(len(header), len(body)))
    stream.write(header)
    stream.write(body)
    stream.flush()


def _adapter(handler):
    class Command(handler):
        """Dispatch a parsed command using the same routes as source installs."""

        def __init__(self, server, meta, data):
            self.server = server
            self.client_address = ("127.0.0.1", 0)
            self.command = meta["method"]
            self.path = meta["path"]
            self.headers = {"Host": f"127.0.0.1:{server.server_port}",
                            "Content-Length": str(len(data))}
            self.authorized = meta.get("authorized") is True
            if self.authorized and meta.get("header_key") is True:
                self.headers["X-Desk-Key"] = server._key
            if meta.get("gzip") is True:
                self.headers["Accept-Encoding"] = "gzip"
            self.rfile, self.wfile = io.BytesIO(data), io.BytesIO()
            self._pending_body = bool(data)
            self.close_connection = False
            self.status = 500
            self.out_headers = {}

        def keyed(self):
            return self.authorized

        def send_response(self, code, message=None):
            self.status = int(code)

        def send_header(self, name, value):
            self.out_headers[name.lower()] = str(value)

        def end_headers(self):
            pass

        def dispatch(self):
            {"GET": self.do_GET, "POST": self.do_POST}[self.command]()
            return self.status, self.out_headers, self.wfile.getvalue()

    return Command


class NativeHTTPServer:
    """One Rust listener per desktop service with bounded parallel handlers."""

    def __init__(self, port, handler, key, identity):
        self._command = _adapter(handler)
        self._key = key
        self._identity = identity
        self._stop = threading.Event()
        self._writer = threading.Lock()
        self._local = threading.local()
        self._slots = threading.BoundedSemaphore(28)
        self._child, self.server_port = self._start(port)
        self.server_address = ("127.0.0.1", self.server_port)

    def _start(self, port):
        binary = Path(sys._dandori_store).resolve(strict=True)
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMPDIR", "TEMP", "TMP")
               if k in os.environ}
        proc = subprocess.Popen(
            [str(binary), "--http"], cwd=binary.parent, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        timeout = threading.Timer(10, proc.kill)
        timeout.daemon = True
        timeout.start()
        try:
            _write(proc.stdin, dict(port=port, key=self._key, identity=self._identity,
                                    version=settings.version(), version_name=settings.version_name()))
            hello, body = _receive(proc.stdout)
            actual = hello.get("port")
            if (hello.get("protocol") != 1 or body or type(actual) is not int
                    or not 1 <= actual <= 65535 or (port and actual != port)):
                raise ValueError("Invalid native host greeting")
            return proc, actual
        except (OSError, ValueError, EOFError) as exc:
            proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
            raise OSError("Could not start the local DANDORI host") from exc
        finally:
            timeout.cancel()

    def _respond(self, child, ident, code, headers, body):
        if len(body) > _RESPONSE:
            code, headers, body = 500, {}, b"Response too large"
        with self._writer:
            if child is self._child and not self._stop.is_set() and not child.stdin.closed:
                try:
                    _write(child.stdin, dict(id=ident, code=code, headers=headers), body)
                except (ValueError, OSError):
                    child.kill()

    def _dispatch(self, child, meta, data):
        try:
            self._local.dispatching = True
            try:
                outcome = self._command(self, meta, data).dispatch()
            except Exception:
                outcome = 500, {}, b"Could not complete the local command"
            self._respond(child, meta["id"], *outcome)
            self._local.dispatching = False
            if getattr(self._local, "quit", False):
                self.shutdown()
        finally:
            self._slots.release()

    def serve_forever(self, poll_interval=0.5):
        failures = 0
        while not self._stop.is_set():
            child = self._child
            started = time.monotonic()
            try:
                while not self._stop.is_set():
                    meta, data = _receive(child.stdout)
                    if type(meta.get("id")) is not int:
                        raise ValueError("Missing command identifier")
                    if not self._slots.acquire(blocking=False):
                        self._respond(child, meta["id"], 503, {}, b"Busy")
                        continue
                    threading.Thread(target=self._dispatch, args=(child, meta, data),
                                     daemon=True).start()
            except (OSError, ValueError, EOFError):
                if self._stop.is_set():
                    return
                # Recover the same origin. Never replay in-flight writes or send
                # a late reply into a new session with a reused request ID.
                self._retire(child)
                failures = 1 if time.monotonic() - started > 60 else failures + 1
                if failures > 2 or self._stop.wait(0.15 * failures):
                    return
                with self._writer:
                    if self._stop.is_set():
                        return
                    self._child, _ = self._start(self.server_port)

    def shutdown(self):
        # Let Settings receive its acknowledgment before closing the pipe.
        if getattr(self._local, "dispatching", False):
            self._local.quit = True
            return
        self._stop.set()
        with self._writer:
            try:
                self._child.stdin.close()
            except OSError:
                pass

    def _retire(self, child):
        if child.poll() is None:
            child.kill()
        child.wait()
        with self._writer:
            try:
                child.stdin.close()
            except OSError:
                pass
            child.stdout.close()

    def server_close(self):
        self.shutdown()
        try:
            self._child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        self._retire(self._child)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.server_close()
