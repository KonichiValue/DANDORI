"""Thin adapter for the packaged Rust workspace owner.

The service binds a store to one private directory. Neither incoming HTTP
requests nor connector payloads select executable paths, databases or SQL.
A worker failure rejects the pending operation. Only a subsequent request
can start a replacement, so a write with a lost reply is never replayed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import weakref

import io_util
from workspace_store import Store, Conflict, encode, validate_prefs

_LIMIT = 160 * 1024 * 1024


def _exchange(child, requests):
    try:
        while True:
            job = requests.get()
            if job is None:
                return
            wire, reply = job
            try:
                child.stdin.write(wire)
                child.stdin.flush()
                line = child.stdout.readline(_LIMIT + 1)
                if not line.endswith(b"\n") or len(line) > _LIMIT:
                    raise OSError("Invalid storage response.")
                reply.put(json.loads(line))
                # A long-lived idle connection should retain no board or drafts.
                del job, wire, reply, line
            except (OSError, ValueError, RecursionError):
                reply.put(None)
                return
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        child.stdout.close()
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _stop(requests, thread):
    requests.put(None)
    thread.join(timeout=6)


class NativeStore:
    backend = "rust"
    _signature = staticmethod(Store._signature)

    def __init__(self, directory: Path):
        self._binary = Path(sys._dandori_store)
        if not self._binary.is_absolute() or self._binary.is_symlink() or not self._binary.is_file():
            raise OSError("Missing native storage engine.")
        if directory.is_symlink():
            raise OSError("Invalid workspace directory.")
        io_util.ensure_private_dir(directory)
        self.path = directory / "workspace.sqlite3"
        self.desk_prefs = io_util.CachedJson(directory / "prefs.json")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        if self.path.is_symlink() or not self.path.is_file():
            raise OSError("Invalid workspace location.")
        if os.name != "nt":
            self.path.chmod(0o600)
        self._file = self.path.stat()
        self._lock = threading.Lock()
        self._changes = threading.Condition(self._lock)
        self._observed = None
        self._closer = None
        self._closed = False
        self.delivery_cursor = 0
        self.identity = None
        with self._lock:
            self._start()

    def _start(self):
        env = {k: v for k, v in os.environ.items() if k.upper() in
               {"WINDIR", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL"}}
        self._child = subprocess.Popen([str(self._binary), "--store", str(self.path.parent.resolve() / self.path.name)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=self._binary.parent, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._requests = queue.SimpleQueue()
        thread = threading.Thread(target=_exchange, args=(self._child, self._requests),
                                  daemon=True, name="dandori-sqlite")
        thread.start()
        self._closer = weakref.finalize(self, _stop, self._requests, thread)
        try:
            hello = self._request("hello", {})
            identity = hello["identity"]
            if hello.get("protocol") != 2:
                raise OSError("The desktop app and its storage engine are different versions.")
            if (not re.fullmatch("[0-9a-f]{48}", identity)
                    or self.identity is not None and self.identity != identity):
                raise OSError("The workspace changed. Reopen DANDORI.")
            self.identity = identity
        except BaseException:
            self._closer()
            raise

    def close(self):
        with self._lock:
            self._closed = True
            self._changes.notify_all()
            if self._closer:
                self._closer()

    def _request(self, op, fields):
        message = encode(dict(fields, op=op)).encode() + b"\n"
        if len(message) > _LIMIT:
            raise ValueError("Workspace data exceeds the size limit.")
        reply = queue.SimpleQueue()
        self._requests.put((message, reply))
        try:
            result = reply.get(timeout=25)
        except queue.Empty:
            self._child.kill()
            result = None
        if not isinstance(result, dict):
            self._closer()
            raise OSError("Workspace connection interrupted. Check the saved result.")
        if "ok" in result:
            if result.get("committed"):
                self._observed = None
                self._changes.notify_all()
            elif (op == "snapshot" or op == "today" and fields["body"]["action"] == "state") and (
                    result["ok"]["seq"] != self._observed):
                self._observed = result["ok"]["seq"]
                self._changes.notify_all()
            return result["ok"]
        if "conflict" in result:
            raise Conflict(result["conflict"])
        if "invalid" in result:
            raise ValueError(result["invalid"])
        if "missing" in result:
            raise KeyError("Missing record field.")
        raise OSError("Workspace storage unavailable.")

    def _call(self, op, **fields):
        with self._lock:
            if self._closed or self.path.is_symlink() or not os.path.samestat(self._file, self.path.stat()):
                raise OSError("The workspace changed. Reopen DANDORI.")
            if not self._closer.alive or self._child.poll() is not None:
                self._closer()
                self._start()
            return self._request(op, fields)

    def delivery_changed(self):
        # Delivery receipts have no SQLite sequence. Wake even on a calendar-
        # only change so the next verified read refreshes the freshness label.
        with self._changes:
            self.delivery_cursor += 1
            self._changes.notify_all()

    def wait_after(self, seq, timeout=20, *, delivery=None):
        # No database handle, worker, or update lock is held during the wait.
        # A commit between the snapshot and the subscription wakes immediately.
        with self._changes:
            return self._changes.wait_for(
                lambda: self._observed != seq or self._closed or
                (delivery is not None and delivery != self.delivery_cursor), timeout)

    def evidence(self, item):
        return self._call("evidence", item=item, expected_board=self._board_signature())

    def calendar_plan(self, **fields):
        return self._call("calendar_plan", **fields)

    def calendar_minutes(self, signature, **fields):
        return self._call("calendar_minutes", expected_board=signature, **fields)

    def protocol(self, **fields):
        return self._call("protocol", **fields)

    def packet(self, record, role, question):
        return self._call("packet", record=record, role=role, question=question)

    def review_packet(self, item, question):
        return self._call("review_packet", item=item, question=question, expected_board=self._board_signature())

    def job_target(self, number):
        path = self.path.with_name("board.json")
        self.shadow(path)
        signature = self._board_signature()
        if not signature:
            raise Conflict("Waiting for the latest board.")
        return signature, self._call("job_target", expected_board=signature, number=number)

    def commit_job(self, signature, number, *, reason="tick", **changes):
        import settings
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        statuses = list(settings.asana_status_field().get("options") or {})
        self._call("commit_job", expected_board=signature, number=number, statuses=statuses,
                   reason=reason, backup_stamp=stamp, **changes)
        self.delivery_changed()

    def merge_board(self, **fields):
        receipt = self._call("merge", **fields)
        if receipt["published"]:
            self.delivery_changed()
        return receipt

    def delivery(self, **fields):
        return self._call("delivery", **fields)

    def normalize(self, rows):
        return self._call("normalize", rows=rows)

    def current_preferences(self):
        return self._call("preferences")

    def has_active_checks(self, now):
        return self._call("active", now=now)

    def connection(self, account, feature=None):
        return self._call("connection", account=account, feature=feature)

    def schedule(self, now, capacity):
        result = self._call("schedule", now=now, capacity=capacity)
        return result["jobs"], result["next"]

    def next_check(self):
        return self._call("due")

    def _board_signature(self):
        path = self.path.parent / "board.json"
        return self._signature(path) if path.is_file() else None

    def handoff(self, focus, draft, mode, portable):
        signature = self._board_signature()
        if not signature:
            raise Conflict("Waiting for a verified copy of the delivery board.")
        for attempt in range(2):
            try:
                return self._call("handoff", expected_board=signature, focus=focus,
                                  draft=draft, mode=mode, portable=portable)
            except Conflict:
                if attempt or signature != self._board_signature():
                    raise
                self.shadow(self.path.parent / "board.json")

    def ticket_view(self, signature, ref, today, room=None, offset=0):
        return self._call("ticket_view", expected_board=signature, ref=ref, today=today, room=room, offset=offset)

    def verified(self):
        return self._call("signature") == self._board_signature()

    def today(self, body, now, **context):
        action = body["action"]
        guard = {}
        if action in ("state", "detail", "packet", "ask", "confirm", "done", "note", "undo"):
            guard["expected_board"] = self._board_signature()
        if action == "state":
            context["deliveryCursor"] = self.delivery_cursor
        try:
            result = self._call("today", body=body, now=now, **context, **guard)
        except Conflict:
            # A conflict is an explicit rollback. Only a stale projection can
            # be retried, never an interrupted write or a newer action.
            if (not guard.get("expected_board") or guard["expected_board"] != self._board_signature()
                    or self.verified()):
                raise
            self.shadow(self.path.parent / "board.json")
            result = self._call("today", body=body, now=now, **context, **guard)
        return self._expand(result) if action == "state" else result

    def verified_snapshot(self, after):
        # The worker verifies the projection inside the same transaction that
        # reads the delta. A changed file needs one fresh projection at most.
        for attempt in range(2):
            sig = self._board_signature()
            try:
                data = self._snapshot(after, -1, expected_board=sig)
            except Conflict:
                if attempt:
                    raise
                self.shadow(self.path.parent / "board.json")
                continue
            if self._board_signature() == sig:
                return data
            break
        raise Conflict("The board changed during sync. Checking again automatically.")

    def configure(self, data, rev, now):
        return self._call("configure", data=validate_prefs(data), rev=rev, now=now)

    def edit(self, action, body, now):
        guard = {"expected_board": self._board_signature()} if action in ("note", "done", "undo") else {}
        return self._call("edit", action=action, body=body, now=now, **guard)

    def connect(self, cfg, feature, label, result, expected, now):
        return self._call("connect", cfg=cfg, feature=feature, label=label,
                          result=result, expected=expected, now=now)

    def remove(self, src, generation, now):
        return self._call("remove", src=src, generation=generation, now=now)

    def pause_account(self, account, now):
        return self._call("pause_account", account=account, now=now)

    def claim(self, now, src=None):
        return self._call("claim", now=now, src=src)

    def finish(self, job, now, result=None, error=None):
        failure = None if error is None else {"code": getattr(error, "code", "incomplete"),
                                             "retry_after": getattr(error, "retry_after", 0)}
        ref = {k: job[k] for k in ("id", "generation", "lease", "feature")}
        return self._call("finish", job=ref, now=now, result=result, error=failure)

    def shadow(self, path):
        import settings
        if path != self.path.parent / "board.json" and path.resolve() != self.path.parent / "board.json":
            raise OSError("Different workspace.")
        sig = self._signature(path) if path.is_file() else None
        expected = self._call("signature")
        if expected == sig:
            return
        if not sig or path.stat().st_size > 64 * 1024 * 1024:
            raise Conflict("Waiting for a verified copy of the delivery board.")
        # Rust opens only the board beside its database. Never put a whole
        # board, including drafts, through the command pipe on every edit.
        if path.is_symlink():
            raise Conflict("Waiting for a verified copy of the delivery board.")
        guard = {}
        if os.name == "nt":
            import hashlib
            with path.open("rb") as handle:
                guard["content_hash"] = hashlib.file_digest(handle, "sha256").hexdigest()
            if self._signature(path) != sig:
                raise Conflict("The board changed during sync. Checking again automatically.")
        statuses = list(settings.asana_status_field().get("options") or {})
        self._call("shadow", signature=sig, expected=expected, statuses=statuses, now=int(time.time()), **guard)
        if self._signature(path) != sig:
            raise Conflict("The board changed during sync. Checking again automatically.")

    def backup(self, target):
        name = self._call("backup", expected_board=self._board_signature())
        if not re.fullmatch(r"\.backup-[0-9a-f]{32}\.sqlite3", name):
            raise OSError("Invalid backup response.")
        temporary = self.path.with_name(name)
        try:
            # The desktop command always saves beside the workspace. Link
            # atomically so two concurrent saves never replace each other.
            if temporary.is_symlink() or not temporary.is_file():
                raise OSError("Invalid backup file.")
            os.link(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def snapshot(self, after=0, *, limit=-1):
        return self._snapshot(after, limit)

    def _snapshot(self, after, limit, **guard):
        return self._expand(self._call("snapshot", after=after, limit=limit, compact=True, **guard))

    @staticmethod
    def _expand(result):
        if "columns" in result:
            fields = result.pop("columns")
            if any(len(row) != len(fields) for row in result["items"]):
                raise ValueError("Unexpected snapshot row length")
            result["items"] = [dict(zip(fields, row)) for row in result["items"]]
        return result

    def detail(self, item, *, with_drafts=False):
        path = self.path.parent / "board.json"
        sig = self._signature(path) if with_drafts and path.is_file() else None
        return self._call("detail", item=item, with_drafts=with_drafts, signature=sig)
