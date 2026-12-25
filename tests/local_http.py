"""Real HTTP handlers over loopback, or socket pairs when the sandbox denies bind."""

from __future__ import annotations

import http.client
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from types import SimpleNamespace
from unittest import mock

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import serve

HOST = "127.0.0.1"
_reported = False


class TestDesk:
    def __init__(self, port, pool=None):
        self.port = port
        self.pool = pool
        self.pending = []

    def connect(self, timeout=5):
        conn = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        if self.pool is not None:
            # Set the connected socket directly. TCP_NODELAY does not apply to
            # AF_UNIX on either end. Keep all HTTP framing and parsing intact.
            conn.sock, peer = socket.socketpair()
            conn.sock.settimeout(timeout)
            peer.settimeout(timeout)
            self.pending.append(self.pool.submit(self._serve_pair, peer))
        return conn

    def _serve_pair(self, peer):
        class PairHandler(serve.Handler):
            disable_nagle_algorithm = False

        with peer:
            server = SimpleNamespace(server_address=(HOST, self.port))
            PairHandler(peer, (HOST, 10001), server)
            # A 403 may arrive before HTTPConnection finishes sending the body.
            # Let the client complete its write and consume the rejection before
            # closing the pair. No discarded data goes back to the handler.
            while peer.recv(4096):
                pass


def with_local_server(test):
    """Preserve the bind target assertion even when real TCP cannot be tested."""
    @wraps(test)
    def run():
        global _reported
        try:
            server = serve.local_server(0)
        except PermissionError:
            # Check what the real factory asks the OS to bind. Never substitute
            # a wider address, suppress test failures or skip any handler tests.
            with mock.patch.object(serve, "ThreadingHTTPServer") as factory:
                serve.local_server(0)
                factory.assert_called_once_with((HOST, 0), serve.Handler)
            if not _reported:
                print("SKIP: TCP loopback bind denied. Checked the bind address and ran HTTP tests over socket pairs.")
                _reported = True
            with ThreadPoolExecutor(max_workers=2) as pool:
                desk = TestDesk(43876, pool)
                result = test(desk)
                for task in desk.pending:
                    task.result(timeout=15)
                return result
        with server:
            host, port = server.server_address
            if host != HOST:
                return [f"local_server() bound {host}, expected {HOST}"]
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                return test(TestDesk(port))
            finally:
                server.shutdown()
                worker.join()
    return run
