"""MSIX publishing policy checked with no live credentials or network calls."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as xml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
import windows_msix as msix


class WindowsRelease(unittest.TestCase):
    def setUp(self):
        self.profile = msix.Profile("https://updates.example.org/private/", "CN=Example & Co",
                                    "Example & Co", "2.0.0.1", "x64")

    def test_identity_and_update_policy(self):
        for arch in ("x64", "arm64"):
            profile = replace(self.profile, arch=arch)
            ns = "{" + msix.INSTALLER + "}"
            root = xml.fromstring(profile.descriptor())
            self.assertEqual(root.tag, ns + "AppInstaller")
            self.assertEqual(root.get("Uri"), self.profile.base_url + profile.feed)
            pkg = root.find(ns + "MainPackage")
            attrs = dict(pkg.attrib)
            self.assertEqual(attrs.pop("Uri"), self.profile.base_url + profile.msix)
            manifest = xml.fromstring(profile.manifest())
            ident = manifest.find("{" + msix.FOUNDATION + "}Identity")
            self.assertEqual(ident.attrib, attrs)
            self.assertEqual(attrs["Publisher"], self.profile.publisher)
            self.assertEqual(attrs["ProcessorArchitecture"], arch)
            update = root.find(ns + "UpdateSettings")
            self.assertIsNotNone(update.find(ns + "AutomaticBackgroundTask"))
            self.assertIsNone(update.find(ns + "ForceUpdateFromAnyVersion"))
            self.assertEqual(update.find(ns + "OnLaunch").get("ShowPrompt"), "false")
            self.assertIsNone(update.find(ns + "OnLaunch").get("UpdateBlocksActivation"))
            later = replace(profile, version="2.0.0.2")
            self.assertEqual(later.feed, profile.feed)
            self.assertNotEqual(later.msix, profile.msix)

    def test_reject_unsafe_profile(self):
        for key, values in {
            "base_url": ["http://updates.example.org", "file:///folder", "https://example.org?auth=private",
                         "https://example.org/../feed", "https://user@example.org", "https://example.org/#test"],
            "publisher": ["", "test", "CN=Example\nInvalid"],
            "identity": ["../../outside", "X Y", "a/b", "-flag"],
            "version": ["2.0.0", "1.0.0.65536", "1.01.1.1", "0.1.0.0"],
            "arch": ["x86", "unknown"],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    replace(self.profile, **{key: value})
        with self.assertRaises(ValueError):
            msix.signing("tool", Path("app.msix"), "", "https://timestamp.example.org")
        with self.assertRaises(ValueError):
            msix.signing("tool", Path("app.msix"), "1" * 40, "http://timestamp.example.org")

    def _build(self, unsigned=False, fail=""):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        stage = root / "desktop"
        (stage / "DANDORI").mkdir(parents=True)
        out = root / "release"
        calls = []

        def invoke(cmd, **kwargs):
            self.assertTrue(kwargs["check"])
            calls.append(cmd[1])
            if cmd[1] == "pack":
                cmd[cmd.index("/p") + 1].write_bytes(b"fake package")
            if cmd[1] == "sign":
                self.assertEqual(cmd[cmd.index("/fd") + 1], "SHA256")
                self.assertEqual(cmd[cmd.index("/td") + 1], "SHA256")
            if cmd[1] == fail:
                raise subprocess.CalledProcessError(1, cmd)
        with patch.object(msix, "_assets"), patch.object(subprocess, "run", side_effect=invoke):
            try:
                msix.release(self.profile, root, stage, out, "A" * 40,
                             "https://timestamp.example.org", unsigned)
            except subprocess.CalledProcessError:
                if not fail:
                    raise
                self.assertFalse(out.exists())
        return out, calls

    def test_ci_never_creates_feed(self):
        out, calls = self._build(unsigned=True)
        self.assertEqual(calls, ["pack"])
        self.assertEqual([p.name for p in out.iterdir()], ["UNSIGNED-" + self.profile.msix])

    def test_sign_and_verify_before_feed(self):
        out, calls = self._build()
        self.assertEqual(calls, ["pack", "sign", "verify"])
        self.assertEqual((out / self.profile.feed).read_bytes(), self.profile.descriptor())
        self.assertTrue((out / self.profile.msix).is_file())

    def test_no_release_on_failure(self):
        for fail in ("pack", "sign", "verify"):
            out, calls = self._build(fail=fail)
            self.assertEqual(calls[-1], fail)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
