#!/usr/bin/env python3
"""Build a private Windows MSIX and emit the update feed only after signature verification.

Requires a native Windows SDK installation. This command never uploads
the package or creates credentials. See RELEASE.md for the release process.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from urllib.parse import urlsplit
import xml.etree.ElementTree as xml

import build_desktop

FOUNDATION = "http://schemas.microsoft.com/appx/manifest/foundation/windows10"
UAP = "http://schemas.microsoft.com/appx/manifest/uap/windows10"
RESTRICTED = FOUNDATION + "/restrictedcapabilities"
INSTALLER = "http://schemas.microsoft.com/appx/appinstaller/2021"
DEFAULT_ID = "DANDORI.Desktop.Preview"


def _https(url: str) -> str:
    if (not isinstance(url, str) or not re.fullmatch(
            r"https://[a-zA-Z0-9.-]+(?::[1-9][0-9]{0,4})?(?:/[a-zA-Z0-9._~-]*)*", url)):
        raise ValueError("Use a clean HTTPS URL without credentials, queries or fragments.")
    parts = urlsplit(url)
    if (not parts.hostname or parts.hostname == "localhost" or parts.port == 0
            or any(p in (".", "..") for p in parts.path.split("/"))):
        raise ValueError("Invalid release URL.")
    return url


def _serialize(root):
    xml.indent(root)
    return xml.tostring(root, encoding="utf-8", xml_declaration=True)


@dataclass(frozen=True)
class Profile:
    base_url: str
    publisher: str
    display_publisher: str
    version: str
    arch: str
    identity: str = DEFAULT_ID

    def __post_init__(self):
        _https(self.base_url)
        if self.arch not in ("x64", "arm64"):
            raise ValueError("Build on Windows x64 or ARM64.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{2,49}", self.identity):
            raise ValueError("Invalid MSIX package identity.")
        if (not self.publisher.startswith("CN=") or len(self.publisher) < 4
                or not self.display_publisher.strip()
                or any(not s.isprintable() for s in (self.publisher, self.display_publisher))):
            raise ValueError("Specify the exact certificate subject and a publisher display name.")
        fields = self.version.split(".")
        if (len(fields) != 4 or fields[0] == "0" or
                any(not re.fullmatch(r"0|[1-9][0-9]{0,4}", n) or int(n) > 65535 for n in fields)):
            raise ValueError("Expected a four-part numeric Windows package version.")

    @property
    def msix(self):
        return f"{self.identity}-{self.arch}-{self.version}.msix"

    @property
    def feed(self):
        return f"{self.identity}-{self.arch}.appinstaller"

    def _attrs(self):
        return dict(Name=self.identity, Publisher=self.publisher, Version=self.version,
                    ProcessorArchitecture=self.arch)

    def manifest(self):
        package = xml.Element("Package", {"xmlns": FOUNDATION, "xmlns:uap": UAP,
            "xmlns:uap10": UAP + "/10", "xmlns:rescap": RESTRICTED,
            "IgnorableNamespaces": "uap uap10 rescap"})
        xml.SubElement(package, "Identity", self._attrs())
        properties = xml.SubElement(package, "Properties")
        for name, val in (("DisplayName", "DANDORI Preview"),
                          ("PublisherDisplayName", self.display_publisher), ("Logo", r"Assets\Store.png")):
            xml.SubElement(properties, name).text = val
        xml.SubElement(xml.SubElement(package, "Resources"), "Resource", Language="en-US")
        xml.SubElement(xml.SubElement(package, "Dependencies"), "TargetDeviceFamily",
                       Name="Windows.Desktop", MinVersion="10.0.22000.0", MaxVersionTested="10.0.26100.0")
        xml.SubElement(xml.SubElement(package, "Capabilities"), "rescap:Capability", Name="runFullTrust")
        app = xml.SubElement(xml.SubElement(package, "Applications"), "Application", {
            "Id": "Dandori", "Executable": "DANDORI.exe",
            "uap10:RuntimeBehavior": "packagedClassicApp", "uap10:TrustLevel": "mediumIL"})
        xml.SubElement(app, "uap:VisualElements", DisplayName="DANDORI Preview",
                       Description="Personal workspace and meeting preparation",
                       BackgroundColor="transparent", Square44x44Logo=r"Assets\Small.png",
                       Square150x150Logo=r"Assets\Medium.png")
        return _serialize(package)

    def descriptor(self):
        root = self.base_url.rstrip("/") + "/"
        feed = xml.Element("AppInstaller", xmlns=INSTALLER, Uri=root + self.feed, Version=self.version)
        xml.SubElement(feed, "MainPackage", Uri=root + self.msix, **self._attrs())
        policy = xml.SubElement(feed, "UpdateSettings")
        xml.SubElement(policy, "OnLaunch", HoursBetweenUpdateChecks="4", ShowPrompt="false")
        xml.SubElement(policy, "AutomaticBackgroundTask")
        return _serialize(feed)


def _sdk(directory: Path | None, arch: str) -> Path:
    if directory:
        choices = [directory.resolve()]
    else:
        kits = Path(os.environ["ProgramFiles(x86)"]) / "Windows Kits" / "10" / "bin"
        versions = [p for p in kits.iterdir() if re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", p.name)]
        choices = [p / arch for p in sorted(versions, reverse=True,
                                            key=lambda path: tuple(map(int, path.name.split("."))))]
    for path in choices:
        if all((path / name).is_file() for name in ("makeappx.exe", "signtool.exe")):
            return path
    raise ValueError("Install the Windows SDK or supply --sdk-dir with its native tools directory.")


def _assets(payload):
    # System.Drawing is part of the Windows PowerShell runtime. The command is
    # static and reads only the approved app icon from the staged desktop.
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    (payload / "Assets").mkdir()
    script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$original = [Drawing.Image]::FromFile((Resolve-Path '_internal/packaging/icon-512.png').Path)
try {
    foreach ($tile in (@{Small=44; Store=50; Medium=150}).GetEnumerator()) {
        $bmp = [Drawing.Bitmap]::new($original, [int]$tile.Value, [int]$tile.Value)
        try { $bmp.Save((Join-Path $PWD ("Assets/" + $tile.Key + ".png")), [Drawing.Imaging.ImageFormat]::Png) }
        finally { $bmp.Dispose() }
    }
} finally { $original.Dispose() }
"""
    subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                   cwd=payload, check=True, timeout=45)


def signing(tool, package: Path, thumbprint, timestamp_url):
    # /sha1 chooses a certificate by thumbprint. File and timestamp digests use SHA-256.
    if not re.fullmatch("[a-fA-F0-9]{40}", thumbprint or ""):
        raise ValueError("Supply the approved signing certificate thumbprint.")
    return [tool, "sign", "/sha1", thumbprint, "/fd", "SHA256", "/tr",
            _https(timestamp_url), "/td", "SHA256", package]


def release(profile: Profile, sdk: Path, desktop: Path, out: Path, thumbprint, timestamp_url, pack_only):
    if out.exists():
        raise FileExistsError("Use a new release directory.")
    tool = sdk / "signtool.exe"
    package = desktop.parent / profile.msix
    if package.exists():
        raise FileExistsError("Release staging path in use.")
    if not pack_only:
        cmd = signing(tool, package, thumbprint, timestamp_url)
    payload = desktop / "DANDORI"
    _assets(payload)
    (payload / "AppxManifest.xml").write_bytes(profile.manifest())
    subprocess.run([sdk / "makeappx.exe", "pack", "/d", payload, "/p", package,
                    "/h", "SHA256", "/no"], check=True)
    if not pack_only:
        subprocess.run(cmd, check=True, timeout=180)
        subprocess.run([tool, "verify", "/pa", "/all", package], check=True, timeout=180)
    out.mkdir()
    if pack_only:
        shutil.move(str(package), str(out / ("UNSIGNED-" + package.name)))
    else:
        shutil.move(str(package), str(out / package.name))
        (out / profile.feed).write_bytes(profile.descriptor())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--identity", default=DEFAULT_ID)
    parser.add_argument("--publisher", required=True)
    parser.add_argument("--display-publisher", required=True)
    parser.add_argument("--version", default=build_desktop.settings.version() + ".0")
    parser.add_argument("--thumbprint")
    parser.add_argument("--timestamp-url")
    parser.add_argument("--sdk-dir", type=Path)
    parser.add_argument("--pack-only", action="store_true", help="Unsigned CI check without an update feed")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Use a Windows build machine.")
    arch = {"win-amd64": "x64", "win-arm64": "arm64"}.get(sysconfig.get_platform())
    if not args.version.startswith(build_desktop.settings.version() + "."):
        parser.error("The first three version components must match DANDORI.")
    if args.pack_only and (args.thumbprint or args.timestamp_url):
        parser.error("--pack-only and signing options are mutually exclusive.")
    profile = Profile(args.base_url, args.publisher, args.display_publisher,
                      args.version, arch, args.identity)
    sdk = _sdk(args.sdk_dir, arch)
    out = args.output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".msix-", dir=out.parent) as tmp:
        desktop = Path(tmp) / "desktop"
        build_desktop.build(desktop, True)
        release(profile, sdk, desktop, out, args.thumbprint, args.timestamp_url, args.pack_only)
    print("Package validation passed. Nothing has been uploaded.")


if __name__ == "__main__":
    main()
