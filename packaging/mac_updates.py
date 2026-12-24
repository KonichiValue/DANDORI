#!/usr/bin/env python3
"""Prepare a *fresh copy* with Sparkle 2 before Developer ID signing and notarisation."""
from __future__ import annotations

import argparse
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from release_updates import STANDALONE_ID, configuration  # noqa: E402


def prepare(app, framework, destination, feed, public_key):
    config = configuration(feed, public_key)
    if (app.suffix != ".app" or framework.name != "Sparkle.framework" or destination.suffix != ".app"
            or destination.exists() or destination.is_symlink()):
        raise ValueError("Supply the built app, official Sparkle.framework and a new .app destination.")
    if (app.is_symlink() or not app.is_dir() or framework.is_symlink()
            or any(destination.resolve().is_relative_to(src.resolve()) for src in (app, framework))):
        raise ValueError("Stage the update outside the original application and framework.")
    contents = app / "Contents"
    info = contents / "Info.plist"
    if (contents.is_symlink() or info.is_symlink() or (contents / "Frameworks").is_symlink()
            or (contents / "MacOS/dandori-store").exists()):
        raise ValueError("Use an unmodified standalone desktop preview.")
    properties = plistlib.loads(info.read_bytes())
    if (not isinstance(properties, dict) or properties.get("CFBundleIdentifier") != STANDALONE_ID
            or any(k in properties for k in config)):
        raise ValueError("Only an unconfigured standalone preview may use this update channel.")
    with (framework/"Resources/Info.plist").open("rb") as f:
        lib = plistlib.load(f)
    version = tuple(map(int, lib["CFBundleShortVersionString"].split(".")[:2]))
    if lib.get("CFBundleIdentifier") != "org.sparkle-project.Sparkle" or version < (2, 11) or version[0] != 2:
        raise ValueError("Use a reviewed Sparkle 2 release with signed appcast and bundle checks.")
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(framework)], check=True)
    # A failed copy or bridge build must leave the original untouched and
    # the destination absent so retrying cannot package a partial release.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".updates-") as tmp:
        staged = Path(tmp) / destination.name
        shutil.copytree(app, staged, symlinks=True)
        frameworks = staged / "Contents/Frameworks"
        frameworks.mkdir(exist_ok=True)
        bridge = frameworks / "DandoriUpdates.dylib"
        if bridge.is_symlink() or bridge.exists():
            raise ValueError("This app already contains an update bridge.")
        shutil.copytree(framework, frameworks / "Sparkle.framework", symlinks=True)
        subprocess.run(["/usr/bin/clang", "-fobjc-arc", "-framework", "AppKit", "-dynamiclib",
                        "-install_name", "@rpath/DandoriUpdates.dylib",
                        str(Path(__file__).with_name("update_bridge.m")), "-o", str(bridge)], check=True)
        properties.update(config)
        (staged / "Contents/Info.plist").write_bytes(plistlib.dumps(properties))
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        staged.rename(destination)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for field in ("app","framework","destination"):
        p.add_argument("--"+field, type=Path, required=True)
    p.add_argument("--feed", required=True)
    p.add_argument("--public-key", required=True)
    prepare(**vars(p.parse_args()))
    print("Prepared for signing. This copy must be signed, notarised and stapled before distribution.")

