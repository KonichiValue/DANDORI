"""Offline parity checks for the Rust OAuth worker and host credential handoff.

Usage: python3 -B desktop/verify_oauth.py path/to/dandori-store
No configured providers, browser or OS vault required.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "tests")]
import connector_auth_test as fixtures  # noqa: E402
import connector_auth as A  # noqa: E402


class NativeOAuth(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.vault = fixtures.Vault()
        stack.enter_context(patch.object(A, "credential_store", self.vault))
        home = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(A.settings, "CLIENT_DIR", Path(home)))
        stack.enter_context(patch.dict(os.environ, {
            "DANDORI_MCP_WORK_OAUTH": json.dumps(fixtures.CFG),
            "TEST_PRIVATE": "not-for-child",
        }))
        for field in ("_pending", "_locks", "_errors"):
            stack.enter_context(patch.object(A, field, {}))
        self.sessions = []
        self.addCleanup(A._cancel_callbacks)

    def test_worker_rejects_invalid_profile_before_discovery(self):
        packet = dict(mode="start", cfg=dict(fixtures.CFG, endpoint="http://invalid.test"))
        result = subprocess.run(
            [sys._dandori_store, "--oauth"], input=json.dumps(packet).encode() + b"\n",
            env={k: os.environ[k] for k in ("WINDIR", "SYSTEMROOT") if k in os.environ},
            capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(json.loads(result.stdout), {"error": "config"})

    def test_worker_channel(self):
        secret = "synthetic-refresh"
        child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b'{"error":"auth"}\n'))
        with patch.object(A.subprocess, "Popen", return_value=child) as launch:
            session = A._Session(fixtures.CFG, "refresh", refresh=secret)
            self.addCleanup(session.close)
            self.assertEqual(launch.call_args.args[0], [str(sys._dandori_store), "--oauth"])
            self.assertFalse(set(launch.call_args.kwargs["env"]) - {"WINDIR", "SYSTEMROOT"})
            self.assertEqual(json.loads(child.stdin.getvalue())["refresh"], secret)
            with self.assertRaises(A.ConnectorError) as caught:
                session.receive(2)
            self.assertEqual(caught.exception.code, "auth")

    def fake_worker(self, cfg, mode, **fields):
        session = Mock(mode=mode, fields=fields)
        session.ready = threading.Event()
        session.finished = threading.Event()
        session.close.side_effect = session.finished.set
        session.cancel.side_effect = session.ready.set
        queue = []
        if mode == "start":
            queue.append({"link": cfg["authorization_endpoint"] + "?state=test"})
        else:
            session.ready.set()

        def receive(timeout):
            if queue:
                return queue.pop()
            if not session.ready.wait(3):
                raise A._auth()
            return {"grant": {"token": mode * 1000, "refresh": "rotated-" + mode,
                              "validity": 3600}}

        session.receive.side_effect = receive
        self.sessions.append(session)
        return session

    def test_single_flight_and_rotated_refresh(self):
        with patch.object(A, "_Session", side_effect=self.fake_worker):
            first = A.start(*fixtures.CONNECTION)
            self.assertEqual(first, A.start(*fixtures.CONNECTION))
            self.assertEqual(A.status(*fixtures.CONNECTION)["state"], "pending")
            self.assertEqual(len(self.sessions), 1)
            session = self.sessions[0]
            session.ready.set()
            self.assertTrue(session.finished.wait(3))
            session.send.assert_called_once_with(b"saved")
            self.assertEqual(A.status(*fixtures.CONNECTION)["state"], "connected")
            self.assertEqual(A.resolver(*fixtures.CONNECTION), "start" * 1000)
            with patch.object(A.time, "time", return_value=time.time() + 3700):
                with ThreadPoolExecutor(max_workers=6) as pool:
                    tokens = list(pool.map(lambda _: A.resolver(*fixtures.CONNECTION), range(20)))
                self.assertEqual(tokens, ["refresh" * 1000] * 20)
            self.assertEqual(len(self.sessions), 2)
            self.assertEqual(self.sessions[-1].fields, {"refresh": "rotated-start"})
            A.disconnect(*fixtures.CONNECTION)
            self.assertFalse(self.vault)

    def test_disconnect_cannot_be_undone_by_late_callback(self):
        with patch.object(A, "_Session", side_effect=self.fake_worker):
            A.start(*fixtures.CONNECTION)
            session = self.sessions[0]
            A.disconnect(*fixtures.CONNECTION)
            self.assertTrue(session.finished.wait(3))
            session.send.assert_not_called()
            self.assertFalse(self.vault)

    def test_retryable_error_preserves_grant_until_explicit_rejection(self):
        with patch.object(A, "_Session", side_effect=self.fake_worker):
            A.start(*fixtures.CONNECTION)
            session = self.sessions[0]
            session.ready.set()
            self.assertTrue(session.finished.wait(3))
        saved = dict(self.vault)
        with patch.object(A.time, "time", return_value=time.time() + 3700):
            with patch.object(A, "_Session") as retry:
                retry.return_value.receive.side_effect = [A._interrupted(), A._auth()]
                for code in ("network", "auth"):
                    with self.assertRaises(A.ConnectorError) as caught:
                        A.resolver(*fixtures.CONNECTION)
                    self.assertEqual(caught.exception.code, code)
                    if code == "network":
                        self.assertEqual(saved, self.vault)
                self.assertEqual(A.resolver(*fixtures.CONNECTION), "")
                self.assertEqual(retry.call_count, 2)
                self.assertEqual(A.status(*fixtures.CONNECTION)["state"], "expired")

    def test_vault_failure_cannot_acknowledge_success(self):
        with patch.object(A, "_Session", side_effect=self.fake_worker):
            A.start(*fixtures.CONNECTION)
            session = self.sessions[0]
            with patch.object(self.vault, "set_secret", side_effect=OSError):
                session.ready.set()
                self.assertTrue(session.finished.wait(3))
            session.send.assert_not_called()
            self.assertEqual(A.status(*fixtures.CONNECTION)["state"], "failed")
            self.assertFalse(self.vault)


if __name__ == "__main__":
    binary = Path(sys.argv.pop(1))
    if os.name == "nt" and not binary.suffix:
        binary = binary.with_suffix(".exe")
    sys._dandori_store = binary.resolve(strict=True)
    unittest.main()
