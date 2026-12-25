#!/usr/bin/env python3
"""Keep a copy of the board before anything writes it.

`state/board.json` is the only durable file here and it is not in git, so a
sweep that decides a ticket no longer belongs to the owner can take a week of
numbered work with it and leave nothing to read back. That has happened: a
reassignment in Asana dropped a whole ticket, and the only way back was the
rendered pages and the scratch scripts a sweep had left in a temp folder.

So every agent run takes a copy first. Small file, stdlib only, forty deep,
which is a fortnight of runs at three a day.

    python3 keep.py refresh
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import settings

ROOT = settings.REPO
BOARD = settings.STATE_DIR / "board.json"
HISTORY = settings.STATE_DIR / "history"
DEEP = 40


def _direct(path: Path) -> bool:
    junction = getattr(os.path, "isjunction", None)
    return not path.is_symlink() and not (junction and junction(path))


def keep(why: str = "run") -> Path | None:
    """Copy the board aside, named for the time and what is about to run."""
    if not _direct(BOARD) or not _direct(HISTORY):
        raise ValueError("Check the board and recovery directory before saving.")
    if not BOARD.exists():
        return None
    HISTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe = "".join(c for c in why if c.isalnum() or c in "-_") or "run"
    # Consecutive checklist clicks can land within the same second. Never
    # overwrite the only copy from before the first click.
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    with tempfile.NamedTemporaryFile(dir=HISTORY, prefix=".pending-", delete=False) as tmp:
        pending = Path(tmp.name)
    suffix = pending.name.removeprefix(".pending-")
    out = HISTORY / f"board-{stamp}-{safe}-{suffix}.json"
    try:
        shutil.copyfile(BOARD, pending)
        pending.replace(out)
    finally:
        pending.unlink(missing_ok=True)
    # Keep legacy second-resolution snapshots. Exclude unrelated files,
    # and retain this copy even when the device clock moved backwards.
    old = sorted(p for p in HISTORY.glob("board-*.json")
                 if p != out and _direct(p) and p.is_file()
                 and re.fullmatch(r"board-[0-9]{8}-[0-9]{6}-.+\.json", p.name))
    for path in old[:max(0, len(old) + 1 - DEEP)]:
        if not _direct(HISTORY):
            raise ValueError("The recovery directory changed during the save.")
        path.unlink(missing_ok=True)
    return out


if __name__ == "__main__":
    kept = keep(sys.argv[1] if len(sys.argv) > 1 else "run")
    print(f"kept {kept.relative_to(ROOT)}" if kept else "no board to keep")
