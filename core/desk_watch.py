"""Coalesce delivery file replacements into local wake-ups, never data.

A single observer per server watches the directory, not the original inodes.
Each client still compares its own rendered revisions. No watcher runs a
connector, reads a draft, or holds a render or storage lock while waiting.
"""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import select
import socket
import threading


def _signature(path):
    try:
        st = path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size
    except OSError:
        return None


class DeskWatch:
    files = ("board.json", "calendar.json", "calendar-seen.json", "scout-seen.json",
             "prefs.json", "sync-activity.json", "asks.json")

    def __init__(self, directory: Path, on_change):
        self.directory = directory if callable(directory) else lambda: directory
        self.on_change = on_change
        self.condition = threading.Condition()
        self.slots = threading.BoundedSemaphore(3)
        self.closed = threading.Event()
        self.generation = 0
        self.previous = self._sample()
        self.thread = threading.Thread(target=self._run, daemon=True, name="desk-watch")
        self.reader, self.writer = socket.socketpair()

    def _sample(self):
        directory = self.directory()
        return tuple(_signature(directory / name) for name in self.files)

    def _check(self):
        latest = self._sample()
        old = self.previous
        if old == latest:
            return
        self.previous = latest
        with self.condition:
            self.generation += 1
            self.condition.notify_all()
        if latest[:-1] != old[:-1]:  # Conversations are local to the desk.
            self.on_change(board_changed=latest[0] != old[0])

    def _native(self):
        # On macOS atomic renames signal the parent. Recheck periodically for
        # in-place external edits and coalesced events after laptop sleep.
        directory = self.directory()
        fd = os.open(directory, os.O_RDONLY)
        try:
            with closing(select.kqueue()) as queue:
                changes = [
                    select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                  fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME),
                    select.kevent(self.reader, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD),
                ]
                queue.control(changes, 0, 0)
                while not self.closed.is_set():
                    self._check()
                    if directory != self.directory():
                        raise OSError("Workspace moved")
                    events = queue.control(None, 2, 5)
                    if any(e.filter == select.KQ_FILTER_READ for e in events):
                        break
                    if any(e.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME) for e in events):
                        raise OSError("Replaced workspace directory")
                    if events:
                        self.closed.wait(0.035)  # collapse one multi-file commit
        finally:
            os.close(fd)

    def _run(self):
        native = hasattr(select, "kqueue")
        while not self.closed.is_set():
            if native:
                try:
                    self._native()
                    return
                except OSError:
                    # First setup can rename or replace the watched directory.
                    # Poll during the gap, then arm a fresh vnode descriptor.
                    self._check()
                    self.closed.wait(0.5)
            else:
                self._check()
                self.closed.wait(1 if self.previous[0] is not None else 5)

    def wait(self, after, timeout=15):
        if type(after) is not int or not 0 <= after < 2**63:
            return 400, {"error": "Invalid revision."}
        if not self.slots.acquire(blocking=False):
            return 429, {"error": "Use periodic checks."}
        try:
            with self.condition:
                self.condition.wait_for(lambda: self.generation != after or self.closed.is_set(), timeout)
                return 200, {"changed": self.generation != after}
        finally:
            self.slots.release()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.closed.set()
        with self.condition:
            self.condition.notify_all()
        self.writer.close()
        self.thread.join()
        self.reader.close()
