"""Exercise the managed installer offline, exclusively in disposable homes."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import call, Mock, patch

# The source settings module chooses a workspace at import time.
with tempfile.TemporaryDirectory() as isolated:
    with patch.dict(os.environ, HOME=isolated), patch.object(
        sys, "_dandori_home", Path(isolated), create=True
    ):
        import install_verified as installer


TEAM = "ABCDE12345"
BUILD = "2.0.5"


def make_bundle(app, version, number, identifier):
    exe = app / "Contents/MacOS/DANDORI"
    exe.parent.mkdir(parents=True)
    exe.write_text(version)
    info = dict(CFBundleExecutable="DANDORI", CFBundleIdentifier=identifier,
                CFBundleVersion=number, CFBundleShortVersionString=version,
                DandoriEngineBuild=version)
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))


@unittest.skipUnless(sys.platform == "darwin", "Mac bundle exchange requires macOS")
class Installation(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, HOME=str(home)))
        stack.enter_context(patch.object(Path, "home", return_value=home))
        stack.enter_context(patch.object(installer.os, "getuid", return_value=501))
        self.target = home / "Applications/DANDORI.app"
        self.app = home / "incoming/DANDORI.app"
        self.engine = home / "engines/synthetic"
        self.state = home / "state"
        self.state.mkdir()
        (self.state / "board.json").write_bytes(b"synthetic board")
        (self.state / "board.lock").touch()
        (self.state / "refresh.lock").touch()
        make_bundle(self.target, "1.4.1", "7", installer.CLASSIC)
        make_bundle(self.app, BUILD, installer.package.MAC_BUILD, installer.runtime.BUNDLE)
        (home / "tauri.conf.json").write_text(json.dumps({"version": BUILD}))
        stack.enter_context(patch.object(installer, "HERE", home))
        stack.enter_context(patch.object(installer.settings, "version", return_value=BUILD))
        self.old = (100, "old", None)
        self.next = (101, "new", BUILD)
        self.idle = dict(state="idle", live={}, asks={}, can_restart=True, sync_tone="ok",
                         checked_epoch=int(time.time()), calendar_late=False, auto_mins=15)
        self.owner = Mock(spec=installer.Owner)
        self.owner.marker = self.state / "serve.json"
        self.owner.status.return_value = self.old, self.idle
        stack.enter_context(patch.object(installer.Owner, "discover", return_value=self.owner))
        self.verify = stack.enter_context(patch.object(installer.verify_signed, "verify"))
        stack.enter_context(patch.object(installer.runtime, "_check"))
        stack.enter_context(patch.object(installer.runtime, "directory", return_value=self.engine))
        stack.enter_context(patch.object(installer.runtime, "selected"))
        self.stage = stack.enter_context(patch.object(installer.runtime, "stage",
                                                      side_effect=self.stage_engine))
        self.commands = stack.enter_context(patch.object(installer, "command",
                                                          side_effect=self.offline_command))
        stack.enter_context(patch.object(installer.subprocess, "run",
                                         side_effect=AssertionError("Unexpected subprocess")))
        stack.enter_context(patch.object(installer.http.client, "HTTPConnection",
                                         side_effect=AssertionError("Unexpected connection")))

    def offline_command(self, *args, **kwargs):
        if args[0] == "/usr/bin/ditto":
            self.assertEqual(Path(args[-2]), self.app)
            self.assertTrue(Path(args[-1]).is_relative_to(self.home))
            shutil.copytree(*args[-2:])
            return ""
        if args[0] == "/usr/sbin/lsof":
            self.assertEqual(args[1:3], ("-t", str(self.target / "Contents/MacOS" /
                                                    installer.bundle(self.target)["CFBundleExecutable"])))
            return ""
        self.fail("Real service operations are forbidden during this test")

    def stage_engine(self, path, team, *, expected_previous):
        self.verify.assert_called_once_with(path, team)
        self.assertEqual(installer.receipt(self.engine), expected_previous)
        encoded = json.dumps({"build": BUILD}).encode()
        installer.io_util.atomic_write_bytes(self.engine / "active.json", encoded)
        return encoded

    def install(self):
        return installer.install(self.app, TEAM)

    def change_launcher(self, app, name):
        info = app / "Contents/Info.plist"
        data = plistlib.loads(info.read_bytes())
        data["CFBundleExecutable"] = name
        info.write_bytes(plistlib.dumps(data))

    def test_upgrade_signed_applescript_launcher(self):
        self.change_launcher(self.target, "applet")
        original = self.target / "Contents/MacOS/DANDORI"
        original.rename(original.with_name("applet"))
        with patch.object(installer.runtime, "_check") as verify:
            backup = self.install()
        self.assertIn(installer.CLASSIC, str(verify.call_args_list))
        self.assertEqual((backup / "DANDORI.app/Contents/MacOS/applet").read_text(), "1.4.1")
        self.assertEqual(installer.bundle(self.target)["CFBundleExecutable"], "DANDORI")

    def test_open_applet_prevents_upgrade(self):
        self.change_launcher(self.target, "applet")
        original = self.target / "Contents/MacOS/DANDORI"
        original.rename(original.with_name("applet"))
        with patch.object(installer, "command", return_value="123") as lookup:
            with self.assertRaisesRegex(installer.Stop, "Close the DANDORI"):
                self.install()
        lookup.assert_called_once_with("/usr/sbin/lsof", "-t", str(original.with_name("applet")), allow_empty=True)
        self.stage.assert_not_called()

    def test_only_classic_can_use_applet(self):
        for app, name in ((self.app, "applet"), (self.target, "../applet")):
            with self.subTest(name=name):
                self.change_launcher(app, name)
                with self.assertRaisesRegex(installer.Stop, "Unrecognized"):
                    installer.bundle(app)

    def check_unchanged(self):
        self.assertEqual((self.target / "Contents/MacOS/DANDORI").read_text(), "1.4.1")
        self.assertIsNone(installer.receipt(self.engine))
        self.assertEqual((self.state / "board.json").read_bytes(), b"synthetic board")
        self.assertEqual(set(p.name for p in self.state.iterdir()),
                         {"board.lock", "refresh.lock", "board.json"})

    def test_install_backups_and_verifies_once(self):
        backup = self.install()
        self.assertEqual((backup / "DANDORI.app/Contents/MacOS/DANDORI").read_text(), "1.4.1")
        self.assertEqual((self.target / "Contents/MacOS/DANDORI").read_text(), BUILD)
        self.assertTrue((backup / "source").exists())
        self.assertEqual(json.loads(installer.receipt(self.engine)), {"build": BUILD})
        self.assertEqual((self.state / "board.json").read_bytes(), b"synthetic board")
        self.owner.restart.assert_called_once_with(100)
        self.owner.wait.assert_called_once_with(self.old, BUILD)

    def test_verification_failure_never_stages(self):
        self.verify.side_effect = ValueError("wrong host hash")
        with self.assertRaises(ValueError):
            self.install()
        self.stage.assert_not_called()
        self.owner.restart.assert_not_called()
        self.check_unchanged()

    def test_mismatched_checkout_and_prerelease_refused(self):
        for wrong in ("1.4.1", "2.0.0-alpha.9"):
            (self.home / "tauri.conf.json").write_text(json.dumps({"version": wrong}))
            with self.assertRaises(installer.Stop):
                self.install()
        self.verify.assert_not_called()
        self.stage.assert_not_called()
        self.check_unchanged()

    def test_busy_or_stale_desk(self):
        for change in (dict(db={"state": "connecting"}), dict(asks={"4": "running"}),
                       dict(state="running"), dict(sync_tone="warn"), dict(calendar_late=True),
                       dict(live={"2": {}}), dict(checked_epoch=0), dict(checked_epoch="invalid")):
            self.owner.status.return_value = self.old, self.idle | change
            with self.subTest(change=change), self.assertRaises(installer.Stop):
                self.install()
        self.stage.assert_not_called()
        self.owner.restart.assert_not_called()
        self.check_unchanged()

    def test_busy_native_editor(self):
        with self.assertRaises(installer.Stop):
            installer.require_idle(self.idle | dict(can_restart=False), native=True)

    def test_activity_after_stage_reverts_receipt(self):
        self.owner.status.side_effect = [(self.old, self.idle),
                                         (self.old, self.idle | dict(state="running"))]
        with self.assertRaises(installer.Stop):
            self.install()
        self.stage.assert_called_once()
        self.owner.restart.assert_not_called()
        self.check_unchanged()

    def test_conflicting_writer(self):
        with installer.io_util.file_lock(self.state / "board.lock"):
            with self.assertRaises(installer.Stop):
                self.install()
        self.owner.restart.assert_not_called()
        self.check_unchanged()

    def test_failed_boot_restores_source(self):
        self.owner.status.side_effect = [(self.old, self.idle)] * 3 + [(self.next, self.idle)]
        self.owner.wait.side_effect = [installer.Stop("failed"), None]
        with self.assertRaisesRegex(installer.Stop, "Restored"):
            self.install()
        self.assertEqual(self.owner.restart.call_args_list, [call(100), call(101)])
        self.owner.wait.assert_called_with(self.next, None)
        self.check_unchanged()

    def test_failed_boot_restores_previous_native_receipt(self):
        old = (100, "old", "2.0.0-rc.1")
        prior = json.dumps({"build": old[2], "sha256": "a" * 64, "vault": "b" * 64}).encode()
        self.engine.mkdir(parents=True)
        (self.engine / "active.json").write_bytes(prior)
        shutil.rmtree(self.target)
        make_bundle(self.target, old[2], "7", installer.runtime.BUNDLE)
        self.owner.status.side_effect = [(old, self.idle)] * 3 + [(self.next, self.idle)]
        self.owner.wait.side_effect = [installer.Stop("failed"), None]
        with self.assertRaisesRegex(installer.Stop, "Restored"):
            self.install()
        self.assertEqual(installer.receipt(self.engine), prior)
        self.assertEqual((self.target / "Contents/MacOS/DANDORI").read_text(), old[2])
        self.owner.wait.assert_called_with(self.next, old[2])
        [backup] = self.target.parent.glob(".dandori-rollback-*")
        self.assertEqual((backup / "active.json").read_bytes(), prior)

    def test_interrupted_after_launch_waits_for_rollback(self):
        self.owner.status.side_effect = [(self.old, self.idle)] * 3 + [ConnectionError()]
        self.owner.wait.side_effect = [KeyboardInterrupt(), None]
        with self.assertRaisesRegex(installer.Stop, "Restored"):
            self.install()
        self.owner.restart.assert_called_once_with(100)
        self.owner.wait.assert_called_with(self.old, None)
        self.check_unchanged()

    def test_rollback_cannot_kill_busy_owner(self):
        busy = self.idle | dict(can_restart=False)
        self.owner.status.side_effect = [(self.old, self.idle)] * 3 + [(self.next, busy)]
        self.owner.wait.side_effect = installer.Stop("failed")
        with self.assertRaises(installer.Stop):
            self.install()
        self.owner.restart.assert_called_once_with(100)
        self.check_unchanged()


class OwnerChecks(unittest.TestCase):
    def test_ready_checks_new_pid_and_boot(self):
        owner = installer.Owner(Path("/"), Path("/"), 0, "dummy", "fixture")
        old = (100, "before", BUILD)
        statuses = [((101, "before", BUILD), {}), ((100, "after", BUILD), {}),
                    ((101, "after", "wrong"), {}), ((101, "after", BUILD), {})]
        with (patch.object(installer.Owner, "status", side_effect=statuses) as read,
              patch.object(installer.time, "sleep")):
            owner.wait(old, BUILD)
            self.assertEqual(read.call_count, 4)
            read.assert_called_with(expected=BUILD, workspace=True)

    def test_key_only_sent_to_same_verified_socket(self):
        with tempfile.TemporaryDirectory() as raw_home:
            home = Path(raw_home)
            marker = home / "serve.json"
            key = "fixture"
            boot = hashlib.blake2s(key.encode(), digest_size=4).hexdigest()
            marker.write_text(json.dumps(dict(key=key, port=1234)))
            owner = installer.Owner(home, marker, 1234, "dummy", "fixture")
            with (patch.object(installer.Owner, "pid", return_value=42),
                  patch.object(installer, "command", return_value="42"),
                  patch.object(installer.http.client, "HTTPConnection") as mock):
                conn = mock.return_value
                reply = conn.getresponse.return_value.__enter__.return_value
                reply.status = 200
                reply.getheader.side_effect = {"X-Dandori-Build": BUILD, "X-Dandori-Host": "rust"}.get
                reply.read.return_value = b'{"boot":"unknown"}'
                with self.assertRaises(installer.Stop):
                    owner.status(idle=True)
                conn.request.assert_called_once_with("GET", "/api/status", headers={})
                conn.reset_mock()
                reply.read.return_value = json.dumps(dict(boot=boot)).encode()
                conn.sock = None
                with self.assertRaises(installer.Stop):
                    owner.status(idle=True)
                conn.request.assert_called_once_with("GET", "/api/status", headers={})
                conn.reset_mock()
                conn.sock = object()
                owner.status(idle=True)
                self.assertFalse(conn.auto_open)
                conn.request.assert_called_with("GET", "/api/status?install=1",
                                                headers={"X-Desk-Key": key})


if __name__ == "__main__":
    unittest.main()
