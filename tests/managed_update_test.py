"""No real homes, installers, GitHub, credentials or database connections."""
from pathlib import Path
import base64
import os
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp), patch.object(sys, "_dandori_home",Path(tmp),create=True):
    import managed_update as u
    import serve_agent as svc
    import release_updates


class Update(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root/'core').mkdir()

    def test_resume_work_withdraws_restart_offer(self):
        who = (1, "boot", "2.0.8")
        with patch.object(u, "idle", side_effect=[who, u.inst.Stop(u.inst.BUSY), u.inst.Stop("stale"), who]), \
                patch.object(u.inst, "check_closed", side_effect=[u.inst.Stop("open"), None]), \
                patch.object(u.time, "sleep"), patch.object(u, "report") as report:
            self.assertEqual(u.wait_for_close(Mock(), self.root, who[2]), who)
            self.assertEqual([c.args[0] for c in report.call_args_list], ["ready", "waiting", "check-sync"])

    def test_failure_discloses_only_fixed_phase(self):
        with patch.object(u.runtime, "directory", return_value=self.root):
            for phase, expected in (("starting","failed-local"), ("verifying","failed-verification"),
                                    ("private", "failed"), ("installing", "failed-install")):
                u.report(phase)
                self.assertEqual(u.failure_phase(), expected)

    def test_second_window_cannot_launch_again_during_startup(self):
        script = self.root / "desktop/managed_update.py"
        script.parent.mkdir()
        script.touch()
        with patch.object(u.runtime, "directory", return_value=self.root), \
                patch.object(u.inst.settings, "REPO", self.root), patch.object(sys, "platform", "darwin"), \
                patch.object(release_updates, "can_stop", return_value=True), \
                patch.object(sys, "_dandori_store", "worker", create=True), patch.object(u.subprocess, "run") as run:
            release_updates.managed("managedStart")
            with self.assertRaisesRegex(ValueError, "already starting"):
                release_updates.managed("managedStart")
            run.assert_called_once()

    def test_restore_after_failure(self):
        path = self.root/'core/settings.py'
        path.write_bytes(b'old')
        old = {'core/settings.py':b'old'}
        new = {'core/settings.py':b'new','core/addition.py':b'new'}
        plan = u.plan(self.root, old, new)
        with self.assertRaises(RuntimeError):
            with u.transition(self.root, self.root/'backup',plan):
                self.assertEqual(path.read_bytes(),b'new')
                raise RuntimeError('simulated failure')
        self.assertEqual(path.read_bytes(),b'old')
        self.assertFalse((self.root/'core/addition.py').exists())
        with u.transition(self.root, self.root/'second',plan):
            pass
        self.assertTrue((self.root/'core/addition.py').exists())
        self.assertEqual(path.read_bytes(),b'new')

    def test_guard_paths_and_local_work(self):
        path = self.root/'core/settings.py'
        path.write_bytes(b'user edit')
        with self.assertRaises(u.inst.Stop):
            u.plan(self.root,{'core/settings.py':b'old'},{'core/settings.py':b'new'})
        for name in ('../core/a.py','clients/state.py','core/../clients/key.py','/tmp/x.py'):
            with self.assertRaises(u.inst.Stop):
                u.plan(self.root,{}, {name:b'x'})
        (self.root/'core/link.py').symlink_to(path)
        with self.assertRaises(u.inst.Stop):
            u.plan(self.root,{}, {'core/link.py':b'x'})
        self.assertEqual(path.read_bytes(),b'user edit')

    def test_signed_feed(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives import serialization
            from cryptography.exceptions import InvalidSignature
        except ImportError:
            self.skipTest('requires cryptography for a disposable signature')
        key=Ed25519PrivateKey.generate()
        public=key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        link=u.sparkle.FEED.split('/latest/')[0]+'/download/v3.0.0/DANDORI-3.0.0-notarized.zip'
        def feed(url):
            xml=(f'<rss xmlns:s="{u.NS[1:-1]}"><channel><s:bundleIdentifier>{u.runtime.BUNDLE}</s:bundleIdentifier>'
                 '<item><s:version>40</s:version><s:shortVersionString>3.0.0</s:shortVersionString>'
                 f'<enclosure url="{url}" length="100" s:edSignature="AA=="/></item></channel></rss>').encode()
            return xml+b'<!-- sparkle-signatures:\nedSignature: '+base64.b64encode(key.sign(xml))+b'\nlength: '+str(len(xml)).encode()+b'\n-->'
        with patch.object(u.sparkle,'PUBLIC_KEY',base64.b64encode(public)):
            good = feed(link)
            self.assertEqual(u.offer(good,39)[:2],('3.0.0','40'))
            with self.assertRaises(InvalidSignature):
                u.offer(good.replace(b'3.0.0',b'4.0.0'),39)
            for raw in (good+b'junk',feed('https://example.org/file')):
                with self.assertRaises(u.inst.Stop):
                    u.offer(raw,39)
            with self.assertRaises(u.inst.Stop):
                u.offer(good,40)

    def test_no_install_arguments_from_workspace(self):
        with patch.object(release_updates,'managed') as action:
            with self.assertRaises(ValueError):
                release_updates.command({'action':'managedStart','path':'x'})
            action.assert_not_called()


class Bridge(unittest.TestCase):
    def test_repair_when_session_valid(self):
        kind = Mock(name='agent')
        kind.name='agent'
        kind.mcp_states.return_value={'replica':'failed'}
        with patch.object(svc.agent,'pick',return_value=kind), patch.object(svc.agent,'DB','replica'), \
             patch.object(svc.settings,'database_mcp',return_value='replica'), \
             patch.object(svc,'refresh_db_state',return_value={'state':'ok','said':'Active'}):
            kind.database_connected.return_value=False
            db,session=svc.connection_rows(False)[-2:]
            self.assertEqual(db['action'],'Reconnect')
            self.assertTrue(session['ok'])
            kind.database_connected.return_value=True
            self.assertTrue(svc.connection_rows(False)[-2]['ok'])
            with patch.object(svc,'connect_one') as oauth, patch.object(svc,'start_db_login') as login, \
                 patch.object(svc,'repair',{}),patch.object(svc,'health',dict(svc.health)),patch.object(svc,'sync_wake'):
                svc.connect_target('replica')
                self.assertEqual(svc.repair['state'],'done')
                oauth.assert_not_called()
                login.assert_not_called()

    def test_only_exact_database_status_counts(self):
        agent=Mock()
        with patch.object(svc.agent,'DB','replica'),patch.object(svc.agent.subprocess,'run') as run:
            for msg,want in [('Status: ✔ Connected',True),('Status: Not connected',False),('Env: Connected',False)]:
                run.return_value=Mock(stdout=msg,returncode=0)
                self.assertEqual(svc.agent.Claude.database_connected(agent),want)
                self.assertEqual(run.call_args.args[0][1:],['mcp','get','replica'])


if __name__ == '__main__':
    unittest.main()
