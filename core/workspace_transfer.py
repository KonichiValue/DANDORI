"""Offline encrypted transfer. Quit DANDORI on both computers before use.

Run python core/workspace_transfer.py export <file> on the original computer
and python core/workspace_transfer.py restore <file> in a fresh checkout.
A bundled app accepts the same commands after --transfer.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

import board
import io_util
import settings
from workspace_store import DEFAULTS, Store, delivery_theme, digest, encode, validate_prefs

_LIMIT = 64 * 1024 * 1024
_VERSION = "dandori-transfer-2"
_PREVIOUS = "dandori-transfer-1"


def _fernet():
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        raise ValueError("Use the desktop build or install the cryptography package for transfer.") from None
    return Fernet, InvalidToken


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Select a regular file.")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Workspace transfer exceeds the size limit.")
    return raw


def _snapshot(state: Path) -> dict:
    """Export typed records only. Remote evidence must be reauthorised on the target."""
    classic = state / "board.json"
    data = {"format": _VERSION, "board": None, "prefs": dict(DEFAULTS), "records": []}
    if classic.exists():
        data["board"] = json.loads(_read(classic, _LIMIT))
    path = state / "workspace.sqlite3"
    if path.exists():
        store = Store(state, readonly=True)
        with store.open() as db:
            rev, data["prefs"] = Store.preferences(db)
            if not rev and classic.exists():
                data["prefs"]["theme"] = "desk"
            for r in db.execute("SELECT * FROM records ORDER BY id"):
                local = r["src"] == "local"
                desk = r["src"] == "desk"
                if not local and not (r["note"] or r["previous"] or (desk and r["done"])):
                    continue
                if desk and not store.mirror_current(db):
                    raise ValueError("Open Today to reconcile the delivery board before transferring.")
                data["records"].append({
                    "id": r["id"], "done": bool(r["done"]), "note": r["note"],
                    "previous": r["previous"], "stamp": r["stamp"],
                    "title": json.loads(r["data"])["title"] if local else "Note from a previous connection",
                    "stale": (not local and not desk) or r["basis"] != r["hash"],
                    "job": r["remote"] if desk else "",
                    "revision": r["hash"] if desk else "",
                })
    elif data["board"] is None:
        raise ValueError("No workspace to transfer.")
    if data["prefs"]["theme"] == "desk" or (classic.exists() and not path.exists()):
        data["prefs"]["theme"] = delivery_theme(io_util.CachedJson(state / "prefs.json"))
    data["prefs"].update(interval=0, ai="off", share=False, alerts=False, home=True)
    return data


def _validate(data):
    if (not isinstance(data, dict) or set(data) != {"format", "prefs", "board", "records"}
            or data["format"] not in (_VERSION, _PREVIOUS) or not isinstance(data["records"], list)):
        raise ValueError("Unsupported transfer format.")
    if data["board"] is not None:
        if not isinstance(data["board"], dict) or board.check(data["board"]):
            raise ValueError("Invalid legacy board.")
    validate_prefs(data["prefs"])
    if data["prefs"]["theme"] == "desk":
        data["prefs"]["theme"] = "system"
    data["prefs"].update(interval=0, ai="off", share=False, alerts=False, home=True)
    seen = set()
    jobs = set()
    for row in data["records"]:
        if data["format"] == _PREVIOUS and isinstance(row, dict):
            if "job" in row or "revision" in row:
                raise ValueError("Invalid older transfer.")
            row.update(job="", revision="")
        if (not isinstance(row, dict)
                or set(row) != {"id", "title", "done", "stamp", "note", "previous", "stale", "job", "revision"}
                or not isinstance(row["job"], str) or not isinstance(row["revision"], str)
                or bool(row["job"]) != bool(row["revision"])
                or (row["job"] and (len(row["job"]) > 64 or len(row["revision"]) != 64 or row["job"] in jobs))
                or type(row["id"]) is not int or not 0 < row["id"] < 2**53 or row["id"] in seen
                or type(row["stamp"]) is not int or not 0 <= row["stamp"] < 2**53
                or type(row["done"]) is not bool or type(row["stale"]) is not bool
                or not isinstance(row["title"], str) or not 0 < len(row["title"]) <= 500
                or any(not isinstance(row[f], str) or len(row[f]) > 20000 for f in ("note", "previous"))):
            raise ValueError("Invalid task or note.")
        seen.add(row["id"])
        if row["job"]:
            jobs.add(row["job"])


def _native(state: Path, *, raw: bytes | None = None) -> bytes:
    """The encryption key never enters the native worker or its environment."""
    worker = Path(sys._dandori_store)
    if (not worker.is_absolute() or worker.is_symlink() or not worker.is_file()
            or state.is_symlink() or state.parent.is_symlink()):
        raise ValueError("Check the native installation and workspace path.")
    restore = raw is not None
    if not restore:
        board_path = state / "board.json"
        prefs_path = state / "prefs.json"
        if board_path.is_symlink() or prefs_path.is_symlink():
            raise ValueError("Check the workspace files before transferring.")
        sig = Store._signature(board_path) if board_path.is_file() else None
        theme = delivery_theme(io_util.CachedJson(prefs_path))
        raw = encode({"signature": sig, "theme": theme}).encode("utf-8")
    action = "--transfer-restore" if restore else "--transfer-export"
    try:
        reply = subprocess.run([str(worker), action, str(state.resolve())],
                               input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env={k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}},
                               cwd=worker.parent, timeout=120,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ValueError("Workspace transfer timed out. No destination was published.") from None
    if reply.returncode == 2 and 0 < len(reply.stdout) <= 200:
        raise ValueError(reply.stdout.decode("utf-8", errors="replace"))
    if (reply.returncode or (restore and reply.stdout != b"ok")
            or (not restore and not reply.stdout.startswith(b"{"))):
        raise ValueError("The native workspace transfer failed. Check the installed version.")
    return reply.stdout


def _native_restore(state: Path, raw: bytes) -> None:
    from native_store import NativeStore
    _native(state, raw=raw)
    # Bind the shadow to the actual platform's file identity, including
    # Windows' file index. A failed check discards the entire staging area.
    board_path = state / "board.json"
    if board_path.is_file():
        with contextlib.closing(NativeStore(state)) as owner:
            owner.shadow(board_path)
            if not owner.verified():
                raise ValueError("Restored board failed verification.")


def export_file(state: Path, path: Path) -> str:
    Fernet, _ = _fernet()
    if getattr(sys, "_dandori_store", None):
        raw = _native(state)
    else:
        data = _snapshot(state)
        _validate(data)
        raw = encode(data).encode()
    if len(raw) > _LIMIT:
        raise ValueError("Workspace exceeds the 64 MiB transfer limit.")
    key = Fernet.generate_key()
    encrypted = Fernet(key).encrypt(raw)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return key.decode("ascii")


def _import(data, state):
    now = int(time.time())
    store = Store(state)
    store.configure(data["prefs"], 0, now)
    with store.open(write=True) as db:
        for row in data["records"]:
            if row["job"]:
                continue
            key = "import-" + str(row["id"])
            record = {"title": row["title"], "id": key}
            rev = digest(record)
            record["revision"] = rev
            seq = db.execute("INSERT INTO journal(item,kind,stamp) VALUES(?,?,?)",
                             (row["id"], "import", now)).lastrowid
            db.execute("""INSERT INTO records(id,src,remote,hash,data,stamp,seq,seen,done,note,basis,edit,previous)
                          VALUES(?, 'local', ?,?,?,?,?,?,?,?,?,?,?)""",
                       (row["id"], key, rev, encode(record), row["stamp"], seq, seq, row["done"],
                        row["note"], "" if row["stale"] else rev, bool(row["previous"]), row["previous"]))
    if data["board"] is not None:
        target = state / "board.json"
        io_util.atomic_write_text(target, encode(data["board"]))
        store.shadow(target)
    with store.open(write=True) as db:
        for row in data["records"]:
            if not row["job"]:
                continue
            current = db.execute("SELECT hash,data FROM records WHERE src='desk' AND remote=?",
                                 (row["job"],)).fetchone()
            if not current or row["revision"] not in (current["hash"], json.loads(current["data"])["previous_projection"]):
                raise ValueError("A saved edit does not match its original delivery job.")
            result = db.execute("""UPDATE records SET note=?,previous=?,done=?,basis=?,edit=1
                                   WHERE src='desk' AND remote=? AND hash=?""",
                                (row["note"], row["previous"], row["done"],
                                 "" if row["stale"] else current["hash"], row["job"], current["hash"]))
            if result.rowcount != 1:
                raise ValueError("A saved edit does not match its original delivery job.")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Restored workspace failed validation.")


def restore_file(client: Path, path: Path, key: str):
    """Stage a verified workspace privately. Never merge an imported database or run its SQL."""
    if client.exists() or client.is_symlink():
        raise FileExistsError("Restore requires a new workspace. No existing data was changed.")
    Fernet, InvalidToken = _fernet()
    try:
        raw = Fernet(key.encode("ascii")).decrypt(_read(path, _LIMIT * 4 // 3 + 2048))
    except (ValueError, InvalidToken):
        raise ValueError("Transfer key or file is invalid.") from None
    if len(raw) > _LIMIT:
        raise ValueError("Transfer exceeds the supported size.")
    native = getattr(sys, "_dandori_store", None)
    if not native:
        data = json.loads(raw)
        _validate(data)
    client.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".transfer-", dir=client.parent) as tmp:
        state = Path(tmp) / "state"
        if native:
            _native_restore(state, raw)
        else:
            _import(data, state)
        client.mkdir(mode=0o700)
        try:
            state.rename(client / "state")
        except BaseException:
            client.rmdir()
            raise


def main(argv=None, *, managed_state: Path | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "restore"))
    parser.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("Open an interactive terminal. Do not pipe the key or redirect the output.")
    try:
        if not getattr(sys, "frozen", False) and not getattr(sys, "_dandori_store", None):
            import native_runtime
            native_runtime.activate()
        with contextlib.ExitStack() as stack:
            if hasattr(sys, "_dandori_home"):
                stack.enter_context(io_util.file_lock(Path(sys._dandori_home) / "desktop.lock", blocking=False))
            if args.action == "export":
                state = managed_state or settings.STATE_DIR
                if not state.is_dir() or state.is_symlink() or (state / "board.lock").is_symlink():
                    raise ValueError("Check the workspace location before transferring.")
                stack.enter_context(io_util.file_lock(state / "board.lock", blocking=False))
                key = export_file(state, args.file)
                print("Save this one-time transfer key separately in a password manager.")
                print(key)
                print("The encrypted file contains private work. Keep the old device paused.")
            else:
                if managed_state is not None:
                    raise FileExistsError("Restore requires a fresh workspace. The managed desk is unchanged.")
                restore_file(settings.CLIENT_DIR, args.file, getpass.getpass("Transfer key: ").strip())
                print("Restored. Reconnect your accounts and confirm the data before resuming sync.")
    except BlockingIOError:
        parser.error("Quit DANDORI and retry.")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error) as exc:
        parser.error(str(exc) if type(exc) is ValueError or isinstance(exc, FileExistsError)
                     else "Transfer failed. Check the file and destination.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
