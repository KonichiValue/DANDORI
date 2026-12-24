//! DANDORI's workspace owner. A local pipe carries commands, never SQL,
//! environment credentials, HTTP requests or arbitrary file reads.
mod assistant;
mod backup;
mod board;
mod calendar;
mod connector;
mod delivery;
mod handoff;
mod history;
mod job_write;
mod local_http;
mod merge;
mod oauth;
mod packet;
mod projection;
mod protocol;
mod sync;
mod ticket;
mod today;
mod transfer;
mod transport;
mod views;

use rusqlite::{params, Connection, OpenFlags, OptionalExtension, TransactionBehavior};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    env,
    io::{self, BufRead, Read, Write},
    path::Path,
    time::Duration,
};

type Result<T> = std::result::Result<T, Error>;
#[derive(Debug)]
enum Error {
    Conflict(&'static str),
    Invalid(&'static str),
    Missing,
    Storage,
}
impl From<rusqlite::Error> for Error {
    fn from(_: rusqlite::Error) -> Self {
        Self::Storage
    }
}
impl From<serde_json::Error> for Error {
    fn from(_: serde_json::Error) -> Self {
        Self::Invalid("Invalid workspace data.")
    }
}
impl From<io::Error> for Error {
    fn from(_: io::Error) -> Self {
        Self::Storage
    }
}

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(DIGITS[(b >> 4) as usize] as char);
        out.push(DIGITS[(b & 15) as usize] as char);
    }
    out
}
fn token() -> Result<String> {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).map_err(|_| Error::Storage)?;
    Ok(hex(&bytes))
}
fn digest(obj: &Value) -> String {
    hex(&Sha256::digest(obj.to_string().as_bytes()))
}
fn init(db: &Connection) -> Result<()> {
    db.busy_timeout(Duration::from_secs(5))?;
    db.execute_batch(
        "PRAGMA trusted_schema=OFF; PRAGMA secure_delete=ON; PRAGMA synchronous=FULL;",
    )?;
    match db.query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))? {
        0 => {
            db.execute_batch("PRAGMA journal_mode=WAL;")?;
            db.execute_batch(include_str!("schema.sql"))?;
        }
        1 => {}
        _ => {
            return Err(Error::Invalid(
                "Update DANDORI before opening this workspace.",
            ))
        }
    }
    db.execute_batch(
        "CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY CHECK(id=1), token TEXT);",
    )?;
    let id = token()? + &token()?[..16];
    db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", [id])?;
    Ok(())
}

fn default_prefs() -> Value {
    json!({"role":"custom","ai":"off","interval":5,"alerts":false,"home":true,
        "theme":"system","name":"","quiet":true,"share":false})
}

fn prefs(db: &Connection) -> Result<(i64, Value)> {
    let mut defaults = default_prefs();
    let row = db
        .query_row("SELECT rev,data FROM prefs WHERE id=1", [], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
        })
        .optional()?;
    if let Some((rev, data)) = row {
        let fields: serde_json::Map<String, Value> = serde_json::from_str(&data)?;
        defaults
            .as_object_mut()
            .ok_or(Error::Storage)?
            .extend(fields);
        Ok((rev, defaults))
    } else {
        Ok((0, defaults))
    }
}

fn change(db: &Connection, item: i64, kind: &str, now: i64) -> Result<i64> {
    db.prepare_cached("INSERT INTO journal(item,kind,stamp) VALUES(?,?,?)")?
        .execute(params![item, kind, now])?;
    let seq = db.last_insert_rowid();
    if seq % 256 == 0 {
        db.execute("DELETE FROM journal WHERE seq<?", [seq - 4096])?;
    }
    Ok(seq)
}
fn purge(db: &Connection, src: &str, now: i64, item: Option<i64>) -> Result<()> {
    let mut q = db.prepare_cached(
        "SELECT id,(note<>'' OR previous<>'') FROM records WHERE src=? AND (? IS NULL OR id=?)",
    )?;
    let rows = q
        .query_map(params![src, item, item], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, bool>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (id, keep) in rows {
        if keep {
            let seq = change(db, id, "saved", now)?;
            let data = json!({"title":"Private note from a disconnected source"});
            db.execute("UPDATE records SET src='local',remote=?,data=?,hash=?,seq=?,seen=?,done=0,edit=edit+1,basis='' WHERE id=?",
                params![token()?,data.to_string(),digest(&data),seq,seq,id])?;
        } else {
            change(db, id, "removed", now)?;
            db.execute("DELETE FROM records WHERE id=?", [id])?;
        }
    }
    Ok(())
}

fn apply(db: &Connection, src: &str, records: &[Value], now: i64, initial: bool) -> Result<i64> {
    let mut changed = 0;
    let mut lookup = db.prepare_cached("SELECT id,hash FROM records WHERE src=? AND remote=?")?;
    let mut insert = db.prepare_cached("INSERT INTO records(src,remote) VALUES(?,?)")?;
    let mut update = db.prepare_cached(
        "UPDATE records SET hash=?,data=?,stamp=?,seq=?,seen=?,done=0 WHERE id=?",
    )?;
    for record in records {
        let remote = record["id"]
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or(Error::Missing)?;
        let old = lookup
            .query_row([src, remote], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
            })
            .optional()?;
        if record["deleted"] == true {
            if let Some((id, _)) = old {
                purge(db, src, now, Some(id))?;
                changed += 1;
            }
            continue;
        }
        let rev = record["revision"]
            .as_str()
            .filter(|v| !v.is_empty())
            .ok_or(Error::Missing)?;
        let (id, kind) = if let Some((id, hash)) = old {
            if hash == rev {
                continue;
            }
            if src == "desk" && record["previous_projection"] == hash {
                let seq = change(db, id, "projection", now)?;
                db.execute("UPDATE records SET hash=?,data=?,seq=?,seen=CASE WHEN seen=seq THEN ? ELSE seen END,
                    basis=CASE WHEN basis=hash THEN ? ELSE basis END WHERE id=?",params![rev,record.to_string(),seq,seq,rev,id])?;
                continue;
            }
            (id, "updated")
        } else {
            insert.execute([src, remote])?;
            (db.last_insert_rowid(), "added")
        };
        let seq = change(db, id, kind, now)?;
        update.execute(params![
            rev,
            record.to_string(),
            now,
            seq,
            if initial { seq } else { 0 },
            id
        ])?;
        changed += 1;
    }
    Ok(changed)
}

#[cfg(test)]
fn dispatch(db: &mut Connection, req: &Value) -> Result<Value> {
    dispatch_cached(db, req, &mut projection::BoardCache::default())
}

fn dispatch_cached(
    db: &mut Connection,
    req: &Value,
    cache: &mut projection::BoardCache,
) -> Result<Value> {
    let op = req["op"]
        .as_str()
        .ok_or(Error::Invalid("Missing operation."))?;
    if op == "merge" {
        return merge::run(db, req);
    }
    if op == "delivery" {
        return delivery::transition(req);
    }
    if op == "normalize" {
        return connector::normalize(req);
    }
    if op == "calendar_plan" {
        return calendar::plan(req);
    }
    if op == "protocol" {
        return protocol::handle(req);
    }
    if op == "packet" {
        return packet::request(req);
    }
    if op == "shadow" {
        return projection::refresh(db, req, cache);
    }
    if op == "commit_job" {
        return job_write::commit(db, req, cache);
    }
    let read = (op == "today" && today::read_only(req))
        || matches!(
            op,
            "hello"
                | "evidence"
                | "review_packet"
                | "backup"
                | "snapshot"
                | "detail"
                | "ticket_view"
                | "calendar_minutes"
                | "handoff"
                | "job_target"
                | "signature"
                | "preferences"
                | "due"
                | "connection"
                | "active"
        );
    let tx = db.transaction_with_behavior(if read {
        TransactionBehavior::Deferred
    } else {
        TransactionBehavior::Immediate
    })?;
    if let Some(expected) = req.get("expected_board") {
        let actual = tx
            .query_row("SELECT signature FROM shadow WHERE id=1", [], |r| {
                r.get::<_, String>(0)
            })
            .optional()?;
        if *expected != json!(actual) {
            return Err(Error::Conflict(
                "Board changed. Checking again automatically.",
            ));
        }
    }
    let data = match op {
        "today" => today::run(&tx, req, cache)?,
        "hello" => {
            json!({"protocol":2,"identity":tx.query_row("SELECT token FROM identity WHERE id=1",[],|r|r.get::<_,String>(0))?})
        }
        "preferences" => json!(prefs(&tx)?),
        "active" => json!(tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM sources WHERE expires>?)",
            [req["now"].as_i64().ok_or(Error::Missing)?],
            |r| r.get::<_, bool>(0)
        )?),
        "connection" => json!(tx
            .query_row(
                "SELECT label,generation FROM sources
            WHERE account=?1 AND (?2 IS NULL OR feature=?2) LIMIT 1",
                params![
                    req["account"].as_str().ok_or(Error::Missing)?,
                    req["feature"].as_str()
                ],
                |r| Ok(json!({"label":r.get::<_,String>(0)?,"generation":r.get::<_,String>(1)?}))
            )
            .optional()?),
        "due" => json!(sync::due(&tx)?),
        "signature" => json!(tx
            .query_row("SELECT signature FROM shadow WHERE id=1", [], |r| r
                .get::<_, String>(0))
            .optional()?),
        "evidence" => views::evidence(&tx, req)?,
        "review_packet" => {
            // Build the reviewed packet in the evidence read transaction. Never
            // accept a role or a replacement record from the webview.
            let mut review = views::evidence(&tx, req)?;
            let packet = packet::request(&json!({
                "record": review[2], "role": review[1]["role"], "question": req["question"]
            }))?;
            review.as_array_mut().ok_or(Error::Storage)?.push(packet);
            review
        }
        "backup" => backup::create(&tx)?,
        "detail" => projection::detail_cached(&tx, req, cache)?,
        "handoff" => handoff::read(&tx, req, cache)?,
        "job_target" => job_write::target(&tx, req, cache)?,
        "ticket_view" => ticket::read(&tx, req, cache)?,
        "calendar_minutes" => ticket::minutes(&tx, req, cache)?,
        "configure" | "edit" | "snapshot" => views::run(&tx, op, req)?,
        "schedule" | "claim" | "finish" | "remove" | "connect" | "pause_account" => {
            sync::run(&tx, op, req)?
        }
        _ => return Err(Error::Invalid("Unknown workspace operation.")),
    };
    tx.commit()?;
    Ok(data)
}

fn response(result: Result<Value>) -> Value {
    match result {
        Ok(value) => Value::Object([("ok".into(), value)].into_iter().collect()),
        Err(Error::Conflict(msg)) => json!({"conflict":msg}),
        Err(Error::Invalid(msg)) => json!({"invalid":msg}),
        Err(Error::Missing) => json!({"missing":true}),
        Err(Error::Storage) => json!({"storage":true}),
    }
}

const MAX: u64 = 160 * 1024 * 1024;
fn serve(path: &Path) -> Result<()> {
    if path.file_name() != Some("workspace.sqlite3".as_ref())
        || !path.is_absolute()
        || !path.is_file()
        || path.is_symlink()
        || path.parent().is_none_or(|p| p.is_symlink())
    {
        return Err(Error::Storage);
    }
    let mut db = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    init(&db)?;
    let mut cache = projection::BoardCache::default();
    let mut reader = io::stdin().lock();
    let mut writer = io::stdout().lock();
    let mut buf = Vec::new();
    loop {
        buf.clear();
        if reader.by_ref().take(MAX + 1).read_until(b'\n', &mut buf)? == 0 {
            return Ok(());
        }
        if buf.len() as u64 > MAX || buf.last() != Some(&b'\n') {
            return Err(Error::Storage);
        }
        let before = db.total_changes();
        let mut reply = response(
            serde_json::from_slice(&buf)
                .map_err(Error::from)
                .and_then(|r| dispatch_cached(&mut db, &r, &mut cache)),
        );
        // Signal only after dispatch committed successfully. Rolled-back
        // SQLite statements may also move total_changes.
        if reply.get("ok").is_some() && before != db.total_changes() {
            reply["committed"] = Value::Bool(true);
        }
        let mut out = serde_json::to_vec(&reply)?;
        if out.len() as u64 >= MAX {
            return Err(Error::Storage);
        }
        out.push(b'\n');
        writer.write_all(&out)?;
        writer.flush()?;
        if buf.capacity() > 1024 * 1024 {
            buf = Vec::new();
        }
    }
}
fn main() {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() == 1 && args[0] == "--describe" {
        let mut assets = Sha256::new();
        for bytes in [
            include_bytes!("../../../core/static/workspace.html").as_slice(),
            include_bytes!("../../../core/static/workspace.css").as_slice(),
            include_bytes!("../../../core/static/workspace.js").as_slice(),
            include_bytes!("../../../core/static/workspace-themes.css").as_slice(),
            include_bytes!("../../../core/static/ticket.css").as_slice(),
            include_bytes!("../../../core/static/ticket.js").as_slice(),
            include_bytes!("../../../core/static/kraken.css").as_slice(),
            include_bytes!("../../../core/static/sakura.css").as_slice(),
            include_bytes!("../../../core/static/ukiyoe.css").as_slice(),
            include_bytes!("../../../core/static/christmas.css").as_slice(),
        ] {
            assets.update(bytes);
        }
        // Only hash the host adapters. A managed checkout can retain its
        // plugins and private state, but a mixed pipe protocol is unsafe.
        let mut host = Sha256::new();
        for bytes in [
            include_bytes!("../../../core/native_store.py").as_slice(),
            include_bytes!("../../../core/native_http.py").as_slice(),
            include_bytes!("../../../core/workspace_app.py").as_slice(),
            include_bytes!("../../../core/connector_auth.py").as_slice(),
            include_bytes!("../../../core/connector_http.py").as_slice(),
            include_bytes!("../../../core/calendar_sync.py").as_slice(),
            include_bytes!("../../../core/serve_ai.py").as_slice(),
            include_bytes!("../../../core/credential_store.py").as_slice(),
        ] {
            host.update(Sha256::digest(bytes));
        }
        let version = env!("CARGO_PKG_VERSION")
            .split('-')
            .next()
            .unwrap_or_default();
        println!(
            "{}",
            json!({"protocol":1, "version":version, "build":env!("CARGO_PKG_VERSION"),
                   "host":hex(&host.finalize()), "assets":hex(&assets.finalize())})
        );
        return;
    }
    if args.len() == 2 && (args[0] == "--transfer-export" || args[0] == "--transfer-restore") {
        std::process::exit(transfer::run(
            Path::new(&args[1]),
            args[0] == "--transfer-restore",
        ));
    }
    if args.len() == 1 && args[0] == "--http" {
        std::process::exit(local_http::run());
    }
    if args.len() == 1 && args[0] == "--oauth" {
        std::process::exit(oauth::run());
    }
    if args.len() == 1 && args[0] == "--transport" {
        std::process::exit(transport::run());
    }
    if args.len() == 1 && args[0] == "--ask" {
        std::process::exit(assistant::run());
    }
    if args.len() != 2 || args[0] != "--store" || serve(Path::new(&args[1])).is_err() {
        std::process::exit(1);
    }
}
