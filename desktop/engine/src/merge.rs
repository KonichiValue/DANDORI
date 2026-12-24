//! Three-way merges for the original board format. The host holds board.lock
//! through this calculation and its atomic publish. The only disk input is
//! the board beside the worker's database. No client text goes into errors.
use crate::{
    board,
    projection::{job_id, open_board, truthy, verify_file, MAX_BOARD},
    Error, Result,
};
use regex::Regex;
use rusqlite::Connection;
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::Read,
    path::Path,
    sync::LazyLock,
};

const INVALID: Error = Error::Invalid("Cannot merge the current delivery board. Check its format.");
const CHANGED: Error =
    Error::Conflict("The board changed during the save. Review the latest version.");
const EARLIER_KEPT: usize = 40;

fn rows(v: &Value) -> &[Value] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn key(v: &Value) -> String {
    v.as_str().map_or_else(|| v.to_string(), str::to_owned)
}
fn tickets(v: &Value) -> &[Value] {
    rows(&v["tickets"])
}
fn job_locations(v: &Value) -> Result<HashMap<String, (String, &Value)>> {
    let mut out = HashMap::new();
    for ticket in tickets(v) {
        let tag = job_id(ticket)?;
        for job in rows(&ticket["items"]) {
            if out.insert(job_id(job)?, (tag.clone(), job)).is_some() {
                return Err(Error::Invalid(
                    "Two jobs share a number. Check the original board.",
                ));
            }
        }
    }
    Ok(out)
}
fn tickets_mut(board: &mut Value) -> Result<&mut Vec<Value>> {
    board
        .get_mut("tickets")
        .and_then(Value::as_array_mut)
        .ok_or(INVALID)
}
fn next(number: u64) -> Result<u64> {
    number.checked_add(1).ok_or(INVALID)
}

// IDs and the automatic opening stamp are allocation details. Every other
// detail matters, including steps, dependencies, drafts and genuine history.
fn work(job: &Value) -> Result<Value> {
    let mut copy = job.clone();
    let body = copy.as_object_mut().ok_or(INVALID)?;
    body.remove("id");
    body.remove("opened");
    body.entry("state").or_insert(json!("todo"));
    if let Some(history) = body.get("history").and_then(Value::as_array) {
        if history.is_empty()
            || (history.len() == 1
                && history[0]
                    == json!({
                        "at":history[0]["at"],"state":body["state"],"note":"opened"
                    }))
        {
            body.remove("history");
        }
    }
    Ok(copy)
}
fn same_new_job(job: &Value, candidates: &[&Value]) -> Result<Option<Value>> {
    if !truthy(&job["title"])
        || !matches!(
            job.get("state").map_or("todo", text),
            "todo" | "hold" | "waiting"
        )
    {
        return Ok(None);
    }
    for other in candidates {
        if job["title"] == other["title"] && work(job)? == work(other)? {
            return Ok(Some(other["id"].clone()));
        }
    }
    Ok(None)
}
fn remap_ids(value: &mut Value, changes: &HashMap<String, Value>) {
    if let Some(items) = value.get_mut("items").and_then(Value::as_array_mut) {
        for id in items {
            if let Some(replacement) = changes.get(&key(id)) {
                *id = replacement.clone();
            }
        }
    }
}
fn remap_links(board: &mut Value, changes: &HashMap<String, Value>) -> Result<()> {
    if changes.is_empty() {
        return Ok(());
    }
    for ticket in tickets_mut(board)? {
        for item in ticket
            .get_mut("items")
            .and_then(Value::as_array_mut)
            .into_iter()
            .flatten()
        {
            if let Some(id) = item.get_mut("after") {
                if let Some(replacement) = changes.get(&key(id)) {
                    *id = replacement.clone();
                }
            }
        }
    }
    for line in board
        .get_mut("brief")
        .and_then(|b| b.get_mut("lines"))
        .and_then(Value::as_array_mut)
        .into_iter()
        .flatten()
    {
        remap_ids(line, changes);
    }
    for milestone in board
        .get_mut("milestones")
        .and_then(Value::as_array_mut)
        .into_iter()
        .flatten()
    {
        remap_ids(milestone, changes);
        for phase in milestone
            .get_mut("phases")
            .and_then(Value::as_array_mut)
            .into_iter()
            .flatten()
        {
            remap_ids(phase, changes);
        }
    }
    Ok(())
}

// Resolve conflicts *before* combining the two branches so a reference on
// disk can never be redirected to an unpublished job with a colliding number.
fn allocate(base: &Value, mine: &mut Value, disk: &Value) -> Result<()> {
    let old = job_locations(base)?;
    let published = job_locations(disk)?;
    let mut added: HashMap<&str, Vec<&Value>> = HashMap::new();
    for t in tickets(disk) {
        for row in rows(&t["items"]) {
            let id = job_id(row)?;
            if !old.contains_key(&id) {
                let (ticket, job) = published.get(&id).ok_or(INVALID)?;
                added.entry(ticket.as_str()).or_default().push(job);
            }
        }
    }
    let mut free = mine["next_id"]
        .as_u64()
        .ok_or(INVALID)?
        .max(disk["next_id"].as_u64().ok_or(INVALID)?);
    let mut changes = HashMap::new();
    let mut replayed = HashSet::new();
    // A follow-up is a replay only if its prerequisite is the same job,
    // even when two writers happened to allocate the same pair of numbers.
    // Visit dependent additions only after matching their predecessor.
    let local = job_locations(mine)?;
    let mut dependents: HashMap<String, Vec<&str>> = HashMap::new();
    let mut ready = Vec::new();
    for (id, (_, job)) in &local {
        if old.contains_key(id) {
            continue;
        }
        let after = key(&job["after"]);
        if !job["after"].is_null() && local.contains_key(&after) && !old.contains_key(&after) {
            dependents.entry(after).or_default().push(id);
        } else {
            ready.push((id.as_str(), None));
        }
    }
    while let Some((id, after)) = ready.pop() {
        let (tag, mut job) = local.get(id).ok_or(INVALID)?;
        let Some(candidates) = added.get(tag.as_str()) else {
            continue;
        };
        let mut updated;
        if let Some(number) = after {
            updated = job.clone();
            updated["after"] = number;
            job = &updated;
        }
        if let Some(number) = same_new_job(job, candidates)? {
            if !replayed.insert(key(&number)) {
                return Err(Error::Invalid("A new job repeats active item details."));
            }
            if let Some(children) = dependents.get(id) {
                ready.extend(children.iter().map(|child| (*child, Some(number.clone()))));
            }
            changes.insert(id.to_owned(), number);
        }
    }
    for ticket in tickets_mut(mine)? {
        if let Some(items) = ticket.get_mut("items").and_then(Value::as_array_mut) {
            items.retain(|i| !changes.contains_key(&key(&i["id"])));
        }
    }
    // Pick the next unoccupied number above all surviving additions.
    let mut highest = disk["next_id"].as_u64().ok_or(INVALID)?;
    for ticket in tickets(mine) {
        for row in rows(&ticket["items"]) {
            if let Ok(id) = job_id(row)?.parse::<u64>() {
                highest = highest.max(next(id)?);
            }
        }
    }
    if !changes.is_empty() {
        free = highest;
    }
    for ticket in tickets_mut(mine)? {
        for row in ticket
            .get_mut("items")
            .and_then(Value::as_array_mut)
            .into_iter()
            .flatten()
        {
            let id = job_id(row)?;
            if !old.contains_key(&id) && published.contains_key(&id) {
                changes.insert(id, Value::from(free));
                row["id"] = Value::from(free);
                free = next(free)?;
            }
        }
    }
    mine["next_id"] = Value::from(free);
    remap_links(mine, &changes)
}

static SHORT_SLACK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[CDG][A-Z0-9]+/p\d{10,}$").unwrap());
static ASANA_PROJECT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"/project/\d+/(task/\d+)").unwrap());
static MESSAGE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:/archives/\w+/p\d{10,}|/comment/\d+)$").unwrap());
static DATE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\d{4}-\d\d-\d\d").unwrap());
static MINUTE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d\d:\d\d").unwrap());
fn source_url(raw: &str) -> String {
    let path = raw.split('#').next().unwrap_or_default();
    let (path, query) = path.split_once('?').unwrap_or((path, ""));
    let path = path.trim_end_matches('/');
    if path.starts_with("https://docs.google.com/document/") {
        return match query.split('&').find(|p| p.starts_with("tab=")) {
            Some(tab) => format!("{path}?{tab}"),
            None => path.into(),
        };
    }
    if SHORT_SLACK.is_match(path) {
        return format!("https://kraken.enterprise.slack.com/archives/{path}");
    }
    if path.starts_with("https://app.asana.com/") {
        return ASANA_PROJECT.replace_all(path, "/$1").into_owned();
    }
    path.replace("krakentech.slack.com", "kraken.enterprise.slack.com")
}
#[derive(Hash, Eq, PartialEq, Clone)]
enum Source {
    Thread(String),
    Message(String, String, String, String),
    Exact(String),
}
fn source_key(field: &str, row: &Value) -> Source {
    if field == "threads" {
        let url = source_url(text(&row["url"]));
        if !url.is_empty() {
            return Source::Thread(url);
        }
    } else {
        let url = source_url(text(&row["source_url"]));
        if MESSAGE.is_match(&url) {
            let at = text(&row["at"]);
            let who = text(&row["who"])
                .split(',')
                .next()
                .unwrap_or_default()
                .trim();
            let mut day = text(&row["on"]).chars().take(10).collect::<String>();
            if day.is_empty() {
                if let Some(found) = DATE.find(at) {
                    day = found.as_str().to_owned()
                }
            }
            if let Some(hm) = MINUTE.find(at) {
                if !day.is_empty() && !who.is_empty() {
                    return Source::Message(url, day, hm.as_str().to_owned(), who.to_owned());
                }
            }
        }
    }
    Source::Exact(row.to_string())
}
fn combine(field: &str, a: &Value, b: &Value) -> Value {
    if a == b {
        return a.clone();
    }
    let (first, second) = if field == "events"
        && text(&b["what"]).chars().count() <= text(&a["what"]).chars().count()
    {
        (b, a)
    } else {
        (a, b)
    };
    let mut out = first.clone();
    if let (Some(fields), Some(new)) = (out.as_object_mut(), second.as_object()) {
        for (k, v) in new {
            if !v.is_null() {
                fields.insert(k.clone(), v.clone());
            }
        }
    }
    out
}
fn numbered(field: &str, input: &[Value]) -> Vec<(Source, usize)> {
    let mut count = HashMap::new();
    input
        .iter()
        .map(|row| {
            let src = source_key(field, row);
            let n = count.entry(src.clone()).or_insert(0);
            *n += 1;
            (src, *n)
        })
        .collect()
}
fn merge_sources(
    field: &str,
    base: &[Value],
    mine: &[Value],
    disk: &[Value],
) -> Result<Vec<Value>> {
    let before: HashMap<_, _> = numbered(field, base).into_iter().zip(base).collect();
    let their_keys = numbered(field, disk);
    let mut published: HashMap<_, _> = their_keys.iter().cloned().zip(disk).collect();
    let mut result = Vec::new();
    for (id, row) in numbered(field, mine).into_iter().zip(mine) {
        let old = before.get(&id).copied();
        let other = published.remove(&id);
        if let (None, Some(existing)) = (old, other) {
            result.push(combine(field, existing, row));
        } else if let Some(value) = merge(old, Some(row), other, "")? {
            result.push(value);
        }
    }
    for id in their_keys {
        if let Some(row) = published.remove(&id) {
            if let Some(value) = merge(before.get(&id).copied(), None, Some(row), "")? {
                result.push(value);
            }
        }
    }
    Ok(result)
}
fn dedup_new(field: &str, first: &[Value], current: &[Value]) -> Option<Vec<Value>> {
    if first == current || current.len() < 2 {
        return None;
    }
    let keys = numbered(field, current);
    if !keys.iter().any(|(_, n)| *n > 1) {
        return None;
    }
    let existing: HashSet<_> = numbered(field, first).into_iter().collect();
    let mut clean = Vec::new();
    let mut primary = HashMap::new();
    for (id, row) in keys.into_iter().zip(current) {
        if id.1 == 1 {
            primary.insert(id.0.clone(), clean.len());
        } else if !existing.contains(&id) {
            let idx = primary[&id.0];
            clean[idx] = combine(field, &clean[idx], row);
            continue;
        }
        clean.push(row.clone());
    }
    (clean.len() != current.len()).then_some(clean)
}

// Option distinguishes an absent field (delete) from an explicit JSON null.
fn merge(
    base: Option<&Value>,
    mine: Option<&Value>,
    disk: Option<&Value>,
    field: &str,
) -> Result<Option<Value>> {
    if base == mine {
        return Ok(disk.cloned());
    }
    if base == disk || mine == disk {
        return Ok(mine.cloned());
    }
    let result = match (mine, disk) {
        (Some(Value::Object(m)), Some(Value::Object(d))) => {
            let mut out = serde_json::Map::new();
            for k in m.keys().chain(d.keys().filter(|k| !m.contains_key(*k))) {
                if let Some(v) = merge(base.and_then(|b| b.get(k)), m.get(k), d.get(k), k)? {
                    out.insert(k.clone(), v);
                }
            }
            Value::Object(out)
        }
        (Some(Value::Array(m)), Some(Value::Array(d))) => {
            let b = base.map(rows).unwrap_or_default();
            let result = match field {
                "events" | "threads" => merge_sources(field, b, m, d)?,
                "history" | "earlier" => merge_log(b, m, d),
                "items" if m.iter().chain(d).all(|v| !v.is_object()) => merge_log(b, m, d),
                "tickets" | "items" | "milestones" => merge_keyed(field, b, m, d)?,
                _ => m.clone(),
            };
            Value::Array(result)
        }
        _ => return Ok(mine.cloned()),
    };
    Ok(Some(result))
}

fn merge_log(base: &[Value], mine: &[Value], disk: &[Value]) -> Vec<Value> {
    let mut result: Vec<_> = mine
        .iter()
        .filter(|row| !base.contains(row) || disk.contains(row))
        .cloned()
        .collect();
    for row in disk {
        if !base.contains(row) && !result.contains(row) {
            result.push(row.clone());
        }
    }
    result
}
fn keyed(row: &Value) -> Option<String> {
    if let Some(id) = row.get("id") {
        return Some(key(id));
    }
    row.get("ref")
        .filter(|v| truthy(v))
        .map(|v| format!("ref:{}", key(v)))
}
fn merge_keyed(field: &str, base: &[Value], mine: &[Value], disk: &[Value]) -> Result<Vec<Value>> {
    let before: HashMap<_, _> = base.iter().filter_map(|v| Some((keyed(v)?, v))).collect();
    let mut other: HashMap<_, _> = disk.iter().filter_map(|v| Some((keyed(v)?, v))).collect();
    let mut out = Vec::new();
    for row in mine {
        let Some(k) = keyed(row) else {
            out.push(row.clone());
            continue;
        };
        let old = before.get(&k).copied();
        if let Some(published) = other.remove(&k) {
            if old.is_none()
                && field == "tickets"
                && row.get("id").is_some()
                && row["ref"] != published["ref"]
            {
                return Err(Error::Invalid(
                    "The ticket id has conflicting refs. Review the new ticket.",
                ));
            }
            if old.is_none() && field == "milestones" && row != published {
                return Err(Error::Conflict(
                    "Two writers added different milestones with the same id.",
                ));
            }
            if let Some(v) = merge(old, Some(row), Some(published), "")? {
                out.push(v);
            }
        } else if old != Some(row) {
            out.push(row.clone());
        }
    }
    for row in disk {
        if let Some(k) = keyed(row) {
            if other.remove(&k).is_some() && before.get(&k).copied() != Some(row) {
                out.push(row.clone());
            }
        } else if !base.contains(row) && !out.contains(row) {
            out.push(row.clone());
        }
    }
    Ok(out)
}

fn reconcile(base: &Value, mine: &Value, disk: &Value, merged: &mut Value) -> Result<()> {
    let m = job_locations(mine)?;
    let t = job_locations(disk)?;
    for ticket in tickets(base) {
        let origin = job_id(ticket)?;
        for job in rows(&ticket["items"]) {
            let id = job_id(job)?;
            let local = m.get(&id);
            let published = t.get(&id);
            let Some((dest, _)) = local
                .filter(|(tag, _)| *tag != origin)
                .or_else(|| published.filter(|(tag, _)| *tag != origin))
            else {
                continue;
            };
            let value = merge(
                Some(job),
                Some(local.map_or(job, |x| x.1)),
                Some(published.map_or(job, |x| x.1)),
                "",
            )?
            .ok_or(INVALID)?;
            let mut item = Some(value);
            for parent in tickets_mut(merged)? {
                let target = &job_id(parent)? == dest;
                if !target && parent.get("items").is_none() {
                    continue;
                }
                let children = parent
                    .as_object_mut()
                    .ok_or(INVALID)?
                    .entry("items")
                    .or_insert_with(|| json!([]))
                    .as_array_mut()
                    .ok_or(INVALID)?;
                children.retain_mut(|r| {
                    if key(&r["id"]) != id {
                        return true;
                    }
                    if target {
                        if let Some(value) = item.take() {
                            *r = value;
                            return true;
                        }
                    }
                    false
                });
                if target {
                    if let Some(value) = item.take() {
                        children.push(value);
                    }
                }
            }
            if item.is_some() {
                return Err(Error::Conflict(
                    "The job destination changed during the save.",
                ));
            }
        }
    }
    Ok(())
}

fn note(entry: &Value) -> String {
    if entry.is_object() {
        format!("{}: {}", text(&entry["heading"]), text(&entry["body"]))
            .trim_matches([':', ' '])
            .to_owned()
    } else {
        key(entry)
    }
}

fn preserve(job: &mut Value, prior: &Value, stamp: &str) -> Result<()> {
    let old = &prior["prepared"];
    if !old.is_object() {
        return Ok(());
    }
    let new = &job["prepared"];
    let earlier = rows(&new["earlier"]);
    let mut seen: HashSet<String> = earlier.iter().map(|r| text(&r["text"]).into()).collect();
    let carried: Vec<_> = rows(&old["earlier"])
        .iter()
        .filter(|r| r.is_object() && !seen.contains(text(&r["text"])))
        .collect();
    seen.extend(carried.iter().map(|r| text(&r["text"]).to_owned()));
    let mut dropped = Vec::new();
    for field in ["findings", "notes"] {
        for row in rows(&old[field]) {
            if rows(&new[field]).contains(row) {
                continue;
            }
            let words = note(row);
            if !words.is_empty() && seen.insert(words.clone()) {
                dropped.push(json!({"at":stamp,"text":words}));
            }
        }
    }
    if dropped.is_empty() && carried.is_empty() {
        return Ok(());
    }
    dropped.extend(earlier.iter().cloned());
    dropped.extend(carried.into_iter().cloned());
    dropped.truncate(EARLIER_KEPT);
    if job["prepared"].is_null() {
        job["prepared"] = json!({});
    }
    job["prepared"]
        .as_object_mut()
        .ok_or(INVALID)?
        .insert("earlier".into(), Value::Array(dropped));
    Ok(())
}

fn prune(job: &mut Value) -> Result<()> {
    let Some(ticks) = job.get("steps_done").and_then(Value::as_object) else {
        return Ok(());
    };
    let steps: HashSet<_> = rows(&job["steps"])
        .iter()
        .map(|v| text(v).to_owned())
        .collect();
    if !ticks.is_empty() && ticks.keys().all(|k| steps.contains(k.as_str())) {
        return Ok(());
    }
    let obj = job.as_object_mut().ok_or(INVALID)?;
    let ticks = obj
        .get_mut("steps_done")
        .and_then(Value::as_object_mut)
        .ok_or(INVALID)?;
    ticks.retain(|k, _| steps.contains(k.as_str()));
    if ticks.is_empty() {
        obj.remove("steps_done");
    }
    Ok(())
}

fn guard(disk: &Value, after: &mut Value, stamp: &str) -> Result<()> {
    let old = job_locations(disk)?;
    let known = job_locations(after)?;
    let prev: HashMap<_, _> = tickets(disk).iter().map(|t| (key(&t["id"]), t)).collect();
    let present: HashSet<_> = tickets(after).iter().map(|t| key(&t["id"])).collect();
    if old
        .iter()
        .any(|(number, (tag, _))| present.contains(tag) && !known.contains_key(number))
    {
        return Err(Error::Invalid("The board was not written because it would lose a numbered job. Close or move the job first."));
    }
    for ticket in tickets_mut(after)? {
        let tag = job_id(ticket)?;
        let mut existing: Vec<_> = rows(&ticket["items"])
            .iter()
            .filter(|row| old.contains_key(&key(&row["id"])))
            .collect();
        for job in rows(&ticket["items"]) {
            if old.contains_key(&job_id(job)?) {
                continue;
            }
            if same_new_job(job, &existing)?.is_some() {
                return Err(Error::Invalid(
                    "A new job repeats active item details on this ticket.",
                ));
            }
            existing.push(job);
        }
        for field in ["events", "threads"] {
            let before = prev.get(&tag).map_or(&[][..], |row| rows(&row[field]));
            if let Some(kept) = dedup_new(field, before, rows(&ticket[field])) {
                ticket[field] = Value::Array(kept);
            }
        }
        for item in ticket
            .get_mut("items")
            .and_then(Value::as_array_mut)
            .into_iter()
            .flatten()
        {
            if let Some((_, prior)) = old.get(&job_id(item)?) {
                preserve(item, prior, stamp)?
            }
            prune(item)?;
        }
    }
    Ok(())
}

fn resolve(
    base: Option<&Value>,
    mine: &Value,
    disk: &Value,
    stamp: &str,
    statuses: &[Value],
) -> Result<Value> {
    board::validate(mine, statuses)?;
    let mut after = mine.clone();
    if let Some(base) = base {
        allocate(base, &mut after, disk)?;
        let mut result = merge(Some(base), Some(&after), Some(disk), "")?.ok_or(INVALID)?;
        reconcile(base, &after, disk, &mut result)?;
        after = result;
    }
    guard(disk, &mut after, stamp)?;
    board::validate(&after, statuses)?;
    Ok(after)
}

// Direct saves can modify only these fields. Return the repairs, so a caller
// holding a reference to a live ticket sees the same object after saving.
// A three-way merge can move rows and must return the replacement document.
fn repairs(mine: &Value, result: &Value) -> Value {
    let mut fixes = Vec::new();
    for (ti, (left, right)) in tickets(mine).iter().zip(tickets(result)).enumerate() {
        for field in ["events", "threads"] {
            if left[field] != right[field] {
                fixes.push(json!([ti, null, field, right[field]]));
            }
        }
        for (ji, (a, b)) in rows(&left["items"])
            .iter()
            .zip(rows(&right["items"]))
            .enumerate()
        {
            for field in ["prepared", "steps_done"] {
                if a.get(field) != b.get(field) {
                    fixes.push(json!([ti, ji, field, b[field]]));
                }
            }
        }
    }
    json!({"fixes":fixes})
}

fn disk_board(db: &Connection, req: &Value) -> Result<(Value, Vec<u8>)> {
    let path = Path::new(db.path().ok_or(Error::Storage)?).with_file_name("board.json");
    if req.get("signature") == Some(&Value::Null) {
        return match fs::symlink_metadata(path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok((Value::Null, Vec::new())),
            _ => Err(CHANGED),
        };
    }
    let signature = req["signature"].as_str().ok_or(INVALID)?;
    let file = open_board(&path)?;
    verify_file(&file.metadata()?, signature)?;
    let mut raw = Vec::new();
    (&file).take(MAX_BOARD + 1).read_to_end(&mut raw)?;
    if raw.len() as u64 > MAX_BOARD {
        return Err(INVALID);
    }
    verify_file(&file.metadata()?, signature)?;
    verify_file(
        &fs::symlink_metadata(&path).map_err(|_| CHANGED)?,
        signature,
    )?;
    #[cfg(windows)]
    {
        use sha2::{Digest, Sha256};
        if req["content_hash"] != crate::hex(&Sha256::digest(&raw)) {
            return Err(CHANGED);
        }
    }
    let board: Value = serde_json::from_slice(&raw)?;
    if !board["tickets"].is_array() {
        return Err(INVALID);
    }
    Ok((board, raw))
}

pub fn run(db: &Connection, req: &Value) -> Result<Value> {
    use sha2::{Digest, Sha256};
    let (disk, original) = disk_board(db, req)?;
    let base = match req.get("base") {
        None | Some(Value::Null) => None,
        Some(Value::String(raw)) if !disk.is_null() && raw.len() as u64 <= MAX_BOARD => {
            let doc: Value = serde_json::from_str(raw)?;
            if !doc["tickets"].is_array() {
                return Err(INVALID);
            }
            Some(doc)
        }
        _ => return Err(INVALID),
    };
    let stamp = req["stamp"]
        .as_str()
        .filter(|s| s.len() <= 48)
        .ok_or(INVALID)?;
    let options = req["statuses"].as_array().ok_or(INVALID)?;
    let text = req["mine_text"]
        .as_str()
        .filter(|s| s.len() as u64 <= MAX_BOARD)
        .ok_or(INVALID)?;
    let mine: Value = serde_json::from_str(text)?;
    let result = resolve(base.as_ref(), &mine, &disk, stamp, options)?;
    // Preserve the caller's ordering on an ordinary save. A replay keeps
    // the exact original bytes, including any compact Today edit.
    let mut rewritten;
    let changed = result != disk;
    let bytes = if !changed {
        original.as_slice()
    } else if result == mine {
        text.as_bytes()
    } else {
        rewritten = serde_json::to_vec_pretty(&result)?;
        rewritten.push(b'\n');
        rewritten.as_slice()
    };
    if bytes.len() as u64 > MAX_BOARD {
        return Err(INVALID);
    }
    let mut receipt = if base.is_some() {
        json!({})
    } else {
        repairs(&mine, &result)
    };
    receipt["hash"] = Value::String(crate::hex(&Sha256::digest(bytes)));
    receipt["published"] = Value::Bool(changed);
    if changed {
        let path = Path::new(db.path().ok_or(Error::Storage)?).with_file_name("board.json");
        crate::job_write::publish(&path, bytes, req["signature"].as_str())?;
    }
    Ok(receipt)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinguish_removal_from_null_and_merge_disjoint_fields() {
        let old = json!({"gone": 2, "cleared": true, "label": "old", "steps":["start"]});
        let local = json!({"cleared": null, "label": "old", "steps":["local"]});
        let published = json!({"gone": 2, "cleared": true, "label":"new", "steps":["other"]});
        let result = merge(Some(&old), Some(&local), Some(&published), "")
            .unwrap()
            .unwrap();
        assert_eq!(
            result,
            json!({"cleared":null,"label":"new","steps":["local"]})
        );
    }

    #[test]
    fn distinguish_document_tabs_and_normalize_message_aliases() {
        let doc = "https://docs.google.com/document/d/1/edit";
        assert_eq!(
            source_url(&format!("{doc}?foo=2&tab=t.a#ref")),
            format!("{doc}?tab=t.a")
        );
        assert_ne!(
            source_url(&format!("{doc}?tab=t.a")),
            source_url(&format!("{doc}?tab=t.b"))
        );
        let url = "https://app.asana.com/1/111/task/222/comment/333";
        let alias = "https://app.asana.com/1/111/project/444/task/222/comment/333";
        assert_eq!(source_url(alias), url);
        let first = json!({"source_url":url, "who":"A", "on":"2026-01-01", "at":"10:30", "what":"Done", "where":"chat"});
        let second = json!({"source_url":alias,"who":"A, B", "at":"2026-01-01T10:30:24Z","what":"Approved release"});
        let other =
            json!({"source_url":url, "who":"C", "on":"2026-01-01", "at":"10:30","what":"Ready"});
        let merged = merge_sources("events", &[], &[second, other.clone()], &[first]).unwrap();
        assert_eq!(merged.len(), 2);
        assert_eq!(merged[0]["what"], "Approved release");
        assert_eq!(merged[0]["where"], "chat");
        assert_eq!(merged[1], other);
    }

    #[test]
    fn archive_preserves_recent_notes_with_a_bound() {
        let history: Vec<_> = (0..EARLIER_KEPT)
            .map(|i| json!({"text": i.to_string()}))
            .collect();
        let prior =
            json!({"prepared":{"earlier":history,"notes":[{"heading":"担当","body":"田中"}]}});
        let mut job = json!({});
        preserve(&mut job, &prior, "now").unwrap();
        let archive = rows(&job["prepared"]["earlier"]);
        assert_eq!(archive.len(), EARLIER_KEPT);
        assert_eq!(archive[0], json!({"text":"担当: 田中","at":"now"}));
        assert_eq!(archive[1], history[0]);
        assert_eq!(archive.last(), history.get(EARLIER_KEPT - 2));
    }

    #[test]
    fn identical_followups_on_different_new_jobs_are_not_replays() {
        let base = json!({"next_id":1, "tickets":[{"id":"a","items":[]}]});
        let first = json!({"next_id":3,"tickets":[{"id":"a","items":[
            {"id":1,"title":"First"},{"id":2,"title":"Confirm","after":1}
        ]}]});
        let mut second = first.clone();
        second["tickets"][0]["items"][0]["title"] = json!("Second");
        let result = resolve(Some(&base), &second, &first, "now", &[]).unwrap();
        let jobs = job_locations(&result).unwrap();
        assert_eq!(jobs.len(), 4);
        assert_eq!(jobs["2"].1["after"], 1);
        assert_eq!(jobs["4"].1["after"], 3);
        assert_eq!(jobs["3"].1["title"], "Second");
    }

    #[test]
    fn replayed_dependency_chains_can_have_different_local_numbers() {
        let base = json!({"next_id":1, "tickets":[{"id":"a","items":[]}]});
        let disk = json!({"next_id":3,"tickets":[{"id":"a","items":[
            {"id":1,"title":"Review"},{"id":2,"title":"Confirm","after":1}
        ]}]});
        let mine = json!({"next_id":5,"tickets":[{"id":"a","items":[
            {"id":1,"title":"Other"},{"id":3,"title":"Confirm","after":2},
            {"id":2,"title":"Review"},{"id":4,"title":"Follow","after":3}
        ]}]});
        let result = resolve(Some(&base), &mine, &disk, "now", &[]).unwrap();
        let jobs = job_locations(&result).unwrap();
        assert_eq!(jobs.len(), 4);
        assert_eq!(jobs["4"].1["after"], 2);
        assert_eq!(jobs["2"].1["after"], 1);
        assert_eq!(jobs["5"].1["title"], "Other");
    }

    #[test]
    fn edits_follow_a_moved_job_across_tickets() {
        let base = json!({"next_id":2,"tickets":[
            {"id":"a","items":[{"id":1,"title":"Old"}]}, {"id":"b","items":[]}
        ]});
        let mut local = base.clone();
        let mut published = base.clone();
        let mut job = local["tickets"][0]["items"]
            .as_array_mut()
            .unwrap()
            .pop()
            .unwrap();
        job["title"] = json!("Renamed");
        local["tickets"][1]["items"] = json!([job]);
        published["tickets"][0]["items"][0]["state"] = json!("done");
        for (mine, disk) in [(&local, &published), (&published, &local)] {
            let result = resolve(Some(&base), mine, disk, "now", &[]).unwrap();
            assert_eq!(result["tickets"][0]["items"], json!([]));
            assert_eq!(
                result["tickets"][1]["items"],
                json!([{"id":1,"title":"Renamed","state":"done"}])
            );
        }
    }
}
