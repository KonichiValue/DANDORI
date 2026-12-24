"""Client-free, checksum-pinned Sparkle framework for the native Mac bundle."""
from __future__ import annotations
import hashlib
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FEED = "https://github.com/KonichiValue/DANDORI/releases/latest/download/dandori-appcast.xml"
ACCOUNT = "app.dandori.native.updates"
# Channel identity is public. The matching signing key stays in the Mac Keychain.
PUBLIC_KEY = "l1s2xTGxrQA/u1lQidh8Vb6HorPBNqur/AeaLe0bAZw="
RELEASE = "2.11.1"
SHA256 = "d1ab0b72bb04127d1bc3c530a65521a69399149c772d18937e4b5a18a73ade98"


def embed(contents, archive, public_key=None):
    """Only consume a verified upstream distribution, never a prebuilt client bundle."""
    sys.path.insert(0, str(ROOT / "core"))
    from release_updates import configuration
    if (archive.is_symlink() or not archive.is_file() or archive.stat().st_size > 32 * 1024**2
            or hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256):
        raise ValueError("Expected the approved Sparkle release archive.")
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        subprocess.run(["/usr/bin/tar","-xf",str(archive.absolute()),"-C",temp],check=True)
        framework = folder/"Sparkle.framework"
        subprocess.run(["/usr/bin/codesign","--verify","--strict","--deep",str(framework)],check=True)
        info = plistlib.loads((framework/"Resources/Info.plist").read_bytes())
        if (info["CFBundleShortVersionString"] != RELEASE or
                info["CFBundleIdentifier"] != "org.sparkle-project.Sparkle"):
            raise ValueError("Sparkle metadata mismatch")
        if public_key is None:
            public_key = subprocess.check_output(
                [str(folder/"bin/generate_keys"), "--account", ACCOUNT, "-p"],
                text=True, timeout=60, stdin=subprocess.DEVNULL).strip()
            if public_key != PUBLIC_KEY:
                raise ValueError("The release Keychain does not match the DANDORI update channel.")
        config = configuration(FEED, public_key)
        destination = contents/"Frameworks/Sparkle.framework"
        shutil.copytree(framework, destination, symlinks=True)
        shutil.copyfile(folder/"LICENSE", contents/"Resources/Sparkle-LICENSE.txt")
        # Xcode must subsequently sign every nested executable with Developer ID.
        base = destination/"Versions/B"
        for nested in (base/"XPCServices/Downloader.xpc",base/"XPCServices/Installer.xpc",
                       base/"Autoupdate",base/"Updater.app",destination):
            subprocess.run(["/usr/bin/codesign","--force","--options","runtime","--sign","-",
                            str(nested)],check=True)
        subprocess.run(["/usr/bin/codesign","--verify","--deep","--strict",str(destination)],check=True)
        return config
