"""Offline app checks on an exported, Developer ID signed native Mac app."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

import package
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import native_runtime


def verify(app, team):
    if sys.platform != "darwin":
        raise ValueError("Run on a Mac with Xcode")
    worker, _ = native_runtime.verify_app(app, team)
    engine = worker.with_name("DANDORI")
    if engine.is_symlink() or not engine.is_file():
        raise ValueError("The native service helper is missing")
    for path in (app, engine, worker, app / native_runtime.VAULT):
        native_runtime._check(["/usr/bin/codesign", "--verify", "--strict", "-R=" +
                               native_runtime._requirement(team), str(path)])
        details = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=4", str(path)],
                                 check=True, capture_output=True).stderr
        if b"(runtime)" not in details or b"Authority=Developer ID Application:" not in details:
            raise ValueError("Hardened Developer ID signature required on every executable")
    # A valid outer signature alone does not prove a hardened interpreter can
    # actually load all of its frozen native dependencies.
    package.verify_engine(engine)
    print("Verified native release identity, trusted launch, persistence and managed attachment")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--team", required=True)
    args = parser.parse_args()
    verify(args.app.absolute(), args.team)
