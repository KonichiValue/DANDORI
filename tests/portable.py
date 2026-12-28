"""Offline checks for desktop boot, portable locks and credential boundaries."""
from __future__ import annotations

import json
import hashlib
import plistlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import date
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "packaging"))
import agent
import credential_store as secrets
import desktop
import io_util
import serve_agent
import settings


class Portable(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dandori portable ")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_handoff_preflight_never_uses_an_existing_workspace(self):
        missing = self.path / "absent"
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "desktop/verify_handoffs.py")],
            cwd=self.path, env={**os.environ, "DANDORI_CLIENT": "ignored",
                                "HOME": str(missing), "USERPROFILE": str(missing)},
            capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("review requirements passed", result.stdout)
        self.assertFalse((missing / "clients").exists())

    def test_packaged_instructions_follow_active_client(self):
        import shlex
        prompt = "./core/apply.py tmp/patch.json --dry"
        self.assertEqual(settings.worker_prompt(prompt), prompt)
        with patch.object(sys, "frozen", True, create=True), patch.object(settings, "CLIENT_DIR", self.path):
            self.assertEqual(settings.agent_directory(), self.path)
            self.assertEqual(shlex.split(settings.worker_prompt(prompt)),
                             [sys.executable, "--worker", "apply", "tmp/patch.json", "--dry"])
            for tool in ("digest", "tick", "scout", "check", "audit"):
                self.assertIn("--worker " + tool, settings.worker_prompt("./core/" + tool + ".py"))
            self.assertEqual(settings.worker_prompt("./core/unknown.py"), "./core/unknown.py")

    def test_legacy_hold_survives_status_and_week_views(self):
        import board
        import delivery_view
        held = {"id": 1, "hold": {"revisit": "2026-12-24"}}
        self.assertEqual(board.job_state(held), "hold")
        self.assertEqual(board.job_state(dict(held, state="done")), "done")
        data = {"tickets": [{"items": [held, {"id": 2}, {"id": 3, "hold": {"until": "Approval"}}]}]}
        days = delivery_view._week(data, "2026-12-23", 0)["days"]
        self.assertEqual([(r["id"], r["on"]) for day in days for r in day["jobs"]], [("1", "2026-12-24")])

    def test_backup_retention_protects_the_current_copy(self):
        import keep
        board = self.path / "board.json"
        board.write_bytes(b'{"tickets":[]}')
        history = self.path / "history"
        history.mkdir()
        private = history / "board-personal.json"
        private.write_bytes(b"unrelated")
        with patch.multiple(keep,BOARD=board,HISTORY=history,DEEP=2):
            for n in range(3):
                (history/f"board-2099010{n+1}-000000-tick.json").write_bytes(b"later")
            saved = keep.keep("undo")
            self.assertEqual(saved.read_bytes(), board.read_bytes())
            self.assertEqual(private.read_bytes(),b"unrelated")
            self.assertEqual(len(list(history.iterdir())),3)
            if sys.platform != "win32":
                target = self.path / "moved"
                history.rename(target)
                history.symlink_to(target)
                with self.assertRaises(ValueError):
                    keep.keep("tick")
                self.assertEqual(len(list(target.iterdir())),3)

    def test_managed_launch_never_creates_another_desk(self):
        self.assertIsNone(desktop.managed_launch(self.path.resolve(), probe=True))
        user, client, plist, service = self.managed_fixture()
        del service["WorkingDirectory"]  # older launch definitions
        plist.write_bytes(plistlib.dumps(service))
        marker = client.parent / "active"
        session = client / "state/serve.json"
        session.write_text(json.dumps({"port": 8787, "key": "sample"}))
        with patch("desktop.time.sleep"), patch("desktop.webbrowser.open") as browser, \
                patch("desktop.http.client.HTTPConnection") as http:
            reply = http.return_value.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.read.return_value = b'{"boot":"wrong"}'
            self.assertEqual(desktop.managed_launch(user, probe=True), 1)
            browser.assert_not_called()
            reply.read.return_value = json.dumps({"boot":hashlib.blake2s(b"sample",digest_size=4).hexdigest()}).encode()
            self.assertEqual(desktop.managed_launch(user), 0)
            browser.assert_called_once_with("http://127.0.0.1:8787/")
            http.return_value.request.assert_called_with("GET", "/api/status")
            marker.write_text("../other")
            self.assertEqual(desktop.managed_launch(user, probe=True), 1)
            self.assertFalse((user / "Library/Application Support/DANDORI").exists())

    def test_missing_service_does_not_hide_existing_checkout(self):
        user = self.path.resolve()
        root = user / "Projects/DANDORI"
        clients = root / "clients"
        clients.mkdir(parents=True)
        (clients / "README.md").touch()
        with patch.object(sys, "platform", "darwin"), patch.object(Path, "home", return_value=user), \
                patch.object(sys, "_dandori_home", None, create=True), \
                patch.object(desktop, "open_desk", return_value=0) as open_desk:
            self.assertEqual(desktop.native_service(), 0)
            open_desk.assert_called_once_with(user / "Library/Application Support/DANDORI", native=True)
            open_desk.reset_mock()
            for path in (clients / "active", clients / "demo/config.json", root / "config.json",
                         clients / "default/state/workspace.sqlite3", clients / "demo/state/board.json"):
                with self.subTest(path=path):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("demo\n" if path.name == "active" else "{}")
                    self.assertEqual(desktop.native_service(), 1)
                    self.assertEqual(desktop.managed_launch(user, probe=True), 1)
                    path.unlink()
            if os.name != "nt":
                (clients / "active").symlink_to("missing", target_is_directory=True)
                self.assertEqual(desktop.native_service(), 1)
            open_desk.assert_not_called()

    def managed_fixture(self):
        user = self.path.resolve()
        root = user / "Projects/Existing"
        script = root / "core/serve.py"
        script.parent.mkdir(parents=True)
        script.touch()
        client = root / "clients/demo"
        (client / "state").mkdir(parents=True)
        (client / "config.json").write_text("{}")
        (client.parent / "active").write_text("demo\n")
        plist = user / "Library/LaunchAgents/com.DANDORI.serve.plist"
        plist.parent.mkdir(parents=True)
        service = dict(Label="com.DANDORI.serve", WorkingDirectory=str(root),
                       ProgramArguments=["python3", str(script), "--port", "8787"])
        plist.write_bytes(plistlib.dumps(service))
        return user, client, plist, service

    def test_launch_definition_cannot_switch_workspace(self):
        user, client, plist, service = self.managed_fixture()
        env = {"DANDORI_CLIENT": "Demo", "PATH": "/usr/bin"}
        plist.write_bytes(plistlib.dumps(dict(service, EnvironmentVariables=env)))
        self.assertEqual(desktop.managed_session(user), (client / "state/serve.json", 8787))
        with patch.object(desktop, "check_owner") as probe:
            for change in (dict(WorkingDirectory=str(user)), dict(WorkingDirectory="."),
                           dict(EnvironmentVariables=[]), dict(EnvironmentVariables={"DANDORI_CLIENT": 42}),
                           dict(EnvironmentVariables={"DANDORI_CLIENT": "other"}),
                           dict(EnvironmentVariables={"DANDORI_CLIENT": "../demo"})):
                with self.subTest(change=change):
                    plist.write_bytes(plistlib.dumps(dict(service, **change)))
                    self.assertEqual(desktop.managed_launch(user, probe=True), 1)
            probe.assert_not_called()

    @unittest.skipIf(os.name == "nt", "macOS LaunchAgent symlink checks")
    def test_only_direct_active_client_is_trusted(self):
        user, client, _, _ = self.managed_fixture()
        active = client.parent / "active"
        active.unlink()
        active.symlink_to("demo", target_is_directory=True)
        self.assertEqual(desktop.managed_session(user), (client / "state/serve.json", 8787))
        for path in (client / "config.json", client / "state", client.parent):
            with self.subTest(path=path):
                moved = path.rename(user / path.name)
                path.symlink_to(moved, target_is_directory=moved.is_dir())
                self.assertEqual(desktop.managed_launch(user, probe=True), 1)
                path.unlink()
                moved.rename(path)

    def test_single_writer(self):
        lock = self.path / "board.lock"
        child = [sys.executable, "-c", """
import io_util, sys
from pathlib import Path
try:
    with io_util.file_lock(Path(sys.argv[1]), blocking=False):
        pass
except BlockingIOError:
    raise SystemExit(12)
""", str(lock)]
        with io_util.file_lock(lock, metadata="first"):
            with self.assertRaises(BlockingIOError):
                with io_util.file_lock(lock, blocking=False):
                    pass
            self.assertEqual(subprocess.run(child, cwd=ROOT / "core", timeout=10).returncode, 12)
            self.assertEqual(lock.read_text(), "first")
        subprocess.run(child, cwd=ROOT / "core", check=True, timeout=10)

    def test_sweep_lock(self):
        lock = self.path / "refresh.lock"
        with patch.object(serve_agent, "_lock_path", return_value=lock):
            self.assertFalse(serve_agent.lock_held())
            self.assertFalse(lock.exists())
            with serve_agent.acquire_sweep_lock("refresh"):
                self.assertTrue(serve_agent.lock_held())
            self.assertFalse(serve_agent.lock_held())
            self.assertEqual(lock.stat().st_size, 0)

    def test_no_partial_replacement(self):
        path = self.path / "job.json"
        io_util.atomic_write_text(path, "今日")
        with patch.object(os, "replace", side_effect=OSError("no space")), self.assertRaises(OSError):
            io_util.atomic_write_text(path, "Tomorrow")
        self.assertEqual(list(self.path.iterdir()), [path])
        self.assertEqual(path.read_text(encoding="utf-8"), "今日")

    def test_activation_never_merges(self):
        default = self.path / "default"
        named = self.path / "new"
        default.mkdir()
        named.mkdir()
        (default / "draft").write_text("one")
        (named / "draft").write_text("two")
        with patch.object(settings, "CLIENTS", self.path), patch.object(settings, "CLIENT_DIR", default):
            with self.assertRaises(FileExistsError):
                settings._select_directory("new", initial=True)
            self.assertEqual(settings._select_directory("new", initial=False), named)
            self.assertEqual(settings.resolve_client_dir(), named.resolve())
            self.assertEqual((default / "draft").read_text(), "one")
            self.assertEqual((named / "draft").read_text(), "two")
            with self.assertRaises(ValueError):
                settings._select_directory("../outside", initial=False)
            (default / "state").mkdir()
            (default / "state" / "workspace.sqlite3").touch()
            self.assertEqual(settings._select_directory("another", initial=True), default)
            self.assertEqual(settings.resolve_client_dir(), default.resolve())

    def test_initial_activation_rolls_back_marker_failure(self):
        default = self.path / "default"
        default.mkdir()
        (default / "draft").write_text("kept")
        with patch.object(settings, "CLIENTS", self.path), patch.object(settings, "CLIENT_DIR", default):
            with patch.object(settings, "_set_active_marker", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    settings._select_directory("new", initial=True)
            self.assertEqual((default / "draft").read_text(), "kept")
            self.assertFalse((self.path / "new").exists())
            self.assertEqual(settings._select_directory("new", initial=True), self.path / "new")
            self.assertEqual((self.path / "new" / "draft").read_text(), "kept")

    def test_portable_dates(self):
        self.assertEqual(settings.format_day(date(2026, 1, 2), "%Y-%m-%-d"), "2026-01-2")

    def test_no_secret_fallback(self):
        with patch.object(sys, "platform", "unsupported"):
            for call in (secrets.get, secrets.remove):
                with self.assertRaises(OSError):
                    call("test")
            with self.assertRaises(OSError):
                secrets.set_secret("test", "value")
        self.assertNotEqual(secrets._account("workspace-a/test"), secrets._account("workspace-b/test"))
        with patch.object(sys, "platform", "win32"), patch.object(secrets, "_windows", return_value=b"a") as fn:
            self.assertEqual(secrets.get("private-key"), "a")
            self.assertNotIn("private-key", repr(fn.call_args))
        with patch.object(sys, "platform", "darwin"), patch.object(secrets, "_mac", return_value=b""):
            self.assertEqual(secrets.get("missing"), "")

    @unittest.skipUnless(os.getenv("DANDORI_CI_CREDENTIAL_TEST") == "1", "disposable runner only")
    def test_ephemeral_os_store(self):
        key = "smoke/" + uuid.uuid4().hex
        try:
            self.assertEqual(secrets.get(key), "")
            secrets.set_secret(key, "first")
            self.assertEqual(secrets.get(key), "first")
            secrets.set_secret(key, "次")
            self.assertEqual(secrets.get(key), "次")
        finally:
            secrets.remove(key)
        self.assertEqual(secrets.get(key), "")
        secrets.remove(key)

    def test_runtime(self):
        self.assertEqual(desktop.worker(["--worker", "unknown"]), 2)
        subprocess.run([sys.executable, str(ROOT / "packaging" / "desktop.py"), "--self-test"],
                       cwd=self.path, timeout=20, check=True)

    def test_piped_tools(self):
        event = json.dumps({"type": "system", "subtype": "init",
                            "tools": ["mcp__" + x + "__fetch" for x in agent.NEEDED_MCPS]})

        class Child:
            stream = []

            def command(self, model, job):
                return [sys.executable, "-c", "print(" + repr(event) + ", flush=True)"]

            def env(self):
                return os.environ.copy()

        self.assertEqual(agent.tools_ready(Child(), timeout=5), (True, ""))


if __name__ == "__main__":
    unittest.main()
