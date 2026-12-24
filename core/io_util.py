#!/usr/bin/env python3
"""Safe local I/O primitives shared across DANDORI Core.

Centralizes four patterns that previously had subtle races or permission bugs:
- `atomic_write_text` / `atomic_write_bytes`: unique sibling temp file created
  atomically at `0o600` (or caller-specified mode) and swapped with `os.replace`,
  preventing both same-PID thread collisions and world-readable state files.
- `file_lock`: POSIX flock or Windows byte-range lock context manager.
- `parse_iso`: Python 3.9-compatible ISO-8601 parser handling trailing `Z` and
  consistent timezone normalization.
- `CachedJson`: thread-safe `(inode, mtime_ns, size)`-keyed JSON reader so hot polls
  and repeated renders avoid redundant disk parses.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


if os.name == "nt":
    import msvcrt
else:
    import fcntl


def ensure_private_dir(path: Path, mode: int = 0o700) -> Path:
    """Create `path` if missing and tighten its permissions to owner-only."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> Path:
    """Atomically write `data` to `path` with explicit POSIX permissions.

    Uses `tempfile.mkstemp` in `path.parent` so concurrent threads in the same
    process never collide on a shared `.<pid>.tmp` filename, and sets `mode`
    explicitly before `os.replace()` so umask cannot leave private state files
    world-readable.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.chmod(tmp_name, mode)
        # On Windows a dashboard reader may briefly hold an open handle
        # without FILE_SHARE_DELETE. Keep the swap atomic and retry briefly.
        for attempt in range(6):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(.01 * (2 ** attempt))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def atomic_write_text(
    path: Path,
    text: str,
    mode: int = 0o600,
    encoding: str = "utf-8",
) -> Path:
    """Atomically write UTF-8 text to `path` with explicit POSIX permissions."""
    return atomic_write_bytes(path, text.encode(encoding), mode=mode)


def lock_fd(fd: int, blocking: bool = True) -> None:
    """Lock an open descriptor until it closes. The caller owns the descriptor."""
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    # Keep the lock beyond the PID bytes. Windows denies overlapping I/O
    # even when a reader only wants the PID. Locking past EOF is supported.
    orig = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 65536, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "Lock in use") from exc
                time.sleep(.05)
    finally:
        os.lseek(fd, orig, os.SEEK_SET)


def unlock_fd(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 65536, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def file_lock(
    path: Path,
    *,
    blocking: bool = True,
    metadata: str = "",
) -> Iterator[int]:
    """Hold an exclusive OS lock on `path`.

    Raises `BlockingIOError` when `blocking=False` and another process holds
    the lock. Writes optional diagnostic `metadata` inside the locked file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        lock_fd(fd, blocking)
        acquired = True
        if metadata:
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, metadata.encode("utf-8"))
            except OSError:
                pass
        yield fd
    finally:
        try:
            if acquired:
                unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def parse_iso(raw: Any, default_tz: Any = None) -> datetime | None:
    """Parse an ISO-8601 timestamp safely on Python 3.9+.

    Python 3.9/3.10 `datetime.fromisoformat()` rejects a trailing `Z`. This
    normalizes `Z` to `+00:00`, accepts a space date/time separator, and when
    `default_tz` is supplied returns an aware datetime in `default_tz`.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if len(text) > 10 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if default_tz is not None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        else:
            dt = dt.astimezone(default_tz)
    elif dt.tzinfo is not None and dt.utcoffset() is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class CachedJson:
    """Thread-safe `(inode, mtime_ns, size)`-keyed JSON loader for a single file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._stamp: tuple[int, int, int] | None = None
        self._value: Any = None

    def load(self, default: Any = None, *, copy_value: bool = True) -> Any:
        try:
            st = self.path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            with self._lock:
                self._stamp = None
                self._value = None
            return copy.deepcopy(default) if copy_value else default
        with self._lock:
            if self._stamp == stamp:
                return copy.deepcopy(self._value) if copy_value else self._value
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return copy.deepcopy(default) if copy_value else default
        with self._lock:
            self._stamp = stamp
            self._value = parsed
        return copy.deepcopy(parsed) if copy_value else parsed

    def invalidate(self) -> None:
        with self._lock:
            self._stamp = None
            self._value = None
