//! Mirror a checked delivery board into Today. Only the compressed shadow
//! holds full drafts. Lists, MCP reads and model requests use summaries.
use crate::{apply, change, digest, Error, Result};
use flate2::{read::ZlibDecoder, write::ZlibEncoder, Compression};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::Path,
    rc::Rc,
};

const INVALID: &str = "The existing board needs attention before it can be mirrored.";
const CHANGED: &str = "The board changed during sync. Checking again automatically.";
const REOPEN: &str = "Delivery board changed. Reopen this item.";
pub(super) const MAX_BOARD: u64 = 64 * 1024 * 1024;

pub(super) fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(v) => *v,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

pub(super) fn job_state(job: &Value) -> &str {
    match job.get("state") {
        Some(s) => s.as_str().unwrap_or(""),
        None if truthy(&job["hold"]) => "hold",
        None => "todo",
    }
}

pub(super) fn job_id(job: &Value) -> Result<String> {
    match &job["id"] {
        Value::String(s) if !s.is_empty() => Ok(s.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        _ => Err(Error::Invalid(INVALID)),
    }
}

pub(super) fn drafts(job: &Value) -> impl Iterator<Item = &Value> {
    std::iter::once(&job["draft"])
        .chain(job["drafts"].as_array().into_iter().flatten())
        .filter(|d| d.as_object().is_some_and(|o| !o.is_empty()))
}

pub(super) fn unsent(draft: &Value) -> bool {
    !truthy(&draft["sent"]) && !truthy(&draft["posted"])
}

fn fallback(primary: &Value, secondary: &Value, default: &str) -> Value {
    if truthy(primary) {
        primary.clone()
    } else if truthy(secondary) {
        secondary.clone()
    } else {
        Value::from(default)
    }
}

fn summarize(ticket: &Value, job: &Value, id: &str, state: &str) -> Value {
    let mut row = json!({
        "id": id,
        "title": fallback(&job["title"], &ticket["title_en"], "Open job"),
        "text": fallback(&job["where_it_stands"], &ticket["where_it_stands"], ""),
        "status":state,
        "ref":fallback(&ticket["ref"], &Value::Null, ""),
        "url":fallback(&ticket["asana_url"], &Value::Null, "")
    });
    row["previous_projection"] = Value::from(digest(&row));
    let messages: Vec<_> = drafts(job).collect();
    let count = if state == "waiting" {
        0
    } else {
        messages.iter().filter(|d| unsent(d)).count()
    };
    row["draft_count"] = Value::from(count);
    row["revision"] = Value::from(digest(&json!([row, messages, job["steps"]])));
    row
}

pub(super) fn project(board: &Value) -> Result<(Vec<Value>, HashSet<String>)> {
    let mut known = HashSet::new();
    let mut rows = Vec::new();
    for ticket in board["tickets"].as_array().ok_or(Error::Invalid(INVALID))? {
        if !ticket.is_object() {
            return Err(Error::Invalid(INVALID));
        }
        let Some(items) = ticket.get("items") else {
            continue;
        };
        for job in items.as_array().ok_or(Error::Invalid(INVALID))? {
            let state = job_state(job);
            match state {
                "todo" | "hold" | "waiting" => {}
                "done" | "sent" | "dropped" => continue,
                _ => return Err(Error::Invalid(INVALID)),
            }
            let id = job_id(job)?;
            if !known.insert(id.clone()) {
                return Err(Error::Invalid("Duplicate job IDs in current board."));
            }
            rows.push(summarize(ticket, job, &id, state));
        }
    }
    Ok((rows, known))
}

pub(super) fn signature(db: &Connection) -> Result<Option<String>> {
    Ok(db
        .query_row("SELECT signature FROM shadow WHERE id=1", [], |r| r.get(0))
        .optional()?)
}

pub(super) fn unpack(db: &Connection) -> Result<Vec<u8>> {
    let bytes: Vec<u8> = db.query_row("SELECT data FROM shadow WHERE id=1", [], |r| r.get(0))?;
    let mut raw = Vec::new();
    ZlibDecoder::new(bytes.as_slice())
        .take(MAX_BOARD + 1)
        .read_to_end(&mut raw)?;
    if raw.len() as u64 > MAX_BOARD {
        return Err(Error::Storage);
    }
    Ok(raw)
}

// No filename, JSON or destination is accepted over the store pipe. Recheck
// the source handle and its directory entry before publishing a projection.
pub(super) fn open_board(path: &Path) -> Result<File> {
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        opts.custom_flags(0x00200000); // FILE_FLAG_OPEN_REPARSE_POINT
    }
    let file = opts.open(path).map_err(|_| Error::Conflict(CHANGED))?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.is_symlink() || meta.len() > MAX_BOARD {
        return Err(Error::Invalid(INVALID));
    }
    Ok(file)
}

pub(super) fn verify_file(meta: &fs::Metadata, sig: &str) -> Result<()> {
    if !meta.is_file() || meta.is_symlink() {
        return Err(Error::Conflict(CHANGED));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let nanos = i128::from(meta.mtime()) * 1_000_000_000 + i128::from(meta.mtime_nsec());
        if meta.nlink() != 1 || format!("2:{nanos}:{}:{}", meta.len(), meta.ino()) != sig {
            return Err(Error::Conflict(CHANGED));
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        let nanos = (i128::from(meta.last_write_time()) - 116444736000000000) * 100;
        if meta.file_attributes() & 0x400 != 0
            || !sig.starts_with(&format!("2:{nanos}:{}:", meta.len()))
        {
            return Err(Error::Conflict(CHANGED));
        }
    }
    Ok(())
}

const MAX_CACHE: usize = 8 * 1024 * 1024;

pub fn refresh(db: &mut Connection, req: &Value, cache: &mut BoardCache) -> Result<Value> {
    let sig = req["signature"].as_str().ok_or(Error::Missing)?;
    let now = req["now"].as_i64().ok_or(Error::Missing)?;
    let options = req["statuses"].as_array().ok_or(Error::Missing)?;
    let path = Path::new(db.path().ok_or(Error::Storage)?).with_file_name("board.json");
    let file = open_board(&path)?;
    let meta = file.metadata()?;
    verify_file(&meta, sig)?;
    if signature(db)?.as_deref() == Some(sig) {
        return Ok(Value::Null);
    }
    let mut raw = Vec::with_capacity(meta.len() as usize);
    (&file).take(MAX_BOARD + 1).read_to_end(&mut raw)?;
    if raw.len() as u64 != meta.len() {
        return Err(Error::Conflict(CHANGED));
    }
    verify_file(&file.metadata()?, sig)?;
    #[cfg(windows)]
    {
        // The stable Windows stdlib has no file index accessor. Bind this
        // handle to the exact bytes checked by the launcher as well.
        use sha2::{Digest, Sha256};
        if req["content_hash"] != crate::hex(&Sha256::digest(&raw)) {
            return Err(Error::Conflict(CHANGED));
        }
    }
    let board: Value = serde_json::from_slice(&raw).map_err(|_| Error::Invalid(INVALID))?;
    crate::board::validate(&board, options)?;
    let prepared = prepare(&board, &raw)?;
    let parsed = (raw.len() <= MAX_CACHE).then(|| (sig.to_owned(), Rc::new(board)));
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    persist(&tx, req, sig, now, &raw, prepared)?;
    verify_file(
        &fs::symlink_metadata(&path).map_err(|_| Error::Conflict(CHANGED))?,
        sig,
    )?;
    tx.commit()?;
    cache.0 = parsed;
    Ok(Value::Null)
}

struct Prepared {
    rows: Vec<Value>,
    known: HashSet<String>,
    compressed: Vec<u8>,
}
fn prepare(board: &Value, raw: &[u8]) -> Result<Prepared> {
    let (rows, known) = project(board)?;
    let mut encoder = ZlibEncoder::new(Vec::new(), Compression::fast());
    encoder.write_all(raw)?;
    Ok(Prepared {
        rows,
        known,
        compressed: encoder.finish()?,
    })
}

#[cfg(test)]
fn shadow(db: &Connection, req: &Value) -> Result<Value> {
    let raw = req["raw"].as_str().ok_or(Error::Missing)?.as_bytes();
    let prepared = prepare(&serde_json::from_slice(raw)?, raw)?;
    persist(
        db,
        req,
        req["signature"].as_str().ok_or(Error::Missing)?,
        10,
        raw,
        prepared,
    )
}

fn persist(
    db: &Connection,
    req: &Value,
    sig: &str,
    now: i64,
    raw: &[u8],
    prepared: Prepared,
) -> Result<Value> {
    let old = signature(db)?;
    if old.as_deref() == Some(sig) {
        return Ok(Value::Null);
    }
    if req.get("expected") != Some(&json!(old)) {
        return Err(Error::Conflict(CHANGED));
    }
    let Prepared {
        mut rows,
        known,
        compressed,
    } = prepared;
    {
        let mut statement = db.prepare("SELECT remote FROM records WHERE src='desk'")?;
        for key in statement.query_map([], |r| r.get::<_, String>(0))? {
            let id = key?;
            if !known.contains(&id) {
                rows.push(json!({"id":id,"deleted":true}));
            }
        }
    }
    apply(db, "desk", &rows, now, old.is_none())?;
    db.execute(
        "INSERT OR REPLACE INTO shadow(id,signature,data) VALUES(1,?,?)",
        params![sig, compressed],
    )?;
    if unpack(db)? != raw {
        return Err(Error::Invalid("Board verification failed."));
    }
    change(db, 0, "mirror", now)?;
    Ok(Value::Null)
}

/// A worker owns exactly one workspace connection. Keep at most one parsed
/// revision there, never a process-wide map. Callers validate the signature
/// against SQLite in the same read transaction before using this value.
#[derive(Default)]
pub struct BoardCache(Option<(String, Rc<Value>)>);

impl BoardCache {
    pub fn read(&mut self, db: &Connection, verified: &str) -> Result<Rc<Value>> {
        if let Some((signature, value)) = &self.0 {
            if signature == verified {
                return Ok(Rc::clone(value));
            }
        }
        self.0 = None;
        let raw = unpack(db)?;
        let data = Rc::new(serde_json::from_slice(&raw)?);
        if raw.len() <= MAX_CACHE {
            self.0 = Some((verified.to_owned(), Rc::clone(&data)));
        }
        Ok(data)
    }
}

fn preview(board: &Value, remote: &str, revision: &str) -> Result<Value> {
    for ticket in board["tickets"].as_array().into_iter().flatten() {
        for job in ticket["items"].as_array().into_iter().flatten() {
            if job_id(job)? != remote {
                continue;
            }
            let state = job_state(job);
            if !matches!(state, "todo" | "hold")
                || summarize(ticket, job, remote, state)["revision"] != revision
            {
                return Err(Error::Conflict(REOPEN));
            }
            let mut messages = Vec::new();
            for (n, draft) in drafts(job).enumerate() {
                if unsent(draft) {
                    let body = if truthy(&draft["body_en"]) {
                        &draft["body_en"]
                    } else {
                        &draft["body"]
                    };
                    let mut row = json!({
                        "number":n+1, "target":draft["target"], "link":draft["link"],
                        "language":draft["language"], "en":body, "ja":draft["body_ja"]
                    });
                    if let Some(step) = draft["step"].as_u64() {
                        let count = job["steps"].as_array().map_or(0, |s| s.len());
                        if step > 0 && step <= count as u64 {
                            row["step"] = json!(step);
                        }
                    }
                    if truthy(&draft["body_ruby"]) {
                        row["ruby"] = draft["body_ruby"].clone();
                    }
                    messages.push(row);
                }
            }
            return Ok(Value::Array(messages));
        }
    }
    Err(Error::Conflict(REOPEN))
}

#[cfg(test)]
fn detail(db: &Connection, req: &Value) -> Result<Value> {
    detail_cached(db, req, &mut BoardCache::default())
}

pub fn detail_cached(db: &Connection, req: &Value, cache: &mut BoardCache) -> Result<Value> {
    let item = req["item"]
        .as_i64()
        .ok_or(Error::Invalid("Invalid item."))?;
    let mut stmt = db.prepare_cached(
        "SELECT records.*,sources.feature,sources.error,sources.checked FROM records
         LEFT JOIN sources ON sources.id=records.src WHERE records.id=?",
    )?;
    let mut rows = stmt.query([item])?;
    let r = rows
        .next()?
        .ok_or(Error::Conflict("This item is no longer available."))?;
    let src: String = r.get("src")?;
    let hash: String = r.get("hash")?;
    let edit: i64 = r.get("edit")?;
    let note: String = r.get("note")?;
    let stale = !note.is_empty() && r.get::<_, String>("basis")? != hash;
    let mut data: Value = serde_json::from_str(&r.get::<_, String>("data")?)?;
    let fields = data.as_object_mut().ok_or(Error::Storage)?;
    fields.remove("previous_projection");
    fields.remove("drafts");
    if src == "desk" && req["with_drafts"] == true {
        let current = signature(db)?.ok_or(Error::Conflict(REOPEN))?;
        if req["signature"] != current {
            return Err(Error::Conflict(REOPEN));
        }
        if fields.get("draft_count").is_some_and(truthy) {
            fields.insert(
                "drafts".into(),
                preview(
                    cache.read(db, &current)?.as_ref(),
                    &r.get::<_, String>("remote")?,
                    &hash,
                )?,
            );
        }
    }
    let feature = r
        .get::<_, Option<String>>("feature")?
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "work".into());
    for (key, val) in [
        ("id", Value::from(item)),
        ("source", Value::from(src)),
        ("revision", Value::from(hash)),
        ("feature", Value::from(feature)),
        ("error", Value::from(r.get::<_, Option<String>>("error")?)),
        ("checked", Value::from(r.get::<_, Option<i64>>("checked")?)),
        ("note", Value::from(note)),
        ("stale", Value::from(stale)),
        ("edit", Value::from(edit)),
        ("can_undo", Value::from(edit != 0)),
        ("prior", Value::from(r.get::<_, String>("previous")?)),
    ] {
        fields.insert(key.into(), val);
    }
    Ok(data)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn example() -> Value {
        json!({"tickets":[{"id":"A","ref":"R1","title_en":"Review","where_it_stands":"確認","items":[
            {"id":31,"draft":{"sent":true,"body_en":"Sent"},"drafts":[{},
                {"target":"A","body_en":"Please check.","body_ja":"確認ください。"}],"steps":["Reply"]},
            {"id":"32","state":"waiting","draft":{"body_en":"With another person"}},
            {"id":33,"state":"done"}
        ]}]})
    }

    fn request(name: &str, previous: Option<&str>, board: &Value) -> Value {
        json!({"signature":name, "expected":previous, "now":10, "raw":format!(" {board}\n")})
    }

    #[test]
    fn cached_board_is_scoped_and_invalidates_on_external_commits() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        crate::init(&db)?;
        let mut cache = BoardCache::default();
        let read = json!({"op":"ticket_view","expected_board":"a","ref":"R1","today":"2026-12-24"});
        shadow(&db, &request("a", None, &example()))?;
        let first = crate::dispatch_cached(&mut db, &read, &mut cache)?;
        assert_eq!(first["ticket"]["title_en"], "Review");
        let before = cache.read(&db, "a")?;
        let again = cache.read(&db, "a")?;
        assert!(Rc::ptr_eq(&before, &again));
        let mut next = example();
        next["tickets"][0]["title_en"] = json!("New title");
        shadow(&db, &request("b", Some("a"), &next))?;
        assert!(matches!(
            crate::dispatch_cached(&mut db, &read, &mut cache),
            Err(Error::Conflict(_))
        ));
        let mut new_read = read;
        new_read["expected_board"] = json!("b");
        let current = crate::dispatch_cached(&mut db, &new_read, &mut cache)?;
        assert_eq!(current["ticket"]["title_en"], "New title");
        assert!(!Rc::ptr_eq(&before, &cache.read(&db, "b")?));
        Ok(())
    }

    #[test]
    fn projection_matches_python_revisions() -> Result<()> {
        let (rows, known) = project(&example())?;
        assert_eq!(rows.len(), 2);
        assert!(known.contains("32"));
        assert_eq!(rows[0]["draft_count"], 1);
        assert_eq!(rows[1]["draft_count"], 0);
        // Reference hashes generated by workspace_store.digest on this fixture.
        assert_eq!(
            rows[0]["previous_projection"],
            "0840882ae15f653b763de511db62de7bbc14a1687a3bb22704eb58ceded1ec90"
        );
        assert_eq!(
            rows[0]["revision"],
            "26db587f8875576fd7c144d4d78e2037f1ad2b367437a347add9565f66a2bafe"
        );
        assert!(!rows[0].to_string().contains("Please check."));
        let mut invalid = example();
        invalid["tickets"][0]["items"][1]["id"] = json!("31");
        assert!(project(&invalid).is_err());
        assert!(project(&json!({})).is_err());
        Ok(())
    }

    #[test]
    fn detail_discloses_only_requested_current_drafts() -> Result<()> {
        let db = Connection::open_in_memory()?;
        crate::init(&db)?;
        let mut source = example();
        source["tickets"][0]["items"][0]["drafts"][1]["link"] = json!("https://example.org/reply");
        source["tickets"][0]["items"][0]["drafts"][1]["language"] = json!("ja");
        source["tickets"][0]["items"][0]["steps"] = json!(["Review", "Send"]);
        source["tickets"][0]["items"][0]["drafts"][1]["step"] = json!(2);
        let req = request("a", None, &source);
        shadow(&db, &req)?;
        assert_eq!(unpack(&db)?, req["raw"].as_str().unwrap().as_bytes());
        let brief = detail(&db, &json!({"item":1}))?;
        assert!(brief.get("drafts").is_none());
        assert!(brief.get("previous_projection").is_none());
        assert!(matches!(
            detail(
                &db,
                &json!({"item":1,"with_drafts":true,"signature":"other"})
            ),
            Err(Error::Conflict(_))
        ));
        let item = detail(&db, &json!({"item":1,"with_drafts":true,"signature":"a"}))?;
        assert_eq!(
            item["drafts"],
            json!([{"number":2,"step":2,"target":"A","link":"https://example.org/reply","language":"ja","en":"Please check.","ja":"確認ください。"}])
        );
        let waiting = detail(&db, &json!({"item":2,"with_drafts":true,"signature":"a"}))?;
        assert!(waiting.get("drafts").is_none());
        Ok(())
    }

    #[test]
    fn stale_response_cannot_erase_newer_board_or_notes() -> Result<()> {
        let db = Connection::open_in_memory()?;
        crate::init(&db)?;
        let mut data = example();
        let first = request("a", None, &data);
        shadow(&db, &first)?;
        let old = detail(&db, &json!({"item":1}))?;
        db.execute(
            "UPDATE records SET note='private',basis=hash WHERE id=1",
            [],
        )?;
        data["tickets"][0]["items"][0]["drafts"][1]["body_ja"] = json!("別の内容");
        let next = request("b", Some("a"), &data);
        shadow(&db, &next)?;
        let before = db.total_changes();
        shadow(&db, &next)?;
        assert!(matches!(shadow(&db, &first), Err(Error::Conflict(_))));
        assert_eq!(before, db.total_changes());
        let latest = detail(&db, &json!({"item":1,"with_drafts":true,"signature":"b"}))?;
        assert_ne!(old["revision"], latest["revision"]);
        assert_eq!(latest["stale"], true);
        assert_eq!(latest["drafts"][0]["ja"], "別の内容");
        shadow(&db, &request("c", Some("b"), &json!({"tickets":[]})))?;
        let note = detail(&db, &json!({"item":1}))?;
        assert_eq!(note["source"], "local");
        assert_eq!(note["note"], "private");
        assert!(note.get("drafts").is_none());
        assert!(matches!(
            detail(&db, &json!({"item":2})),
            Err(Error::Conflict(_))
        ));
        Ok(())
    }
}
