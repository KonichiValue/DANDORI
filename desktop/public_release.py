"""Prepare a private staging directory with two public Mac release assets.

Run with the packaging environment on the signing Mac. This command never
uploads, modifies an app, exports a key, or overwrites a prior release.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
from importlib import resources
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import stat
import subprocess
import tempfile
from xml.etree import ElementTree as ET
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from PyInstaller.archive.readers import CArchiveReader

import package
import sparkle
import managed_payload
import verify_signed
import check
import native_runtime
import release_updates
import settings

SIGN_UPDATE_SHA256 = "43c249771bafc3aa581228abae00731a012d324691b8292860896635050be76b"
RELEASES = "https://github.com/KonichiValue/DANDORI/releases"
APPCAST = "dandori-appcast.xml"
NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
ENGINE = native_runtime.WORKER.with_name("DANDORI")
MAX_FILE = 128 * 1024**2


def require(ok, message):
    if not ok:
        raise ValueError(message)


def local_markers():
    # Include inactive desks too. Never print a value or file name on a match.
    markers = {("local path", str(Path.home())), ("source path", str(package.ROOT))}
    paths = set(settings.CLIENTS.glob("*/config.json"))
    if settings.CONFIG.is_file():
        paths.add(settings.CONFIG)
    for path in paths:
        cfg = json.loads(path.read_bytes())
        require(isinstance(cfg, dict), "Cannot validate a workspace configuration.")
        markers.update(check.private_markers(cfg))
    return markers


class Privacy:
    def __init__(self, markers):
        self.literals = []
        self.short = []
        for label, value in markers:
            if len(value) < 4:
                self.short.append(re.compile(rb"(?<![A-Za-z0-9+/])" + re.escape(value.encode()) +
                                             rb"(?![A-Za-z0-9+/])"))
            else:
                if not value.isascii():
                    self.literals.append((label, json.dumps(value, ensure_ascii=True)[1:-1].encode()))
                for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
                    self.literals.append((label, value.encode(encoding)))
        self.secrets = [(name, re.compile(pattern.pattern.encode())) for name, pattern in check.SECRET_PATTERNS]

    def scan(self, data, *, standard_table=False):
        for label, needle in self.literals:
            require(needle not in data, f"Private {label} found in release.")
        # Two-letter initials occur by chance in binary instructions and images.
        if not standard_table and b"\0" not in data:
            for pattern in self.short:
                require(not pattern.search(data), "Private client abbreviation found in release.")
        for label, pattern in self.secrets:
            require(not pattern.search(data), f"Possible {label} found in release.")

    def name(self, name):
        self.scan(name.encode())
        path = PurePosixPath(name.casefold())
        require(not path.is_absolute() and ".." not in path.parts and "\\" not in name
                and not any(p.startswith(".") or p in {"clients", "state", "logs", "me", "__macosx"}
                            for p in path.parts)
                and path.name not in {"config.json", "profile.md", "board.json", "prefs.json",
                                      "credentials.json", "token.json"}
                and path.suffix not in {".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".log"},
                "Unexpected private or hidden file in release.")

    @staticmethod
    def check_resource(relative, data):
        # A new file with an innocent name can contain a complete snapshot
        # without matching a single configured contact or token.
        if relative.is_relative_to(managed_payload.FOLDER):
            name = relative.relative_to(managed_payload.FOLDER).as_posix()
            require(managed_payload.source(package.ROOT, name) == data, "Unexpected service resource.")
            return
        resources = ENGINE.parents[1] / "Resources"
        if relative.is_relative_to(resources / "core") or relative.is_relative_to(resources / "packaging"):
            source = package.ROOT / relative.relative_to(resources)
            require(source.resolve() == source and source.is_file() and source.read_bytes() == data,
                    "Bundled app resources differ from the checked source.")
        elif relative.suffix.lower() in {".json", ".jsonl", ".md", ".csv", ".yaml", ".yml", ".toml"}:
            require(relative.parent.name == "sboms" and relative.name in
                    {"cryptography-rust.cyclonedx.json", "sbom.json"}, "Unexpected document in app.")

    def bundle(self, app):
        for file in app.rglob("*"):
            self.name(file.relative_to(app).as_posix())
            if file.is_symlink():
                require(not file.readlink().is_absolute() and file.resolve(strict=True).is_relative_to(app),
                        "External symlink in app.")
                self.scan(os.fsencode(file.readlink()))
            elif not file.is_dir():
                require(file.is_file() and file.stat().st_size <= MAX_FILE, "Unexpected app file.")
                data = file.read_bytes()
                self.check_resource(file.relative_to(app), data)
                # Country codes are meaningful even when they coincide with a short client name.
                table = (file.parts[-3:-1] == ("tzdata", "zoneinfo") and file.suffix == ".tab"
                         and data == resources.files("tzdata.zoneinfo").joinpath(file.name).read_bytes())
                self.scan(data, standard_table=table)
                if file.suffix.lower() == ".zip" or data.startswith(b"PK\x03\x04"):
                    require(file.name == "base_library.zip", "Unexpected archive inside app.")
                    with zipfile.ZipFile(file) as z:
                        require(sum(i.file_size for i in z.infolist()) <= MAX_FILE, "Oversized library.")
                        for member in z.infolist():
                            self.name(member.filename)
                            require(member.filename.endswith(".pyc"), "Unexpected library content.")
                            self.scan(z.read(member))
        # The bootloader, compressed bootstrap and PYZ need separate passes.
        # Read the frozen code as bytes, never import or execute it for inspection.
        archive = CArchiveReader(str(app / ENGINE))
        for name in archive.toc:
            self.name(name)
            if name == "PYZ.pyz":
                continue
            self.scan(archive.extract(name))
        modules = archive.open_embedded_archive("PYZ.pyz")
        for name in modules.toc:
            self.name(name)
            self.scan(modules.extract(name, raw=True))


def metadata(app):
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    version = settings.version()
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) and
            version == json.loads((package.HERE / "tauri.conf.json").read_bytes())["version"] and
            sparkle.FEED == f"{RELEASES}/latest/download/{APPCAST}", "Expected the final public channel.")
    expected = release_updates.configuration(sparkle.FEED, sparkle.PUBLIC_KEY)
    expected.update(CFBundleIdentifier=native_runtime.BUNDLE, CFBundleExecutable="DANDORI",
                    CFBundleShortVersionString=version, CFBundleVersion=package.MAC_BUILD,
                    LSMinimumSystemVersion="12.0", DandoriEngineBuild=version, DandoriProtocol=native_runtime.PROTOCOL)
    require("DandoriLocalTest" not in info, "Test builds must never be released.")
    require(all(type(info.get(k)) is type(v) and info[k] == v for k, v in expected.items()),
            "Unexpected native app build or update policy.")
    for name in managed_payload.inventory(package.ROOT):
        require(managed_payload.source(app / managed_payload.FOLDER, name) ==
                managed_payload.source(package.ROOT, name), "Managed service files differ.")
    notice = app / "Contents/Resources/LICENSE"
    require(not notice.is_symlink() and notice.is_file()
            and notice.read_bytes() == (package.ROOT / "LICENSE").read_bytes(),
            "DANDORI license notice missing or different.")
    framework = app / "Contents/Frameworks/Sparkle.framework"
    lib = plistlib.loads((framework / "Resources/Info.plist").read_bytes())
    require(lib.get("CFBundleIdentifier") == "org.sparkle-project.Sparkle"
            and lib.get("CFBundleShortVersionString") == sparkle.RELEASE
            and (framework / "Sparkle").is_file(), "Unexpected update framework.")
    return info


def run(*args):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
                            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
    require(result.returncode == 0, f"{Path(args[0]).name} failed.")
    return result.stdout.strip()


def appcast(info, archive, signature):
    version = info["CFBundleShortVersionString"]
    rss = ET.Element("rss", version="2.0", attrib={"xmlns:sparkle": NS})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "DANDORI"
    ET.SubElement(channel, "sparkle:bundleIdentifier").text = native_runtime.BUNDLE
    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = f"DANDORI {version}"
    ET.SubElement(item, "sparkle:version").text = info["CFBundleVersion"]
    ET.SubElement(item, "sparkle:shortVersionString").text = version
    ET.SubElement(item, "sparkle:minimumSystemVersion").text = info["LSMinimumSystemVersion"]
    ET.SubElement(item, "sparkle:hardwareRequirements").text = "arm64"
    ET.SubElement(item, "enclosure", {
        "url": f"{RELEASES}/download/v{version}/{archive.name}",
        "length": str(archive.stat().st_size), "type": "application/octet-stream",
        "sparkle:edSignature": signature,
    })
    ET.indent(rss)
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


def verify_archive(info, archive, signature):
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(info["SUPublicEDKey"], validate=True))
    try:
        key.verify(base64.b64decode(signature, validate=True), archive.read_bytes())
    except InvalidSignature:
        raise ValueError("The archive signature does not match the app's update key.") from None


def round_trip(app, archive, extracted, privacy):
    """Package only the app, checking paths before extracting to a fresh directory."""
    run("/usr/bin/ditto", "--norsrc", "--noextattr", "--noacl", "-c", "-k", "--keepParent", app, archive)
    with zipfile.ZipFile(archive) as z:
        names = set()
        for member in z.infolist():
            name = member.filename
            privacy.name(name)
            require(name.startswith("DANDORI.app/") and name.casefold() not in names,
                    "Unexpected or duplicate archive member.")
            names.add(name.casefold())
            if stat.S_ISLNK(member.external_attr >> 16):
                require((app.parent / name).is_symlink() and
                        os.fsencode((app.parent / name).readlink()) == z.read(member),
                        "Unexpected link in ZIP.")
    run("/usr/bin/ditto", "-x", "-k", archive, extracted)
    return extracted / app.name


def prepare(app, team, sparkle_bin, output):
    native_runtime._requirement(team)
    require(app.name == "DANDORI.app" and not app.is_symlink() and app.is_dir(), "Expected DANDORI.app.")
    app = app.resolve(strict=True)
    require(not output.is_symlink() and not output.exists() and output.parent.is_dir()
            and not output.resolve().is_relative_to(app), "Choose a new output folder outside the app.")
    signer = sparkle_bin / "sign_update"
    require(not signer.is_symlink() and signer.is_file()
            and hashlib.sha256(signer.read_bytes()).hexdigest() == SIGN_UPDATE_SHA256,
            "Expected the approved Sparkle signing tool.")
    require(not check.tracked_files_are_generic(), "Source privacy checks failed.")
    privacy = Privacy(local_markers())
    verify_signed.verify(app, team)
    info = metadata(app)
    privacy.bundle(app)
    version = info["CFBundleShortVersionString"]
    with tempfile.TemporaryDirectory(dir=output.parent.resolve()) as temp:
        stage = Path(temp) / "assets"
        stage.mkdir(mode=0o700)
        archive = stage / f"DANDORI-{version}-notarized.zip"
        feed = stage / APPCAST
        copy = round_trip(app, archive, Path(temp) / "verify", privacy)
        verify_signed.verify(copy, team)
        require(metadata(copy) == info, "The extracted app has different metadata.")
        privacy.bundle(copy)
        sign = (signer, "--account", sparkle.ACCOUNT)
        signature = run(*sign, "-p", archive).decode("ascii")
        verify_archive(info, archive, signature)
        xml = appcast(info, archive, signature)
        feed.write_bytes(xml)
        run(*sign, feed)
        run(*sign, "--verify", feed)
        signed_xml = feed.read_bytes()
        require(ET.tostring(ET.fromstring(signed_xml)) == ET.tostring(ET.fromstring(xml)),
                "The signed feed changed unexpectedly.")
        privacy.scan(signed_xml)
        verify_archive(info, archive, signature)
        require(set(stage.iterdir()) == {archive, feed}, "Unexpected files in release staging.")
        stage.rename(output)
    return output / archive.name, output / feed.name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--team", required=True)
    parser.add_argument("--sparkle-bin", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    for asset in prepare(args.app, args.team, args.sparkle_bin, args.output):
        print(hashlib.sha256(asset.read_bytes()).hexdigest(), asset.name)
