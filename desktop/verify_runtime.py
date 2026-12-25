"""Offline registration checks using a real worker and simulated signed app."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import native_runtime as runtime


class Activation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = self.base / "DANDORI.app"
        self.worker = self.app / runtime.WORKER
        self.worker.parent.mkdir(parents=True)
        shutil.copy2(binary, self.worker)
        self.vault = self.app / runtime.VAULT
        self.vault.parent.mkdir(parents=True)
        shutil.copy2(vault, self.vault)
        self.info = self.app / "Contents/Info.plist"
        self.info.write_bytes(plistlib.dumps(dict(
            CFBundleIdentifier=runtime.BUNDLE, DandoriEngineBuild=description["build"],
            CFBundleShortVersionString=runtime.settings.version(), DandoriProtocol=1)))
        self.pin = self.base / "engines"
        register = patch.object(runtime, "directory", return_value=self.pin)
        register.start()
        self.addCleanup(register.stop)

    def test_stage_and_rollback(self):
        self.assertIsNone(runtime.selected())
        with patch.object(runtime, "_check") as check:
            runtime.stage(self.app, "A123456789")
            commands = [call.args[0][0] for call in check.call_args_list]
            self.assertIn("/usr/sbin/spctl", commands)
            self.assertIn("/usr/bin/xcrun", commands)
            chosen = runtime.selected()
            self.assertEqual(chosen.parent, self.pin)
            self.worker.unlink()
            self.assertEqual(runtime.selected(), chosen)
            with patch.object(runtime.sys, "argv", ["native_runtime.py", "--disable"]):
                runtime.main()
            self.assertIsNone(runtime.selected())
            self.assertTrue(chosen.is_file())

    def test_concurrent_registration_is_never_overwritten(self):
        with patch.object(runtime, "_check"):
            initial = runtime.stage(self.app, "A123456789", expected_previous=None)
            marker = self.pin / "active.json"
            self.assertEqual(marker.read_bytes(), initial)
            for previous in (None, b"changed"):
                with self.assertRaisesRegex(ValueError, "registration changed"):
                    runtime.stage(self.app, "A123456789", expected_previous=previous)
                self.assertEqual(marker.read_bytes(), initial)
            self.assertEqual(runtime.stage(self.app, "A123456789", expected_previous=initial), initial)

    def test_credential_library_is_verified_before_loading(self):
        with patch.object(runtime, "_check"), patch.object(runtime.credential_store, "_NATIVE", None):
            runtime.stage(self.app, "A123456789")
            self.vault.unlink()
            self.assertIsNone(runtime.credential_store._NATIVE)
            self.assertTrue(runtime.selected(load_vault=True).is_file())
            self.assertIsNotNone(runtime.credential_store._NATIVE)
            library, = self.pin.glob("*.dylib")
            library.unlink()
            library.write_bytes(b"changed")
            with patch.object(runtime.credential_store, "_library") as load:
                with self.assertRaises(ValueError):
                    runtime.selected(load_vault=True)
                load.assert_not_called()

    def test_vault_failure_preserves_previous_registration(self):
        with patch.object(runtime, "_check"):
            runtime.stage(self.app, "A123456789")
            marker = self.pin / "active.json"
            before = marker.read_bytes()
            with patch.object(runtime.credential_store, "_library", side_effect=OSError("invalid ABI")):
                with self.assertRaises(OSError):
                    runtime.stage(self.app, "A123456789")
                self.assertEqual(marker.read_bytes(), before)
            self.vault.unlink()
            self.vault.symlink_to(vault)
            with self.assertRaises(ValueError):
                runtime.stage(self.app, "A123456789")
            self.assertEqual(marker.read_bytes(), before)
            self.assertTrue(runtime.selected().is_file())

    def test_bad_signature_cannot_activate(self):
        with patch.object(runtime, "_check", side_effect=subprocess.CalledProcessError(1, "codesign")):
            with self.assertRaises(subprocess.CalledProcessError):
                runtime.stage(self.app, "A123456789")
        self.assertIsNone(runtime.selected())

    def test_reject_unsigned_application(self):
        with self.assertRaises(subprocess.CalledProcessError):
            runtime.stage(self.app, "A123456789")
        self.assertIsNone(runtime.selected())

    def test_reject_protocol_or_asset_mismatch(self):
        with patch.object(runtime, "_check"), patch.object(runtime.subprocess, "check_output") as run:
            for protocol in (0, 1):
                run.return_value = json.dumps(dict(protocol=protocol, version=runtime.settings.version(), assets="x"))
                with self.assertRaises(ValueError):
                    runtime.stage(self.app, "A123456789")
                self.assertIsNone(runtime.selected())

    def test_host_or_build_mismatch_never_replaces_an_active_worker(self):
        with patch.object(runtime, "_check"):
            runtime.stage(self.app, "A123456789")
            marker = self.pin / "active.json"
            before = marker.read_bytes()
            for field in ("build","host","protocol","assets"):
                with self.subTest(field=field), patch.object(runtime.subprocess, "check_output",
                        return_value=json.dumps({**description,field:"mismatch"})):
                    with self.assertRaises(ValueError):
                        runtime.stage(self.app, "A123456789")
                    self.assertEqual(marker.read_bytes(),before)
                    with self.assertRaises(ValueError):
                        runtime.selected()
            self.assertTrue(runtime.selected().is_file())

    def test_reject_modified_pin_before_start(self):
        with patch.object(runtime, "_check"):
            runtime.stage(self.app, "A123456789")
            path = runtime.selected()
            path.unlink()
            path.write_bytes(b"changed")
            with patch.object(runtime.subprocess, "check_output") as run:
                with self.assertRaises(ValueError):
                    runtime.selected()
                run.assert_not_called()
            (self.pin / "active.json").write_text('{"sha256":"../file"}')
            with self.assertRaises(ValueError):
                runtime.selected()


if __name__ == "__main__":
    binary = Path(sys.argv.pop(1)).resolve()
    if sys.platform == "darwin":
        vault = binary.with_name(runtime.VAULT.name)
        if not vault.is_file():
            vault = binary.parents[1] / "Frameworks" / runtime.VAULT.name
        description = json.loads(subprocess.check_output([str(binary), "--describe"]))
        unittest.main()
    else:
        if os.name == "nt":
            binary = binary.with_suffix(".exe")
        result = json.loads(subprocess.check_output([str(binary), "--describe"]))
        assert result["protocol"] == runtime.PROTOCOL and result["version"] == runtime.settings.version()
        assert not runtime.activate()
        print("Native worker version and platform guard passed")
