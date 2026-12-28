"""Isolated public release tests. Run with DANDORI_TEST_SPARKLE_BIN for real offline signatures."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import threading
import unittest
import uuid
from unittest import mock
from xml.etree import ElementTree as ET
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PyInstaller.archive.writers import CArchiveWriter, ZlibArchiveWriter

import public_release as release


class PublicRelease(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.app = self.root / "DANDORI.app"
        release.managed_payload.embed(release.package.ROOT, self.app)
        self.output = self.root / "assets"
        self.team = "AAAAAAAAAA"
        self.identity = self.enterContext(mock.patch.object(release.verify_signed, "verify"))
        self.enterContext(mock.patch.object(release.check, "tracked_files_are_generic", return_value=[]))
        self.enterContext(mock.patch.object(release, "local_markers", return_value={
            ("client.name", "Synthetic Company"), ("client.short", "XY")}))
        self.private = Ed25519PrivateKey.generate()
        public = base64.b64encode(self.private.public_key().public_bytes_raw()).decode()
        self.enterContext(mock.patch.object(release.sparkle, "PUBLIC_KEY", public))
        version = release.settings.version()
        self.info = dict(release.release_updates.configuration(release.sparkle.FEED, public),
                         CFBundleIdentifier="app.dandori.native", CFBundleExecutable="DANDORI",
                         CFBundleVersion=release.package.MAC_BUILD, CFBundleShortVersionString=version,
                         DandoriProtocol=1, DandoriEngineBuild=version, LSMinimumSystemVersion="12.0")
        self.write("Contents/Info.plist", plistlib.dumps(self.info))
        self.write("Contents/Resources/LICENSE", (release.package.ROOT / "LICENSE").read_bytes())
        self.write("Contents/MacOS/DANDORI", b"synthetic executable")
        framework = "Contents/Frameworks/Sparkle.framework/"
        self.write(framework + "Sparkle", b"mock")
        self.write(framework + "Resources/Info.plist", plistlib.dumps(dict(
            CFBundleIdentifier="org.sparkle-project.Sparkle", CFBundleShortVersionString=release.sparkle.RELEASE)))
        (self.app / "Contents/Frameworks/Link").symlink_to("Sparkle.framework")
        self.write_engine("Example")
        self.run_original = release.run

    def write(self, name, contents):
        f = self.app / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(contents)
        return f

    def write_engine(self, contents):
        exe = self.write(release.ENGINE, b"")
        archive = self.root / "test.pyz"
        code = compile(f"marker = {contents!r}", "fixture.py", "exec")
        ZlibArchiveWriter(str(archive), [("fixture", "fixture.py", "PYMODULE")], {"fixture": code})
        CArchiveWriter(str(exe), [("PYZ.pyz", str(archive), False, "z")], "libpython.dylib")

    def test_clean_app_and_local_symlink(self):
        release.Privacy(release.local_markers()).bundle(self.app)
        self.assertEqual(release.metadata(self.app), self.info)

    def test_license_matches_checkout(self):
        self.write("Contents/Resources/LICENSE", b"changed")
        with self.assertRaisesRegex(ValueError, "license notice"):
            release.metadata(self.app)

    def test_rejects_paths_and_external_links(self):
        privacy = release.Privacy(set())
        for name in ("../client", "/config.json", "desk/profile.md", "clients/work", ".env", "state/data.sqlite3"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "private"):
                privacy.name(name)
        (self.app / "Contents/Outside").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "External symlink"):
            privacy.bundle(self.app)

    def test_private_bytes(self):
        privacy = release.Privacy(release.local_markers())
        for data in (b"XY office", b"\x00Synthetic Company", "Synthetic Company".encode("utf-16-be"),
                     b"\x01ghp" + b"_" + b"C" * 32):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                privacy.scan(data)
        privacy.scan(b"XYZ")

    def test_renamed_documents_and_replaced_samples(self):
        privacy = release.Privacy(set())
        path = self.write("Contents/Resources/export.json", b"{}")
        with self.assertRaisesRegex(ValueError, "Unexpected document"):
            privacy.bundle(self.app)
        path.unlink()
        sample = release.ENGINE.parents[1] / "Resources/core/setup/sample-board.json"
        self.write(sample, b"{}")
        with self.assertRaisesRegex(ValueError, "differ from the checked source"):
            privacy.bundle(self.app)

    def test_compressed_library_and_pyinstaller(self):
        privacy = release.Privacy(release.local_markers())
        path = self.app / "base_library.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("example.pyc", "Synthetic Company")
        with self.assertRaisesRegex(ValueError, "Private client.name"):
            privacy.bundle(self.app)
        path.unlink()
        self.write_engine("Synthetic Company")
        self.assertNotIn(b"Synthetic Company", (self.app / release.ENGINE).read_bytes())
        with self.assertRaisesRegex(ValueError, "Private client.name"):
            privacy.bundle(self.app)

    def test_refuses_wrong_metadata(self):
        for field, bad in (("SUPublicEDKey", base64.b64encode(bytes(32)).decode()), ("SURequireSignedFeed", 1), ("DandoriLocalTest", True),
                           ("SUFeedURL", "https://example.org/appcast.xml"), ("CFBundleVersion", "0"),
                           ("DandoriEngineBuild", "0.0.0"), ("CFBundleIdentifier", "app.dandori.test")):
            self.write("Contents/Info.plist", plistlib.dumps(dict(self.info, **{field: bad})))
            with self.subTest(field=field), self.assertRaises(ValueError):
                release.metadata(self.app)

    def test_rejects_untrusted_signer_and_existing_output(self):
        (self.root / "sign_update").write_bytes(b"not the trusted tool")
        with self.assertRaisesRegex(ValueError, "approved Sparkle"):
            release.prepare(self.app, self.team, self.root, self.output)
        self.output.mkdir()
        with self.assertRaisesRegex(ValueError, "new output"):
            release.prepare(self.app, self.team, self.root, self.output)
        self.identity.assert_not_called()

    def sign_fixture(self, *args):
        if args[0] == "/usr/bin/ditto":
            return self.run_original(*args)
        self.assertEqual(tuple(args[1:3]), ("--account", "app.dandori.native.updates"))
        # The only signing commands the tests execute use an ephemeral key via
        # stdin. No Keychain access, shell, environment secret, or key files.
        result = subprocess.run([args[0], "--ed-key-file", "-", *args[3:]],
                                input=base64.b64encode(self.private.private_bytes_raw()) + b"\n",
                                capture_output=True, timeout=15,
                                env=dict(HOME=str(self.root), CFFIXED_USER_HOME=str(self.root), PATH="/usr/bin:/bin"))
        if result.returncode:
            raise ValueError("Fixture signing or verification failed.")
        return result.stdout.strip()

    def prepare(self):
        if "DANDORI_TEST_SPARKLE_BIN" not in os.environ:
            self.skipTest("Needs the approved Sparkle 2.11.1 tools on macOS")
        self.tools = Path(os.environ["DANDORI_TEST_SPARKLE_BIN"])
        with mock.patch.object(release, "run", self.sign_fixture):
            return release.prepare(self.app, self.team, self.tools, self.output)

    def test_signed_roundtrip(self):
        archive, feed = self.prepare()
        self.assertEqual(set(self.output.iterdir()), {archive, feed})
        self.assertEqual(self.identity.call_count, 2)
        self.assertEqual(feed.name, "dandori-appcast.xml")
        self.assertEqual(archive.name, f"DANDORI-{release.settings.version()}-notarized.zip")
        ns = {"sp": release.NS}
        channel = ET.parse(feed).find("channel")
        self.assertEqual(channel.findtext("sp:bundleIdentifier", namespaces=ns), "app.dandori.native")
        item = channel.find("item")
        self.assertEqual(item.findtext("sp:version", namespaces=ns), release.package.MAC_BUILD)
        enclosure = item.find("enclosure")
        self.assertEqual(enclosure.get("length"), str(archive.stat().st_size))
        self.assertEqual(enclosure.get("url"), "https://github.com/KonichiValue/DANDORI/releases/download/"
                         f"v{release.settings.version()}/{archive.name}")
        signature = enclosure.get(f"{{{release.NS}}}edSignature")
        release.verify_archive(self.info, archive, signature)
        archive.write_bytes(archive.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "archive signature"):
            release.verify_archive(self.info, archive, signature)
        feed.write_bytes(feed.read_bytes().replace(b"DANDORI", b"Changed"))
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.sign_fixture(self.tools / "sign_update", "--account", release.sparkle.ACCOUNT, "--verify", feed)

    def test_redirected_feed_in_real_sparkle(self):
        # The probe's unique bundle ID keeps its update preferences isolated.
        archive, feed = self.prepare()
        ident = "org.example.test.snapshot." + uuid.uuid4().hex
        signature = ET.parse(feed).find("channel/item/enclosure").get(f"{{{release.NS}}}edSignature")
        xml = release.appcast(self.info, archive, signature)
        feed.write_bytes(xml.replace(b"app.dandori.native", ident.encode()))
        self.sign_fixture(self.tools / "sign_update", "--account", release.sparkle.ACCOUNT, feed)
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(self.path)
                if self.path in ("/latest", "/tag"):
                    port, route = (server.server_port, "tag") if self.path == "/latest" else (cdn.server_port, "blob")
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{port}/{route}")
                elif self.path == "/blob":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                else:
                    self.send_error(404)
                    return
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.path == "/blob":
                    self.wfile.write(payload)

        server, cdn = (self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) for _ in range(2))
        for http in (server, cdn):
            threading.Thread(target=http.serve_forever, args=(0.05,), daemon=True).start()
            self.addCleanup(http.shutdown)
        contents = self.root / "Fixture.app/Contents"
        exe = contents / "MacOS/Fixture"
        exe.parent.mkdir(parents=True)
        cfg = dict(self.info, CFBundleName="Fixture", CFBundlePackageType="APPL", CFBundleIdentifier=ident,
                   CFBundleExecutable="Fixture", CFBundleVersion="1", CFBundleShortVersionString="1.0.0",
                   SUEnableAutomaticChecks=False, SUFeedURL=f"http://127.0.0.1:{server.server_port}/latest",
                   NSAppTransportSecurity={"NSAllowsLocalNetworking": True})
        (contents / "Info.plist").write_bytes(plistlib.dumps(cfg))
        sparkle = self.tools.resolve().parent
        subprocess.run(["/usr/bin/clang", "-framework", "Foundation", "-F", sparkle, "-framework", "Sparkle",
                        "-rpath", sparkle, "-o", exe, Path(__file__).with_name("verify_feed.m")], check=True)
        for tampered in (False, True):
            payload = feed.read_bytes()
            if tampered:
                payload = payload.replace(b"<title>DANDORI</title>", b"<title>Changed</title>")
            requests.clear()
            result = subprocess.run([exe], timeout=15, capture_output=True, text=True,
                                    env=dict(HOME=str(self.root), CFFIXED_USER_HOME=str(self.root),
                                             TMPDIR=str(self.root), PATH="/usr/bin:/bin"))
            self.assertEqual(requests, ["/latest", "/tag", "/blob"])
            self.assertEqual(result.returncode, 3 if tampered else 0)
            if not tampered:
                self.assertEqual(result.stdout.splitlines(), [release.package.MAC_BUILD, release.settings.version(),
                                 ET.parse(feed).find("channel/item/enclosure").get("url")])

    def test_wrong_signing_identity_cleans_up(self):
        self.private = Ed25519PrivateKey.generate()
        with self.assertRaisesRegex(ValueError, "archive signature"):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_unsigned_or_broken_extraction_stops_before_signing(self):
        self.identity.side_effect = [None, ValueError("No stapled ticket")]
        with self.assertRaisesRegex(ValueError, "stapled"):
            self.prepare()
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
