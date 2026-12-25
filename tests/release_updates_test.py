"""Offline trusted-channel, busy app and editor gates."""
import base64
import plistlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "packaging")]
import mac_updates
import connector_auth
import release_updates as updates
import serve
import settings
import workspace_app


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.feed = "https://example.org/test.xml"
        self.key = base64.b64encode(b"x" * 32).decode()
        for obj in [patch.multiple(settings,STATE_DIR=Path(tmp.name)),
                    patch.multiple(updates,_editors=set(),_draining=False,_bridge=None,_failure=False),
                    patch.multiple(connector_auth, _pending={}, _locks={}),
                    patch.object(serve,"lock_held",return_value=False)]:
            obj.start()
            self.addCleanup(obj.stop)

    def test_unsigned_has_no_feed_or_installer(self):
        with patch.object(updates,"_msix",return_value=False):
            self.assertEqual(updates.status()["mode"],"manual")
        with self.assertRaises(ValueError):
            updates.command({"action":"check","url":"https://example.org/"})

    def test_release_is_bound_to_a_signed_channel(self):
        key=base64.b64encode(b"x"*32).decode()
        url="https://example.org/appcast.xml"
        info=mac_updates.configuration(url,key)
        for k in ("SURequireSignedFeed","SUVerifyUpdateBeforeExtraction","SURequireFeedBundleIdentifier"):
            self.assertIs(info[k],True)
        self.assertFalse(info["SUAllowsAutomaticUpdates"])
        for bad in ["http://example.org/appcast.xml",url+"?token=1","https://user@example.org/appcast.xml",
                    "https://example.org:0/feed.xml", "https://example.org:99999/feed.xml", url+"\x00"]:
            with self.assertRaises(ValueError):
                mac_updates.configuration(bad,key)
        with self.assertRaises(ValueError):
            mac_updates.configuration(url,"AAAA")

    def test_editor_and_active_requests_postpone_termination(self):
        tab="sample-session"
        updates.editor(tab,True)
        self.assertFalse(updates._stop())
        updates.editor(tab,False)
        with updates.operation() as ok:
            self.assertTrue(ok)
            self.assertFalse(updates._stop())
        self.assertTrue(updates._stop())
        with updates.operation() as ok:
            self.assertFalse(ok)

    def test_busy_sync_postpones_quit(self):
        s=workspace_app.store()
        with s.open(write=True) as db:
            db.execute("INSERT INTO sources(id,expires) VALUES('fixture',9999999999)")
        self.assertFalse(updates.can_stop())

    def test_pending_oauth_postpones_quit_until_cancel_or_expiry(self):
        grant = Mock(deadline=time.monotonic() + 100)
        connector_auth._pending["work"] = grant
        self.assertFalse(updates.begin_shutdown())
        self.assertFalse(updates.draining())
        connector_auth._pending.clear()
        self.assertTrue(updates.can_stop())
        grant.deadline = time.monotonic() - 60
        connector_auth._pending["work"] = grant
        lock = connector_auth._locks["work"] = threading.Lock()
        with lock:
            self.assertFalse(updates.can_stop())
        self.assertTrue(updates.begin_shutdown())

    def test_desktop_quit_reserves_shutdown_even_when_client_disconnects(self):
        request = Mock(headers={"X-Desk-Key": "fixture"})
        request._read_json_body.return_value = ({}, None, None)
        with patch.object(serve, "DESKTOP_MODE", True):
            with updates.operation():
                serve.Handler._action(request, "/api/desktop/quit")
                self.assertEqual(request.json_out.call_args.args[0], 409)
                request.server.shutdown.assert_not_called()
            def lost_reply(status, data):
                self.assertEqual(status, 202)
                with updates.operation() as allowed:
                    self.assertFalse(allowed)
                raise BrokenPipeError()
            request.json_out.side_effect = lost_reply
            with self.assertRaises(BrokenPipeError):
                serve.Handler._action(request, "/api/desktop/quit")
            request.server.shutdown.assert_called_once()
            with self.assertRaises(ValueError):
                updates.editor("sample-session", True)

    def test_update_preparation_isolated_and_retryable(self):
        app = self.root / "Preview.app"
        framework = self.root / "Sparkle.framework"
        destination = self.root / "out/Updated.app"
        info = app / "Contents/Info.plist"
        info.parent.mkdir(parents=True)
        details = framework / "Resources/Info.plist"
        details.parent.mkdir(parents=True)
        details.write_bytes(plistlib.dumps(dict(CFBundleIdentifier="org.sparkle-project.Sparkle",
                                               CFBundleShortVersionString="2.11.0")))
        def prepare(dest=destination):
            mac_updates.prepare(app, framework, dest, self.feed, self.key)
        with patch.object(mac_updates.subprocess, "run") as build:
            for ident in ("app.dandori.native", "app.dandori.native.preview", "app.dandori.native.engine"):
                info.write_bytes(plistlib.dumps(dict(CFBundleIdentifier=ident)))
                with self.assertRaises(ValueError):
                    prepare()
            original = plistlib.dumps(dict(CFBundleIdentifier=updates.STANDALONE_ID))
            info.write_bytes(original)
            with self.assertRaises(ValueError):
                prepare(app / "nested.app")
            build.assert_not_called()
            build.side_effect = [None, OSError("build failed")]
            with self.assertRaises(OSError):
                prepare()
            self.assertFalse(destination.exists())
            self.assertFalse(list(destination.parent.iterdir()))
            self.assertEqual(info.read_bytes(), original)
            def fake_build(command, check):
                if command[0] == "/usr/bin/clang":
                    Path(command[-1]).write_bytes(b"test bridge")
            build.side_effect = fake_build
            prepare()
            prepared = plistlib.loads((destination / "Contents/Info.plist").read_bytes())
            self.assertEqual(prepared["SUFeedURL"], self.feed)
            self.assertEqual(info.read_bytes(), original)
            with self.assertRaises(ValueError):
                prepare()

    def test_runtime_refuses_wrong_or_weakened_channel(self):
        info = self.root / "Contents/Info.plist"
        exe = self.root / "Contents/MacOS/DANDORI"
        exe.parent.mkdir(parents=True)
        exe.touch()
        good = dict(updates.configuration(self.feed, self.key), CFBundleIdentifier=updates.STANDALONE_ID)
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "platform", "darwin"), \
                patch.object(sys, "executable", str(exe)), patch.object(updates.ctypes, "CDLL") as load:
            for change in (dict(SURequireSignedFeed=False), dict(SUAllowsAutomaticUpdates=True),
                           dict(CFBundleIdentifier="app.dandori.native"), dict(SUFeedURL="http://bad/"),
                           dict(SUPublicEDKey="bad"), dict(SURequireFeedBundleIdentifier=1)):
                info.write_bytes(plistlib.dumps(dict(good, **change)))
                with self.assertRaises(ValueError):
                    updates._load()
            info.write_bytes(plistlib.dumps(good))
            with patch.object(sys, "_dandori_store", "nested", create=True):
                with self.assertRaises(ValueError):
                    updates._load()
            load.assert_not_called()
            self.assertIs(updates._load(), load.return_value)

    def test_ui_can_only_request_named_native_actions(self):
        mock=Mock()
        mock.dandoriStatus.return_value=5
        with patch.object(updates,"_bridge",mock):
            self.assertTrue(updates.status()["automatic"])
            updates.command({"action":"check"})
            mock.dandoriAction.assert_called_with(1)
            updates.command({"action":"automatic","enabled":False})
            mock.dandoriAction.assert_called_with(3)
            with self.assertRaises(ValueError):
                updates.command({"action":"install"})

if __name__ == "__main__":
    unittest.main()
