//! Narrow board mutations for Today. The service holds the shared board.lock
//! across backup and commit. A stale SQLite shadow cannot authorize a write.
//! Only job state, draft receipts, history additions and the proposed ticket
//! status can change. All other tickets stay byte-for-byte identical.
use crate::{
    board,
    projection::{self, job_id, BoardCache},
    token, Error, Result,
};
use rusqlite::Connection;
use serde_json::{json, value::RawValue, Value};
use std::{
    collections::BTreeMap,
    fs::{self, OpenOptions},
    io::{Read, Write},
    path::Path,
};

const STALE: Error = Error::Conflict("The board changed. Review the updated ticket.");
const INVALID: Error = Error::Invalid("Review the current job before saving.");
const FIELDS: &[&str] = &[
    "state",
    "state_at",
    "state_note",
    "closed_at",
    "hold",
    "waits_on",
    "steps_done",
    "sent_by_you",
];
const RECEIPT: &[&str] = &["sent", "sent_at", "pending_reply"];
const STATUS: &[&str] = &["status_should", "status_why"];

fn location(board: &Value, req: &Value) -> Result<(usize, usize)> {
    let id = req["number"].as_str().ok_or(INVALID)?;
    for (t, ticket) in board["tickets"]
        .as_array()
        .ok_or(INVALID)?
        .iter()
        .enumerate()
    {
        for (i, job) in ticket["items"].as_array().into_iter().flatten().enumerate() {
            if job_id(job)? == id {
                return Ok((t, i));
            }
        }
    }
    Err(STALE)
}

// Return one record to the existing page-action adapter, never a full board.
pub fn target(db: &Connection, req: &Value, cache: &mut BoardCache) -> Result<Value> {
    let sig = req["expected_board"].as_str().ok_or(STALE)?;
    let board = cache.read(db, sig)?;
    let (t, i) = location(&board, req)?;
    let ticket = &board["tickets"][t];
    let mut scoped = json!({"id":ticket["id"],"ref":ticket["ref"],"items":[ticket["items"][i]]});
    if let Some(asana) = ticket.get("asana") {
        scoped["asana"] = asana.clone();
    }
    Ok(json!({"tickets":[scoped]}))
}

fn replace_fields(obj: &mut Value, changes: &Value, keys: &[&str]) -> Result<()> {
    let fields = obj.as_object_mut().ok_or(INVALID)?;
    let patch = changes.as_object().ok_or(INVALID)?;
    if patch.keys().any(|k| !keys.contains(&k.as_str())) {
        return Err(INVALID);
    }
    for key in keys {
        if let Some(value) = patch.get(*key) {
            fields.insert((*key).to_string(), value.clone());
        } else {
            fields.remove(*key);
        }
    }
    Ok(())
}
fn patch_job(job: &mut Value, req: &Value) -> Result<()> {
    replace_fields(job, &req["fields"], FIELDS)?;
    let mut receipts = req["receipts"].as_array().ok_or(INVALID)?.iter();
    for field in ["draft", "drafts"] {
        let Some(message) = job.get_mut(field) else {
            continue;
        };
        let drafts = if field == "draft" {
            std::slice::from_mut(message)
        } else if message.is_null() {
            continue;
        } else {
            message.as_array_mut().ok_or(INVALID)?.as_mut_slice()
        };
        for draft in drafts
            .iter_mut()
            .filter(|v| v.as_object().is_some_and(|obj| !obj.is_empty()))
        {
            replace_fields(draft, receipts.next().ok_or(STALE)?, RECEIPT)?;
        }
    }
    if receipts.next().is_some() {
        return Err(STALE);
    }
    let entries = req["append"].as_array().ok_or(INVALID)?;
    if entries.len() > 4 {
        return Err(INVALID);
    }
    for entry in entries {
        if !entry["at"].is_string() || !entry["state"].is_string() || !entry["note"].is_string() {
            return Err(INVALID);
        }
        job.as_object_mut()
            .ok_or(INVALID)?
            .entry("history")
            .or_insert_with(|| json!([]))
            .as_array_mut()
            .ok_or(INVALID)?
            .push(entry.clone());
    }
    Ok(())
}

type RawMap<'a> = BTreeMap<String, &'a RawValue>;
fn replace(buf: &mut Vec<u8>, start: usize, end: usize, value: &Value) -> Result<()> {
    if start > end || end > buf.len() {
        return Err(INVALID);
    }
    buf.splice(start..end, serde_json::to_vec_pretty(value)?);
    Ok(())
}
fn region(raw: &[u8], value: &RawValue) -> Result<(usize, usize)> {
    let bytes = value.get().as_bytes();
    let start = (bytes.as_ptr() as usize)
        .checked_sub(raw.as_ptr() as usize)
        .ok_or(INVALID)?;
    let end = start.checked_add(bytes.len()).ok_or(INVALID)?;
    if raw.get(start..end) != Some(bytes) {
        return Err(INVALID);
    }
    Ok((start, end))
}
fn rewrite(mut raw: Vec<u8>, t: usize, i: usize, req: &Value) -> Result<Vec<u8>> {
    // RawValue borrows the exact ranges, including any unrecognized fields
    // on other jobs. Never use string search for JSON containing user text.
    let root: RawMap = serde_json::from_slice(&raw)?;
    let tickets: Vec<&RawValue> = serde_json::from_str(root.get("tickets").ok_or(INVALID)?.get())?;
    let ticket: RawMap = serde_json::from_str(tickets.get(t).ok_or(STALE)?.get())?;
    let jobs: Vec<&RawValue> = serde_json::from_str(ticket.get("items").ok_or(INVALID)?.get())?;
    let original = jobs.get(i).ok_or(STALE)?;
    let mut updated: Value = serde_json::from_str(original.get())?;
    if job_id(&updated)? != req["number"] {
        return Err(STALE);
    }
    patch_job(&mut updated, req)?;
    let mut changes = vec![(region(&raw, original)?, updated)];
    if !req["status"].is_null() {
        let original = ticket.get("asana").ok_or(STALE)?;
        let mut asana: Value = serde_json::from_str(original.get())?;
        replace_fields(&mut asana, &req["status"], STATUS)?;
        changes.push((region(&raw, original)?, asana));
    }
    changes.sort_unstable_by_key(|((start, _), _)| std::cmp::Reverse(*start));
    for ((start, end), value) in changes {
        replace(&mut raw, start, end, &value)?;
    }
    if raw.len() as u64 > projection::MAX_BOARD {
        return Err(INVALID);
    }
    let after: Value = serde_json::from_slice(&raw)?;
    board::validate(&after, req["statuses"].as_array().ok_or(INVALID)?)?;
    Ok(raw)
}

pub(super) fn publish(path: &Path, bytes: &[u8], sig: Option<&str>) -> Result<()> {
    let temporary = path.with_file_name(format!(".board.{}.tmp", token()?));
    let mut opts = OpenOptions::new();
    opts.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut output = opts.open(&temporary)?;
    let result = (|| {
        output.write_all(bytes)?;
        output.sync_all()?;
        drop(output);
        let Some(sig) = sig else {
            // The first save must never replace a file created by a racing
            // writer. Link the completed sibling into place without clobbering.
            fs::hard_link(&temporary, path).map_err(|e| match e.kind() {
                std::io::ErrorKind::AlreadyExists => STALE,
                _ => Error::Storage,
            })?;
            let _ = fs::remove_file(&temporary);
            return Ok(());
        };
        for attempt in 0..6 {
            projection::verify_file(&fs::symlink_metadata(path).map_err(|_| STALE)?, sig)?;
            match fs::rename(&temporary, path) {
                Ok(()) => return Ok(()),
                Err(e)
                    if cfg!(windows)
                        && e.kind() == std::io::ErrorKind::PermissionDenied
                        && attempt < 5 =>
                {
                    std::thread::sleep(std::time::Duration::from_millis(10 << attempt))
                }
                Err(e) => return Err(e.into()),
            }
        }
        Err(Error::Storage)
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

pub fn commit(db: &Connection, req: &Value, cache: &mut BoardCache) -> Result<Value> {
    let sig = req["expected_board"].as_str().ok_or(STALE)?;
    if projection::signature(db)?.as_deref() != Some(sig) {
        return Err(STALE);
    }
    let path = Path::new(db.path().ok_or(Error::Storage)?).with_file_name("board.json");
    let file = projection::open_board(&path)?;
    projection::verify_file(&file.metadata()?, sig)?;
    let mut raw = Vec::new();
    file.take(projection::MAX_BOARD + 1).read_to_end(&mut raw)?;
    let original = projection::unpack(db)?;
    if raw != original {
        return Err(STALE);
    }
    let board = cache.read(db, sig)?;
    let (t, i) = location(&board, req)?;
    let updated = rewrite(raw, t, i, req)?;
    let backup = crate::history::save(&path, &original, req)?;
    publish(&path, &updated, Some(sig))?;
    let _ = crate::history::prune(&backup);
    // Renaming the board is the commit point. Do not report a later failure
    // as a failed move. The watcher reconciles SQLite on the next read.
    Ok(Value::Null)
}
