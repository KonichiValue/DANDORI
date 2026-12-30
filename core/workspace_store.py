"""One local SQLite store per workspace. No remote I/O inside transactions."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import random
import secrets
import sqlite3
import time
from datetime import datetime

import io_util

DEFAULTS = {"role": "custom", "ai": "off", "interval": 5, "alerts": False,
            "home": True, "theme": "system", "name": "", "quiet": True, "share": False}
DESK_THEMES = ("plain", "kraken", "ukiyoe", "ai", "sakura", "christmas", "koke", "sumi", "yoru")
THEMES = ("system", "light", "dark", "sheep", "desk", *DESK_THEMES)
ROLES = ("cdl", "ce", "custom")
ASSISTANTS = ("off", "claude-desktop", "claude-code", "codex", "cursor", "grok-build", "chatgpt")
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS prefs(id INTEGER PRIMARY KEY CHECK(id=1), rev INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS sources(
 id TEXT PRIMARY KEY, account TEXT, feature TEXT, label TEXT, config TEXT, generation TEXT,
 cursor TEXT, checked INTEGER, due INTEGER, failures INTEGER DEFAULT 0, error TEXT DEFAULT '',
 lease TEXT, expires INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0,
 UNIQUE(account, feature));
CREATE TABLE IF NOT EXISTS records(
 id INTEGER PRIMARY KEY AUTOINCREMENT, src TEXT, remote TEXT, hash TEXT, data TEXT,
 stamp INTEGER, seq INTEGER, seen INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
 note TEXT DEFAULT '', basis TEXT DEFAULT '', edit INTEGER DEFAULT 0, previous TEXT DEFAULT '',
 UNIQUE(src,remote));
CREATE INDEX IF NOT EXISTS activity ON records(seq);
CREATE TABLE IF NOT EXISTS journal(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, item INTEGER, kind TEXT, stamp INTEGER);
CREATE TABLE IF NOT EXISTS shadow(id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT, data BLOB);
PRAGMA user_version=1;
COMMIT;
"""


def delivery_theme(cache):
    prefs = cache.load(default={}, copy_value=False)
    name = prefs.get("desk-theme") if isinstance(prefs, dict) else None
    return name if name in DESK_THEMES else "plain"


class Conflict(ValueError):
    pass


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(obj):
    return hashlib.sha256(encode(obj).encode()).hexdigest()


def validate_prefs(data):
    if (not isinstance(data, dict) or set(data) - {"textSize"} != set(DEFAULTS)
            or data.get("textSize", "standard") not in ("small", "standard", "large")
            or data["role"] not in ROLES or data["ai"] not in ASSISTANTS
            or data["theme"] not in THEMES
            or type(data["interval"]) is not int or data["interval"] not in (0, 2, 5, 15, 30)
            or not isinstance(data["name"], str) or len(data["name"]) > 80
            or any(type(data[k]) is not bool for k in ("home", "alerts", "quiet", "share"))):
        raise ValueError("Check workspace preferences.")
    return data


def _change(db, item, kind, now):
    return db.execute("INSERT INTO journal(item,kind,stamp) VALUES(?,?,?)",
                      (item, kind, now)).lastrowid


def _purge(db, src, now, item=None):
    # Keep only locally authored notes and explicitly remove any prior evidence.
    for row in db.execute("SELECT id,note,previous FROM records WHERE src=? AND (? IS NULL OR id=?)", (src, item, item)).fetchall():
        i = row["id"]
        if row["note"] or row["previous"]:
            seq = _change(db, i, "saved", now)
            clean = {"title": "Private note from a disconnected source"}
            db.execute("""UPDATE records SET src='local',remote=?,data=?,hash=?,seq=?,seen=?,
                          done=0,edit=edit+1,basis='' WHERE id=?""",
                       (secrets.token_hex(16), encode(clean), digest(clean), seq, seq, i))
        else:
            _change(db, i, "removed", now)
            db.execute("DELETE FROM records WHERE id=?", (i,))


def _apply(db, src, rows, now, initial=False):
    changed = 0
    for record in rows:
        key = record["id"]
        old = db.execute("SELECT id,hash FROM records WHERE src=? AND remote=?", (src, key)).fetchone()
        if record.get("deleted"):
            if old:
                _purge(db, src, now, old["id"])
                changed += 1
            continue
        rev = record["revision"]
        if (old and src == "desk" and record.get("previous_projection") == old["hash"]
                and rev != old["hash"]):
            # First upgrade of an existing summary. Keep archives, note bases and
            # read markers. A new projection alone isn't an incoming update.
            i = old["id"]
            seq = _change(db, i, "projection", now)
            db.execute("""UPDATE records SET hash=?,data=?,seq=?,
                       seen=CASE WHEN seen=seq THEN ? ELSE seen END,
                       basis=CASE WHEN basis=hash THEN ? ELSE basis END WHERE id=?""",
                       (rev, encode(record), seq, seq, rev, i))
            continue
        if old and old["hash"] == rev:
            continue
        if old:
            i = old["id"]
        else:
            i = db.execute("INSERT INTO records(src,remote) VALUES(?,?)", (src, key)).lastrowid
        seq = _change(db, i, "updated" if old else "added", now)
        db.execute("""UPDATE records SET hash=?,data=?,stamp=?,seq=?,seen=?,done=0
                      WHERE id=?""", (rev, encode(record), now, seq, seq if initial else 0, i))
        changed += 1
    return changed


class Store:
    def __init__(self, directory: Path, *, readonly=False):
        self.readonly = readonly
        self.desk_prefs = io_util.CachedJson(directory / "prefs.json")
        self.path = directory / "workspace.sqlite3"
        if self.path.is_symlink():
            raise OSError("Invalid workspace location")
        if readonly:
            if directory.is_symlink() or not self.path.is_file():
                raise OSError("No workspace available")
            return
        io_util.ensure_private_dir(directory)
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise ValueError("Update DANDORI before opening this workspace.")
            if version == 0:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
            # An opaque UI continuity marker. Never infer identity from a port,
            # a display name, or the sequence counter of a restored workspace.
            db.execute("CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY CHECK(id=1), token TEXT)")
            db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (secrets.token_hex(24),))
            self.identity = db.execute("SELECT token FROM identity WHERE id=1").fetchone()[0]
        if os.name != "nt":
            self.path.chmod(0o600)

    @contextmanager
    def open(self, *, write=False):
        if self.readonly and (write or self.path.is_symlink() or self.path.parent.is_symlink()):
            raise OSError("Workspace unavailable for this operation")
        target = self.path.absolute().as_uri() + "?mode=ro" if self.readonly else self.path
        db = sqlite3.connect(target, timeout=5, isolation_level=None, uri=self.readonly)
        db.row_factory = sqlite3.Row
        try:
            if self.readonly:
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("Workspace version is unsupported")
            else:
                db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def preferences(db):
        row = db.execute("SELECT * FROM prefs").fetchone()
        return (row["rev"], {**DEFAULTS, **json.loads(row["data"])}) if row else (0, dict(DEFAULTS))

    def evidence(self, item):
        with self.open() as db:
            rev, prefs = self.preferences(db)
            if prefs["ai"] == "off" or not self.mirror_current(db):
                raise Conflict("Review current evidence and assistant settings.")
            row = db.execute("""SELECT r.hash,r.edit,r.src,coalesce(s.feature,'work') AS feature,r.data
                              FROM records r LEFT JOIN sources s ON r.src=s.id
                              WHERE r.id=? AND (r.src IN ('desk','local') OR (s.error='' AND s.blocked=0))""",
                             (item,)).fetchone()
            if not row:
                raise Conflict("Check the latest evidence before asking.")
            data = json.loads(row["data"])
            record = {k: data[k] for k in ("title","text","author","updated_at","status") if k in data}
            record.update(id=item, revision=row["hash"], edit=row["edit"], source=row["src"], feature=row["feature"])
            return rev, {"role":prefs["role"], "ai":prefs["ai"]}, record

    def current_preferences(self):
        with self.open() as db:
            return self.preferences(db)

    def connection(self, account, feature=None):
        with self.open() as db:
            return db.execute("""SELECT label,generation FROM sources
                WHERE account=? AND (? IS NULL OR feature=?) LIMIT 1""", (account,feature,feature)).fetchone()

    def has_active_checks(self, now):
        with self.open() as db:
            return bool(db.execute("SELECT 1 FROM sources WHERE expires>? LIMIT 1", (now,)).fetchone())

    def schedule(self, now, capacity):
        if type(capacity) is not int or not 1 <= capacity <= 3:
            raise ValueError("Invalid number of available readers.")
        # The deadline and the leases must describe one committed state,
        # even when a manual sync or a second window is competing for work.
        with self.open(write=True) as db:
            jobs = []
            due = self._next_check(db)
            while due is not None and due <= now and len(jobs) < capacity:
                job = self._claim(db, now, None)
                if not job:
                    break
                jobs.append(job)
                due = self._next_check(db)
            return jobs, due

    def _next_check(self, db):
        if not self.preferences(db)[1]["interval"]:
            return None
        return db.execute("""SELECT min(max(CASE WHEN lease IS NULL THEN due ELSE expires END,retry))
                             FROM sources WHERE blocked=0""").fetchone()[0]

    def next_check(self):
        with self.open() as db:
            return self._next_check(db)

    def verified(self):
        with self.open() as db:
            return self.mirror_current(db)

    def verified_snapshot(self, after):
        self.shadow(self.path.parent / "board.json")
        if not self.verified():
            raise Conflict("Waiting for a verified copy of the delivery board.")
        return self.snapshot(after)

    def configure(self, data, rev, now):
        validate_prefs(data)
        with self.open(write=True) as db:
            old, before = self.preferences(db)
            if old != rev:
                raise Conflict("Settings changed in another window. Reopen settings.")
            db.execute("INSERT OR REPLACE INTO prefs VALUES(1,?,?)", (rev+1, encode(data)))
            if before["interval"] != data["interval"]:
                db.execute("UPDATE sources SET due=? WHERE blocked=0", (now,))
            _change(db, 0, "settings", now)

    def edit(self, action, body, now):
        with self.open(write=True) as db:
            if action == "add":
                title = body.get("title")
                if not isinstance(title, str) or not 0 < len(title.strip()) <= 500:
                    raise ValueError("Enter a task up to 500 characters.")
                item = {"title": title.strip(), "id": secrets.token_hex(16)}
                item["revision"] = digest(item)
                _apply(db, "local", [item], now, initial=True)
                return
            if action == "review":
                ids = body.get("ids")
                through = body.get("through")
                if type(through) is not int or not 0 <= through < 2**63:
                    raise ValueError("Missing change number.")
                if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
                    raise ValueError("Select up to 500 updates.")
                for item in ids:
                    if type(item) is not int or not 0 < item < 2**63:
                        raise ValueError("Invalid update.")
                    if db.execute("UPDATE records SET seen=seq WHERE id=? AND seq<=? AND seen<>seq AND done=0",
                                  (item, through)).rowcount:
                        _change(db, item, "read", now)
                return
            if action == "read":
                if type(body.get("through")) is not int or not 0 <= body["through"] < 2**63:
                    raise ValueError("Missing change number.")
                db.execute("UPDATE records SET seen=seq WHERE seq<=? AND seen<>seq", (body["through"],))
                _change(db, 0, "read", now)
                return
            i = body.get("id")
            row = db.execute("SELECT * FROM records WHERE id=?", (i,)).fetchone()
            if not row or row["edit"] != body.get("edit") or row["hash"] != body.get("revision"):
                raise Conflict("A newer version is available. Compare the changes before saving.")
            seq = _change(db, i, action, now)
            if action == "done":
                db.execute("UPDATE records SET done=1-done,edit=edit+1,seq=?,seen=? WHERE id=?", (seq, seq, i))
            elif action in ("note", "undo"):
                note = body.get("note") if action == "note" else row["previous"]
                if not isinstance(note, str) or len(note) > 20000:
                    raise ValueError("Keep notes under 20,000 characters.")
                db.execute("""UPDATE records SET previous=note,note=?,basis=?,edit=edit+1,
                              seq=?,seen=? WHERE id=?""", (note, row["hash"] if action == "note" else "",
                                                           seq, seq, i))
            else:
                raise ValueError("Invalid action.")

    def connect(self, cfg, feature, label, result, expected, now):
        src = cfg["id"] + "." + feature
        if result.get("complete") is not True:
            raise ValueError("The source returned an incomplete result.")
        with self.open(write=True) as db:
            old = db.execute("SELECT * FROM sources WHERE id=?", (src,)).fetchone()
            if (old["generation"] if old else None) != expected:
                raise Conflict("Connection changed. Review the source again.")
            if old:
                _purge(db, src, now)
            _, prefs = self.preferences(db)
            db.execute("""INSERT OR REPLACE INTO sources(id,account,feature,label,config,generation,
                cursor,checked,due) VALUES(?,?,?,?,?,?,?,?,?)""",
                       (src, cfg["id"], feature, label, encode(cfg), secrets.token_hex(16),
                        result.get("cursor"), now, now+prefs["interval"]*60))
            _apply(db, src, result["items"], now, initial=True)
            if feature in ("meetings", "calendar") and prefs["interval"]:
                delay = self._meeting_delay(db, now, 60 * prefs["interval"])
                if feature == "calendar":
                    self._wake_meeting_checks(db, now, delay)
                else:
                    db.execute("UPDATE sources SET due=? WHERE id=?", (now + delay, src))
            _change(db, 0, "connected", now)

    def remove(self, src, generation, now):
        with self.open(write=True) as db:
            row = db.execute("SELECT * FROM sources WHERE id=? AND generation=?", (src, generation)).fetchone()
            if not row:
                raise Conflict("Connection changed. Check Settings.")
            _purge(db, src, now)
            db.execute("DELETE FROM sources WHERE id=?", (src,))
            _change(db, 0, "disconnected", now)
            if not db.execute("SELECT 1 FROM sources WHERE account=?", (row["account"],)).fetchone():
                return json.loads(row["config"])
        return None

    def pause_account(self, account, now):
        """No cursor or cached provider evidence may follow a change of identity."""
        with self.open(write=True) as db:
            rows = db.execute("SELECT id FROM sources WHERE account=?", (account,)).fetchall()
            for (src,) in rows:
                _purge(db, src, now)
                db.execute("""UPDATE sources SET generation=?,blocked=1,error='auth',lease=NULL,
                              expires=0,cursor=NULL,checked=NULL WHERE id=?""", (secrets.token_hex(16), src))
                _change(db, 0, "paused", now)

    def claim(self, now, src=None):
        with self.open(write=True) as db:
            return self._claim(db, now, src)

    def _claim(self, db, now, src):
        _, prefs = self.preferences(db)
        if not src and not prefs["interval"]:
            return None
        row = db.execute("""SELECT * FROM sources WHERE expires<=? AND retry<=?
          AND ((? IS NULL AND (due<=? OR lease IS NOT NULL) AND blocked=0) OR (id=? AND NOT (blocked=1 AND checked IS NULL))) ORDER BY due,id LIMIT 1""",
                         (now, now, src, now, src)).fetchone()
        if not row:
            return None
        lease = secrets.token_hex(16)
        db.execute("UPDATE sources SET expires=?,lease=? WHERE id=?", (now+180, lease, row["id"]))
        _change(db, 0, "running", now)
        return dict(row, lease=lease)

    def finish(self, job, now, result=None, error=None):
        with self.open(write=True) as db:
            src = job["id"]
            row = db.execute("SELECT * FROM sources WHERE id=? AND lease=? AND generation=? AND expires>?",
                             (src, job["lease"], job["generation"], now)).fetchone()
            if not row:
                return 0
            if error or not result or result.get("complete") is not True:
                code = getattr(error, "code", "incomplete")
                retry = max(0, getattr(error, "retry_after", 0))
                # Rebuild a rejected checkpoint once, then back off on repeated failures.
                wait = retry
                if code != "cursor" or row["cursor"] is None:
                    wait = max(retry, min(3600, 30 * 2**min(7, row["failures"]))) + random.randint(0, 10)
                blocked = code in ("auth", "schema", "config", "permission")
                if code in ("permission", "auth"):
                    _purge(db, src, now)
                db.execute("""UPDATE sources SET failures=failures+1, error=?, blocked=?, due=?,
                              retry=?, expires=0,lease=NULL,
                              cursor=CASE WHEN ? THEN NULL ELSE cursor END WHERE id=?""",
                           (code, blocked, now+wait, now+retry, code in ("auth","permission","cursor"), src))
                _change(db, 0, "failed", now)
                return 0
            count = _apply(db, src, result["items"], now, initial=row["checked"] is None)
            _, prefs = self.preferences(db)
            seconds = 60 * (prefs["interval"] or 30)
            if row["feature"] in ("meetings", "calendar") and prefs["interval"]:
                delay = self._meeting_delay(db, now, seconds)
                if row["feature"] == "calendar" and delay < seconds:
                    self._wake_meeting_checks(db, now, delay)
                seconds = delay
            db.execute("""UPDATE sources SET checked=?,due=?,cursor=?,failures=0,error='',blocked=0,
                        expires=0,retry=0,lease=NULL WHERE id=?""",
                       (now, now+seconds, result.get("cursor"), src))
            _change(db, 0, "checked", now)
            db.execute("DELETE FROM journal WHERE seq<(SELECT max(seq)-4096 FROM journal)")
            return count

    @staticmethod
    def _wake_meeting_checks(db, now, delay):
        db.execute("""UPDATE sources SET due=min(due,?)
                      WHERE feature='meetings' AND blocked=0 AND error=''""", (now + delay,))

    @staticmethod
    def _meeting_delay(db, now, seconds):
        # Match the native scheduler. Import order does not tell us when a
        # meeting ended, and an event beyond the first page can still be next.
        for end, in db.execute("""SELECT json_extract(data,'$.ends_at') FROM records
                WHERE src IN (SELECT id FROM sources WHERE feature='calendar')
                AND lower(coalesce(json_extract(data,'$.status'),'')) NOT IN ('cancelled','canceled')"""):
            if not isinstance(end, str):
                continue
            try:
                timestamp = datetime.fromisoformat(end.replace("Z", "+00:00"))
                if not timestamp.tzinfo:
                    continue
                age = now - timestamp.timestamp()
            except (ValueError, OverflowError, OSError):
                continue
            if -seconds <= age <= 1800:
                seconds = min(seconds, math.ceil(120 - age) if age < 120 else 300)
            elif 1800 < age <= 14400:
                seconds = min(seconds, 900)
            if seconds == 1:
                break
        return seconds

    @staticmethod
    def _signature(path):
        stat = path.stat()
        return f"2:{stat.st_mtime_ns}:{stat.st_size}:{stat.st_ino}"

    def _board_signature(self):
        path = self.path.parent / "board.json"
        return self._signature(path) if path.is_file() else None

    def ticket_view(self, signature, ref, today, room=None, offset=0):
        import delivery_view
        import zlib
        with self.open() as db:
            row = db.execute("SELECT data FROM shadow WHERE id=1 AND signature=?", (signature,)).fetchone()
            if not row:
                raise Conflict("Board changed. Checking again automatically.")
        return delivery_view.project(json.loads(zlib.decompress(row[0])), ref, today, room, offset)

    def mirror_current(self, db):
        path = self.path.parent / "board.json"
        row = db.execute("SELECT signature FROM shadow").fetchone()
        if not row:
            return not path.exists()
        return path.is_file() and self._signature(path) == row[0]

    def shadow(self, path):
        """Capture the exact, validated existing board. JSON remains its sole writer."""
        import board
        import zlib

        if not path.exists():
            return
        sig = self._signature(path)
        with self.open() as db:
            if db.execute("SELECT 1 FROM shadow WHERE signature=?", (sig,)).fetchone():
                return
        raw = path.read_bytes()
        data = json.loads(raw)
        if board.check(data):
            raise ValueError("The existing board needs attention before it can be mirrored.")
        rows = []
        for ticket in data.get("tickets", []):
            for job in ticket.get("items", []):
                if not board.is_open(job):
                    continue
                row = {"id": str(job["id"]), "title": job.get("title") or ticket.get("title_en") or "Open job",
                       "text": job.get("where_it_stands") or ticket.get("where_it_stands") or "",
                       "status": board.job_state(job), "ref": ticket.get("ref") or "",
                       "url": ticket.get("asana_url") or ""}
                row["previous_projection"] = digest(row)
                drafts = board.drafts(job)
                row["draft_count"] = sum(board.unsent(d) for d in drafts) if row["status"] in ("todo","hold") else 0
                # Never duplicate message bodies in the list or an assistant packet.
                row["revision"] = digest([row, drafts, job.get("steps")])
                rows.append(row)
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError("Duplicate job IDs in current board.")
        compressed = zlib.compress(raw, 1)
        with self.open(write=True) as db:
            if sig != self._signature(path):
                raise Conflict("The board changed during sync. Checking again automatically.")
            old = db.execute("SELECT signature FROM shadow").fetchone()
            if old and old["signature"] == sig:
                return
            known = {r["id"] for r in rows}
            for key, in db.execute("SELECT remote FROM records WHERE src='desk'"):
                if key not in known:
                    rows.append({"id": key, "deleted": True})
            now = int(time.time())
            _apply(db, "desk", rows, now, not old)
            db.execute("INSERT OR REPLACE INTO shadow VALUES(1,?,?)", (sig, compressed))
            if zlib.decompress(db.execute("SELECT data FROM shadow").fetchone()[0]) != raw:
                raise ValueError("Board verification failed.")
            _change(db, 0, "mirror", now)

    def snapshot(self, after=0, *, limit=-1):
        with self.open() as db:
            # Separate indexed lookups avoid scanning the journal on idle polls.
            low, seq = db.execute("SELECT (SELECT min(seq) FROM journal), (SELECT max(seq) FROM journal)").fetchone()
            seq = seq or 0
            if after and after == seq:
                return {"seq": seq, "same": True}
            reset = not after or after < (low or 0) or after > seq
            start = 0 if reset else after
            rev, prefs = self.preferences(db)
            srcs = [dict(r) for r in db.execute("""SELECT id,label,feature,account,generation,checked,due,
                expires,blocked,error,retry FROM sources ORDER BY label,id""")]
            records = []
            for r in db.execute("""SELECT id,src,remote,hash,stamp,seq,seen,done,edit,length(note) AS note,basis,data
                                    FROM records WHERE seq>? ORDER BY seq DESC LIMIT ?""", (start, limit)):
                data = json.loads(r["data"])
                records.append({"id": r["id"], "source": r["src"], "title": data["title"][:500],
                                "revision": r["hash"], "summary": data.get("text", "")[:250],
                                "author": data.get("author", ""), "date": data.get("starts_at", ""),
                                "status": data.get("status", ""), "seq": r["seq"], "stamp": r["stamp"],
                                "done": bool(r["done"]), "seen": r["seen"], "edit": r["edit"],
                                "has_note": bool(r["note"]), "stale": bool(r["note"] and r["basis"] != r["hash"]),
                                "draft_count": data.get("draft_count", 0) if r["src"] == "desk" else 0,
                                "job": r["remote"] if r["src"] == "desk" else ""})
            removed = [i for i, in db.execute("SELECT item FROM journal WHERE seq>? AND kind='removed'", (start,))]
            seen = []
            if not reset:
                # Acknowledgements can race new changes in another window.
                if db.execute("SELECT 1 FROM journal WHERE seq>? AND kind='read' AND item=0", (start,)).fetchone():
                    seen = [i for i, in db.execute("SELECT id FROM records WHERE seen=seq ORDER BY id")]
                else:
                    seen = [i for i, in db.execute("""SELECT id FROM records WHERE id IN
                        (SELECT item FROM journal WHERE seq>? AND kind='read') AND seen=seq ORDER BY id""", (start,))]
            return {"seq": seq, "reset": reset, "rev": rev, "prefs": prefs, "sources": srcs,
                    "items": records, "removed": removed, "seen": seen}

    def detail(self, item, *, with_drafts=False):
        with self.open() as db:
            r = db.execute("""SELECT records.*,sources.feature,sources.error,sources.checked
                              FROM records LEFT JOIN sources ON sources.id=records.src
                              WHERE records.id=?""", (item,)).fetchone()
            if not r:
                raise Conflict("This item is no longer available.")
            data = json.loads(r["data"])
            data.pop("previous_projection", None)
            if with_drafts and r["src"] == "desk":
                import board
                import zlib
                if not self.mirror_current(db):
                    raise Conflict("Delivery board changed. Reopen this item.")
                if data.get("draft_count"):
                    raw = db.execute("SELECT data FROM shadow WHERE id=1").fetchone()[0]
                    _, job = board.by_id(json.loads(zlib.decompress(raw)), r["remote"])
                    data["drafts"] = [
                        dict(number=n, target=d.get("target"), link=d.get("link"), language=d.get("language"),
                             en=d.get("body_en") or d.get("body"),
                             **({"step":d["step"]} if type(d.get("step")) is int and 0 < d["step"] <= len(job.get("steps") or []) else {}),
                             ja=d.get("body_ja"), **({"ruby": d["body_ruby"]} if d.get("body_ruby") else {}))
                        for n, d in enumerate(board.drafts(job), 1) if board.unsent(d)
                    ]
            return dict(data, id=item, revision=r["hash"], source=r["src"],
                        feature=r["feature"] or "work", error=r["error"], checked=r["checked"],
                        note=r["note"], stale=bool(r["note"] and r["basis"] != r["hash"]),
                        edit=r["edit"], can_undo=bool(r["edit"]), prior=r["previous"])

    def backup(self, target):
        """Create a private SQLite snapshot. No credentials are stored in this DB."""
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        try:
            copy = sqlite3.connect(target)
            try:
                with self.open() as db:
                    db.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Backup integrity check failed.")
            finally:
                copy.close()
        except Exception:
            target.unlink(missing_ok=True)
            raise

