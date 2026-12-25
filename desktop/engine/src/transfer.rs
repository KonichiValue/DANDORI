//! A one-shot, offline worker. The only wire data is a typed transfer over
//! inherited pipes. Fernet stays in the launcher, so the worker never sees a
//! key, an external file path, or a database supplied by the transfer.
use crate::{apply, board, change, digest, init, prefs, projection, views, Error, Result};
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs::{self, OpenOptions},
    io::{self, IsTerminal, Read, Write},
    path::Path,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const VERSION: &str = "dandori-transfer-2";
const PREVIOUS: &str = "dandori-transfer-1";
const LIMIT: usize = 64 * 1024 * 1024;
const SAFE_INTEGER: i64 = 1 << 53;
const INVALID: Error = Error::Invalid("Invalid task or note.");
const FORMAT: Error = Error::Invalid("Unsupported transfer format.");
const BIG: Error = Error::Invalid("Workspace exceeds the 64 MiB transfer limit.");
const CHANGED: Error =
    Error::Conflict("Open Today to reconcile the delivery board before transferring.");
const MISSING_JOB: Error = Error::Invalid("A saved edit does not match its original delivery job.");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Transfer {
    format: String,
    prefs: Value,
    board: Value,
    records: Vec<Value>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    id: i64,
    done: bool,
    note: String,
    previous: String,
    stamp: i64,
    title: String,
    stale: bool,
    job: String,
    revision: String,
}

#[derive(Serialize)]
struct Validated {
    format: &'static str,
    prefs: Value,
    board: Value,
    records: Vec<Record>,
}

fn disable(p: &mut Value) -> Result<()> {
    views::validate(p)?;
    if p["theme"] == "desk" {
        p["theme"] = json!("system");
    }
    p["interval"] = json!(0);
    p["ai"] = json!("off");
    p["alerts"] = json!(false);
    p["share"] = json!(false);
    p["home"] = json!(true);
    Ok(())
}

impl Transfer {
    fn validate(mut self) -> Result<Validated> {
        if self.format != VERSION && self.format != PREVIOUS {
            return Err(FORMAT);
        }
        if !self.board.is_null() {
            board::validate(&self.board, &[])?;
        }
        disable(&mut self.prefs)?;
        let mut ids = HashSet::new();
        let mut jobs = HashSet::new();
        let mut records = Vec::with_capacity(self.records.len());
        for mut raw in self.records {
            if self.format == PREVIOUS {
                if !raw.is_object() || raw.get("job").is_some() || raw.get("revision").is_some() {
                    return Err(INVALID);
                }
                raw["job"] = json!("");
                raw["revision"] = json!("");
            }
            let row: Record = serde_json::from_value(raw).map_err(|_| INVALID)?;
            if !(1..SAFE_INTEGER).contains(&row.id)
                || !(0..SAFE_INTEGER).contains(&row.stamp)
                || !ids.insert(row.id)
                || row.title.is_empty()
                || row.title.chars().nth(500).is_some()
                || row.note.chars().nth(20000).is_some()
                || row.previous.chars().nth(20000).is_some()
                || row.job.is_empty() != row.revision.is_empty()
                || (!row.job.is_empty()
                    && (self.board.is_null()
                        || row.job.chars().nth(64).is_some()
                        || row.revision.len() != 64
                        || !row.revision.bytes().all(|c| c.is_ascii_hexdigit())
                        || !jobs.insert(row.job.clone())))
            {
                return Err(INVALID);
            }
            records.push(row);
        }
        Ok(Validated {
            format: VERSION,
            prefs: self.prefs,
            board: self.board,
            records,
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Source {
    signature: Option<String>,
    theme: String,
}

fn direct(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() && !meta.is_symlink() => Ok(true),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(false),
        _ => Err(Error::Storage),
    }
}

fn export(state: &Path, source: Source) -> Result<Vec<u8>> {
    let dbfile = state.join("workspace.sqlite3");
    let boardfile = state.join("board.json");
    let mut disk = Vec::new();
    let board = if let Some(sig) = &source.signature {
        let file = projection::open_board(&boardfile)?;
        projection::verify_file(&file.metadata()?, sig)?;
        (&file).take(LIMIT as u64 + 1).read_to_end(&mut disk)?;
        if disk.len() > LIMIT {
            return Err(BIG);
        }
        projection::verify_file(&file.metadata()?, sig)?;
        let board: Value = serde_json::from_slice(&disk)?;
        if !board.is_object() {
            return Err(FORMAT);
        }
        board
    } else {
        if direct(&boardfile)? {
            return Err(CHANGED);
        }
        Value::Null
    };
    let mut out = Transfer {
        format: VERSION.into(),
        prefs: crate::default_prefs(),
        board,
        records: vec![],
    };
    let mut rev = 0;
    if direct(&dbfile)? {
        let mut db = Connection::open_with_flags(
            &dbfile,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NOFOLLOW,
        )?;
        db.busy_timeout(Duration::from_secs(5))?;
        db.execute_batch("PRAGMA trusted_schema=OFF; PRAGMA query_only=ON;")?;
        let tx = db.transaction()?;
        if tx.query_row("PRAGMA user_version", [], |row| row.get::<_, i64>(0))? != 1 {
            return Err(Error::Invalid("Workspace version is unsupported."));
        }
        (rev, out.prefs) = prefs(&tx)?;
        // No connector config, identity, cursor or provider evidence appears
        // in the result. Retain a provider note as a detached local task.
        let mut statement = tx.prepare(
            "SELECT id,done,note,previous,stamp,
            CASE WHEN src='local' THEN data END,
            (src NOT IN ('local','desk') OR basis<>hash),
            CASE WHEN src='desk' THEN remote ELSE '' END,
            CASE WHEN src='desk' THEN hash ELSE '' END
            FROM records WHERE src='local' OR note<>'' OR previous<>'' OR (src='desk' AND done<>0)
            ORDER BY id",
        )?;
        let mut rows = statement.query([])?;
        let mut total = 0usize;
        let mut checked = false;
        while let Some(row) = rows.next()? {
            let title = match row.get::<_, Option<String>>(5)? {
                Some(raw) => serde_json::from_str::<Value>(&raw)?["title"]
                    .as_str()
                    .ok_or(INVALID)?
                    .to_owned(),
                None => "Note from a previous connection".into(),
            };
            let record = Record {
                id: row.get(0)?,
                done: row.get(1)?,
                note: row.get(2)?,
                previous: row.get(3)?,
                stamp: row.get(4)?,
                title,
                stale: row.get(6)?,
                job: row.get(7)?,
                revision: row.get(8)?,
            };
            if !record.job.is_empty() && !checked {
                if source.signature.is_none()
                    || projection::signature(&tx)? != source.signature
                    || projection::unpack(&tx)? != disk
                {
                    return Err(CHANGED);
                }
                checked = true;
            }
            // Bound memory before accumulating another record. Encoding is
            // checked against the exact limit once, after validation.
            total += record.title.len()
                + record.note.len()
                + record.previous.len()
                + record.job.len()
                + record.revision.len()
                + 110;
            if total > LIMIT {
                return Err(BIG);
            }
            out.records.push(serde_json::to_value(record)?);
        }
        drop(rows);
        drop(statement);
        tx.commit()?;
    } else if out.board.is_null() {
        return Err(Error::Invalid("No workspace to transfer."));
    }
    if let Some(sig) = &source.signature {
        projection::verify_file(&fs::symlink_metadata(&boardfile)?, sig)?;
    } else if direct(&boardfile)? {
        return Err(CHANGED);
    }
    if out.prefs["theme"] == "desk" || (rev == 0 && !out.board.is_null()) {
        out.prefs["theme"] = Value::String(source.theme);
    }
    drop(disk);
    let raw = serde_json::to_vec(&out.validate()?)?;
    if raw.len() > LIMIT {
        return Err(BIG);
    }
    Ok(raw)
}

fn stage(state: &Path, data: Validated) -> Result<()> {
    // Require a fresh staging directory. Neither a destination workspace nor
    // untrusted SQLite files are ever opened for writing.
    let parent = state.parent().ok_or(FORMAT)?;
    if state.file_name() != Some("state".as_ref())
        || parent.is_symlink()
        || !parent
            .file_name()
            .and_then(|s| s.to_str())
            .is_some_and(|s| s.starts_with(".transfer-"))
    {
        return Err(FORMAT);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().mode(0o700).create(state)?;
    }
    #[cfg(not(unix))]
    fs::create_dir(state)?;
    let path = state.join("workspace.sqlite3");
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    drop(options.open(&path)?);
    let mut db = Connection::open_with_flags(
        &path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    init(&db)?;
    let tx = db.transaction()?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| Error::Storage)?
        .as_secs() as i64;
    views::run(
        &tx,
        "configure",
        &json!({"data":data.prefs,"rev":0,"now":now}),
    )?;
    let mut insert = tx.prepare(
        "INSERT INTO records(id,src,remote,hash,data,stamp,seq,seen,done,note,basis,edit,previous)
        VALUES(?, 'local', ?,?,?,?,?,?,?,?,?,?,?)",
    )?;
    for r in data.records.iter().filter(|r| r.job.is_empty()) {
        let key = format!("import-{}", r.id);
        let mut record = json!({"title":r.title,"id":key});
        let rev = digest(&record);
        record["revision"] = json!(rev);
        let seq = change(&tx, r.id, "import", now)?;
        insert.execute(params![
            r.id,
            key,
            rev,
            record.to_string(),
            r.stamp,
            seq,
            seq,
            r.done,
            r.note,
            if r.stale { "" } else { &rev },
            !r.previous.is_empty(),
            r.previous
        ])?;
    }
    drop(insert);
    if !data.board.is_null() {
        let raw = serde_json::to_vec(&data.board)?;
        if raw.len() > LIMIT {
            return Err(BIG);
        }
        let (records, _) = projection::project(&data.board)?;
        apply(&tx, "desk", &records, now, true)?;
        let mut find = tx.prepare("SELECT hash,data FROM records WHERE src='desk' AND remote=?")?;
        let mut edit = tx.prepare(
            "UPDATE records SET note=?,previous=?,done=?,basis=?,edit=1
            WHERE src='desk' AND remote=? AND hash=?",
        )?;
        for r in data.records.iter().filter(|r| !r.job.is_empty()) {
            let (hash, metadata) = find
                .query_row([&r.job], |row| {
                    Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
                })
                .map_err(|_| MISSING_JOB)?;
            if r.revision != hash
                && serde_json::from_str::<Value>(&metadata)?["previous_projection"] != r.revision
            {
                return Err(MISSING_JOB);
            }
            if edit.execute(params![
                r.note,
                r.previous,
                r.done,
                if r.stale { "" } else { &hash },
                r.job,
                hash
            ])? != 1
            {
                return Err(MISSING_JOB);
            }
        }
        let mut file = options.open(state.join("board.json"))?;
        file.write_all(&raw)?;
        file.sync_all()?;
    }
    if tx.query_row("PRAGMA integrity_check", [], |row| row.get::<_, String>(0))? != "ok" {
        return Err(Error::Storage);
    }
    tx.commit()?;
    db.close().map_err(|_| Error::Storage)?;
    Ok(())
}

fn execute(state: &Path, restore: bool) -> Result<Vec<u8>> {
    if !state.is_absolute()
        || state.is_symlink()
        || io::stdin().is_terminal()
        || io::stdout().is_terminal()
    {
        return Err(FORMAT);
    }
    let mut raw = Vec::new();
    let limit = if restore { LIMIT } else { 1024 };
    io::stdin()
        .lock()
        .take(limit as u64 + 1)
        .read_to_end(&mut raw)?;
    if raw.len() > limit {
        return Err(BIG);
    }
    if restore {
        let bundle: Transfer = serde_json::from_slice(&raw)?;
        drop(raw);
        stage(state, bundle.validate()?)?;
        Ok(b"ok".to_vec())
    } else {
        export(state, serde_json::from_slice(&raw)?)
    }
}

pub fn run(state: &Path, restore: bool) -> i32 {
    match execute(state, restore) {
        Ok(raw) => {
            if io::stdout().write_all(&raw).is_ok() {
                0
            } else {
                1
            }
        }
        Err(err) => {
            let message = match err {
                Error::Invalid(m) | Error::Conflict(m) => m,
                _ => "Transfer failed. Check the workspace and destination.",
            };
            let _ = io::stdout().write_all(message.as_bytes());
            2
        }
    }
}
