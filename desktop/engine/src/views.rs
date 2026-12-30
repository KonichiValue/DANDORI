//! Today workspace commands. The caller runs each command in a single
//! transaction so the revision and the rows it describes always agree.
use crate::{apply, change, digest, prefs, token, Error, Result};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

const BAD_PREFS: Error = Error::Invalid("Check workspace preferences.");
const STALE_EDIT: Error =
    Error::Conflict("A newer version is available. Compare the changes before saving.");

pub fn run(db: &Connection, op: &str, req: &Value) -> Result<Value> {
    if op == "snapshot" {
        return snapshot(db, req);
    }
    let now = req["now"]
        .as_i64()
        .ok_or(Error::Invalid("Invalid timestamp."))?;
    match op {
        "configure" => configure(db, &req["data"], req["rev"].as_i64().ok_or(BAD_PREFS)?, now)?,
        "edit" => edit(db, req["action"].as_str().unwrap_or(""), &req["body"], now)?,
        _ => return Err(Error::Invalid("Unknown workspace action.")),
    }
    Ok(Value::Null)
}

pub(super) fn validate(data: &Value) -> Result<()> {
    // Verify the exact field set so copying a profile cannot copy credentials.
    // Profiles from earlier releases have no textSize and use Standard.
    let size = data.get("textSize");
    if data.as_object().map(|p| p.len()) != Some(9 + usize::from(size.is_some()))
        || size.is_some_and(|v| !matches!(v.as_str(), Some("small" | "standard" | "large")))
        || !matches!(data["role"].as_str(), Some("cdl" | "ce" | "custom"))
        || !matches!(
            data["ai"].as_str(),
            Some(
                "off"
                    | "claude-desktop"
                    | "claude-code"
                    | "codex"
                    | "cursor"
                    | "grok-build"
                    | "chatgpt"
            )
        )
        || !matches!(
            data["theme"].as_str(),
            Some(
                "system"
                    | "light"
                    | "dark"
                    | "desk"
                    | "plain"
                    | "kraken"
                    | "ukiyoe"
                    | "ai"
                    | "sakura"
                    | "christmas"
                    | "sheep"
                    | "koke"
                    | "sumi"
                    | "yoru"
            )
        )
        || !matches!(data["interval"].as_i64(), Some(0 | 2 | 5 | 15 | 30))
        || !data["name"]
            .as_str()
            .is_some_and(|s| s.chars().nth(80).is_none())
        || !["home", "alerts", "quiet", "share"]
            .iter()
            .all(|k| data[*k].is_boolean())
    {
        return Err(BAD_PREFS);
    }
    Ok(())
}

/// Authorize the active profile and select one item in the same transaction.
/// Private notes, undo history, URLs and the board shadow never enter the pipe.
pub fn evidence(db: &Connection, req: &Value) -> Result<Value> {
    let (rev, settings) = prefs(db)?;
    validate(&settings)?;
    if settings["ai"] == "off" {
        return Err(Error::Conflict("Choose an assistant in Settings."));
    }
    let id = req["item"].as_i64().ok_or(Error::Missing)?;
    let mut query = db.prepare_cached(
        "SELECT r.hash, r.edit, r.src, coalesce(s.feature,'work'), r.data
         FROM records r LEFT JOIN sources s ON r.src=s.id
         WHERE r.id=? AND (r.src IN ('desk','local') OR (s.error='' AND s.blocked=0))",
    )?;
    let mut rows = query.query([id])?;
    let row = rows.next()?.ok_or(STALE_EDIT)?;
    let data: Value = serde_json::from_str(row.get_ref(4)?.as_str().map_err(|_| Error::Storage)?)?;
    let mut item = json!({"id":id, "revision":row.get::<_, String>(0)?,
        "edit":row.get::<_,i64>(1)?, "source":row.get::<_, String>(2)?,
        "feature":row.get::<_, String>(3)?});
    for field in ["title", "text", "author", "updated_at", "status"] {
        if let Some(value) = data.get(field) {
            item[field] = value.clone();
        }
    }
    let access = json!({"role":settings["role"],"ai":settings["ai"]});
    Ok(Value::Array(vec![Value::from(rev), access, item]))
}

fn configure(db: &Connection, data: &Value, rev: i64, now: i64) -> Result<()> {
    validate(data)?;
    let (old, before) = prefs(db)?;
    if rev != old {
        return Err(Error::Conflict(
            "Settings changed in another window. Reopen settings.",
        ));
    }
    db.execute(
        "INSERT OR REPLACE INTO prefs VALUES(1,?,?)",
        params![rev.checked_add(1).ok_or(Error::Storage)?, data.to_string()],
    )?;
    if before["interval"] != data["interval"] {
        db.execute("UPDATE sources SET due=? WHERE blocked=0", [now])?;
    }
    change(db, 0, "settings", now)?;
    Ok(())
}

fn edit(db: &Connection, action: &str, body: &Value, now: i64) -> Result<()> {
    match action {
        "add" => {
            let title = body["title"]
                .as_str()
                .map(str::trim)
                .filter(|title| !title.is_empty() && title.chars().nth(500).is_none())
                .ok_or(Error::Invalid("Enter a task up to 500 characters."))?;
            let mut item = json!({"title":title, "id":token()?});
            item["revision"] = Value::String(digest(&item));
            apply(db, "local", &[item], now, true)?;
        }
        "review" => {
            // Only acknowledge items visible at the user's last paint. Newer
            // changes to the same IDs must remain in the review queue.
            let through = body["through"]
                .as_i64()
                .filter(|n| *n >= 0)
                .ok_or(Error::Invalid("Missing change number."))?;
            let ids = body["ids"]
                .as_array()
                .filter(|v| !v.is_empty() && v.len() <= 500)
                .ok_or(Error::Invalid("Select up to 500 updates."))?;
            let mut ack = db.prepare_cached(
                "UPDATE records SET seen=seq WHERE id=? AND seq<=? AND seen<>seq AND done=0",
            )?;
            for id in ids {
                let id = id
                    .as_i64()
                    .filter(|n| *n > 0)
                    .ok_or(Error::Invalid("Invalid update."))?;
                if ack.execute([id, through])? > 0 {
                    change(db, id, "read", now)?;
                }
            }
        }
        "read" => {
            let through = body["through"]
                .as_i64()
                .filter(|n| *n >= 0)
                .ok_or(Error::Invalid("Missing change number."))?;
            db.execute(
                "UPDATE records SET seen=seq WHERE seq<=? AND seen<>seq",
                [through],
            )?;
            change(db, 0, "read", now)?;
        }
        "done" | "undo" | "note" => {
            let id = body["id"].as_i64().ok_or(STALE_EDIT)?;
            let edit = body["edit"].as_i64().ok_or(STALE_EDIT)?;
            let rev = body["revision"].as_str().ok_or(STALE_EDIT)?;
            let matches: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM records WHERE id=? AND edit=? AND hash=?)",
                params![id, edit, rev],
                |row| row.get(0),
            )?;
            if !matches {
                return Err(STALE_EDIT);
            }
            let note = if action == "note" {
                Some(
                    body["note"]
                        .as_str()
                        .filter(|note| note.chars().nth(20_000).is_none())
                        .ok_or(Error::Invalid("Keep notes under 20,000 characters."))?,
                )
            } else {
                None
            };
            let seq = change(db, id, action, now)?;
            if action == "done" {
                db.execute(
                    "UPDATE records SET done=1-done, edit=edit+1, seq=?1, seen=?1 WHERE id=?2",
                    [seq, id],
                )?;
            } else {
                // All expressions see the pre-update row. Undo swaps the two
                // versions locally without loading either into the protocol.
                db.execute(
                    "UPDATE records SET previous=note, note=coalesce(?1,previous),
                           basis=CASE WHEN ?1 IS NULL THEN '' ELSE hash END, edit=edit+1,
                           seq=?2, seen=?2 WHERE id=?3",
                    params![note, seq, id],
                )?;
            }
        }
        _ => return Err(Error::Invalid("Invalid action.")),
    }
    Ok(())
}

fn sources(db: &Connection) -> Result<Vec<Value>> {
    // Never include the private configuration, cursor or active lease.
    let mut stmt = db.prepare_cached(
        "SELECT id,label,feature,account,generation,checked,due,
        expires,blocked,error,retry FROM sources ORDER BY label,id",
    )?;
    let mut rows = stmt.query([])?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        out.push(json!({
            "id":r.get::<_,String>(0)?, "label":r.get::<_,String>(1)?,
            "feature":r.get::<_,String>(2)?, "account":r.get::<_,String>(3)?,
            "generation":r.get::<_,String>(4)?, "checked":r.get::<_,Option<i64>>(5)?,
            "due":r.get::<_,i64>(6)?, "expires":r.get::<_,i64>(7)?,
            "blocked":r.get::<_,i64>(8)?, "error":r.get::<_,String>(9)?,
            "retry":r.get::<_,i64>(10)?
        }));
    }
    Ok(out)
}

// Send field names once for a table. Keep named objects for the reference
// protocol so compatibility tests can compare both representations.
const COLUMNS: [&str; 17] = [
    "id",
    "source",
    "revision",
    "title",
    "summary",
    "author",
    "date",
    "status",
    "seq",
    "stamp",
    "done",
    "seen",
    "edit",
    "has_note",
    "stale",
    "draft_count",
    "job",
];

fn prefix(text: &str, count: usize) -> &str {
    text.char_indices()
        .nth(count)
        .map_or(text, |(end, _)| &text[..end])
}

fn items(db: &Connection, start: i64, limit: i64, compact: bool) -> Result<Vec<Value>> {
    let mut stmt = db.prepare_cached(
        "SELECT id,src,remote,hash,stamp,seq,seen,done,edit,length(note)>0,
                length(note)>0 AND basis<>hash,data
         FROM records WHERE seq>? ORDER BY seq DESC LIMIT ?",
    )?;
    let mut rows = stmt.query([start, limit])?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let data: Value =
            serde_json::from_str(r.get_ref(11)?.as_str().map_err(|_| Error::Storage)?)?;
        let source = r.get::<_, String>(1)?;
        let desk = source == "desk";
        let text = |key: &str| data[key].as_str().unwrap_or("");
        let row: [Value; COLUMNS.len()] = [
            r.get::<_, i64>(0)?.into(),
            source.into(),
            r.get::<_, String>(3)?.into(),
            prefix(text("title"), 500).into(),
            prefix(text("text"), 250).into(),
            text("author").into(),
            text("starts_at").into(),
            text("status").into(),
            r.get::<_, i64>(5)?.into(),
            r.get::<_, i64>(4)?.into(),
            r.get::<_, bool>(7)?.into(),
            r.get::<_, i64>(6)?.into(),
            r.get::<_, i64>(8)?.into(),
            r.get::<_, bool>(9)?.into(),
            r.get::<_, bool>(10)?.into(),
            Value::from(if desk {
                data["draft_count"].as_i64().unwrap_or(0)
            } else {
                0
            }),
            Value::from(if desk {
                r.get::<_, String>(2)?
            } else {
                String::new()
            }),
        ];
        out.push(if compact {
            Value::Array(Vec::from(row))
        } else {
            Value::Object(COLUMNS.into_iter().map(String::from).zip(row).collect())
        });
    }
    Ok(out)
}

fn snapshot(db: &Connection, req: &Value) -> Result<Value> {
    let after = req
        .get("after")
        .map_or(Some(0), Value::as_i64)
        .filter(|n| *n >= 0)
        .ok_or(Error::Invalid("Invalid revision."))?;
    let limit = req
        .get("limit")
        .map_or(Some(-1), Value::as_i64)
        .ok_or(Error::Invalid("Invalid limit."))?;
    // SQLite can resolve each aggregate with an individual index lookup.
    let (low, seq): (i64,i64) = db.prepare_cached(
        "SELECT coalesce((SELECT min(seq) FROM journal),0), coalesce((SELECT max(seq) FROM journal),0)")?
        .query_row([], |r| Ok((r.get(0)?,r.get(1)?)))?;
    if after != 0 && after == seq {
        return Ok(json!({"seq":seq, "same":true}));
    }
    let reset = after == 0 || after < low || after > seq;
    let start = if reset { 0 } else { after };
    let (rev, settings) = prefs(db)?;
    validate(&settings)?;
    let mut result = json!({"seq":seq,"reset":reset,"rev":rev,"prefs":settings});
    result["sources"] = Value::Array(sources(db)?);
    let compact = req["compact"] == true;
    if compact {
        result["columns"] = json!(COLUMNS);
    }
    result["items"] = Value::Array(items(db, start, limit, compact)?);
    let removed = db
        .prepare_cached("SELECT item FROM journal WHERE seq>? AND kind='removed'")?
        .query_map([start], |r| r.get::<_, i64>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    result["removed"] = json!(removed);
    // A concurrent incoming change may supersede an earlier acknowledgement.
    let mut seen = Vec::new();
    if !reset {
        let first = db
            .prepare_cached(
                "SELECT item FROM journal WHERE seq>? AND kind='read' ORDER BY item LIMIT 1",
            )?
            .query_row([start], |r| r.get::<_, i64>(0))
            .optional()?;
        if first == Some(0) {
            seen = db
                .prepare_cached("SELECT id FROM records WHERE seen=seq ORDER BY id")?
                .query_map([], |r| r.get::<_, i64>(0))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
        } else if first.is_some() {
            seen = db.prepare_cached("SELECT id FROM records WHERE id IN (SELECT item FROM journal WHERE seq>? AND kind='read') AND seen=seq ORDER BY id")?
                .query_map([start], |r| r.get::<_, i64>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
        }
    }
    result["seen"] = json!(seen);
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn setup() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        crate::init(&db).unwrap();
        db
    }

    fn list(db: &Connection, after: i64) -> Value {
        run(db, "snapshot", &json!({"after":after,"limit":-1})).unwrap()
    }

    fn patch(db: &Connection, action: &str, body: &Value) -> Result<Value> {
        run(db, "edit", &json!({"action":action,"body":body,"now":100}))
    }

    #[test]
    fn unicode_edits_conflict_and_undo_preserves_private_notes() {
        let db = setup();
        assert!(patch(&db, "add", &json!({"title":"日".repeat(501)})).is_err());
        patch(&db, "add", &json!({"title":"　確認 📝　"})).unwrap();
        let first = list(&db, 0);
        let mut item = first["items"][0].clone();
        assert_eq!(item["title"], "確認 📝");
        let cursor = first["seq"].as_i64().unwrap();
        assert_eq!(list(&db, cursor), json!({"seq":cursor,"same":true}));
        item["note"] = json!("PRIVATE 確認");
        patch(&db, "note", &item).unwrap();
        assert!(matches!(patch(&db, "done", &item), Err(Error::Conflict(_))));
        let delta = list(&db, cursor);
        assert_eq!(delta["reset"], false);
        assert_eq!(delta["items"][0]["has_note"], true);
        assert!(!delta.to_string().contains("PRIVATE"));
        let mut next = delta["items"][0].clone();
        next["note"] = json!("New wording");
        patch(&db, "note", &next).unwrap();
        patch(&db, "undo", &list(&db, 0)["items"][0]).unwrap();
        let note: String = db
            .query_row("SELECT note FROM records", [], |r| r.get(0))
            .unwrap();
        assert_eq!(note, "PRIVATE 確認");
        let undone = list(&db, 0);
        assert_eq!(undone["items"][0]["stale"], true);
        patch(&db, "done", &undone["items"][0]).unwrap();
        assert_eq!(list(&db, 0)["items"][0]["done"], true);
    }

    #[test]
    fn preferences_allow_only_expected_fields_and_reject_racing_saves() {
        let db = setup();
        let (rev, mut data) = prefs(&db).unwrap();
        validate(&data).unwrap();
        data["textSize"] = json!("large");
        data["theme"] = json!("christmas");
        data["name"] = json!("名前".repeat(40));
        data["ai"] = json!("grok-build");
        let req = json!({"data":data,"rev":rev,"now":10});
        run(&db, "configure", &req).unwrap();
        assert!(matches!(
            run(&db, "configure", &req),
            Err(Error::Conflict(_))
        ));
        for (k, v) in [
            ("secret", json!("test")),
            ("interval", json!(true)),
            ("alerts", json!(1)),
            ("theme", json!("external")),
            ("textSize", json!("unbounded")),
            ("textSize", Value::Null),
        ] {
            let mut invalid = data.clone();
            invalid[k] = v;
            assert!(matches!(
                configure(&db, &invalid, rev + 1, 20),
                Err(Error::Invalid(_))
            ));
        }
        let result = list(&db, 0);
        assert_eq!(result["prefs"], data);
        assert_eq!(result["rev"], rev + 1);
    }

    #[test]
    fn concurrent_receipts_and_journal_gaps() {
        let db = setup();
        db.execute("INSERT INTO sources(id,label,feature,account,generation,checked,due,config,cursor,lease)
            VALUES('test.work','Work','work','test','gen',NULL,5,'PRIVATE','PRIVATE','PRIVATE')",[]).unwrap();
        let mut row =
            json!({"id":"PRIVATE","revision":"rev1","title":"ラベル","text":"話".repeat(252)});
        apply(&db, "test.work", &[row.clone()], 0, true).unwrap();
        let before = list(&db, 0);
        let cursor = before["seq"].as_i64().unwrap();
        assert!(!before.to_string().contains("PRIVATE"));
        assert_eq!(before["items"][0]["summary"], "話".repeat(250));
        row["revision"] = json!("rev2");
        apply(&db, "test.work", &[row], 1, false).unwrap();
        assert!(matches!(
            patch(&db, "done", &before["items"][0]),
            Err(Error::Conflict(_))
        ));
        patch(&db, "read", &json!({"through":cursor})).unwrap();
        let update = list(&db, cursor);
        assert_eq!(update["seen"], json!([]));
        assert_eq!(update["items"][0]["seen"], 0);
        let last = update["seq"].as_i64().unwrap();
        patch(&db, "read", &json!({"through":last})).unwrap();
        let ack = list(&db, last);
        assert_eq!(ack["seen"], json!([before["items"][0]["id"]]));
        assert_eq!(ack["items"], json!([]));
        db.execute("DELETE FROM journal WHERE seq<=?", [cursor])
            .unwrap();
        assert_eq!(list(&db, cursor)["reset"], true);
        assert_eq!(list(&db, last + 100)["reset"], true);
        patch(&db, "add", &json!({"title":"Second"})).unwrap();
        let limited = run(&db, "snapshot", &json!({"limit":1})).unwrap();
        assert_eq!(limited["items"].as_array().unwrap().len(), 1);
        assert_eq!(limited["items"][0]["title"], "Second");
    }
}
