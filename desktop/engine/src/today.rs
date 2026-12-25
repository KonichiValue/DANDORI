//! The browser controls only the action body. The host supplies a separate
//! trusted envelope with the clock, active board and desktop state. One
//! transaction serves an item, its access policy and the revision it belongs to.
use crate::{digest, packet, projection, views, Error, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::{fs, path::Path};

const CHANGED: Error = Error::Conflict("The board changed. Checking again automatically.");
const STALE: Error = Error::Conflict("Review current evidence and assistant settings.");

pub fn read_only(req: &Value) -> bool {
    matches!(
        req["body"]["action"].as_str(),
        Some("state" | "detail" | "packet" | "ask" | "confirm")
    )
}

fn current_file(db: &Connection, req: &Value) -> Result<()> {
    let expected = req.get("expected_board").ok_or(CHANGED)?;
    let path = Path::new(db.path().ok_or(Error::Storage)?).with_file_name("board.json");
    match fs::symlink_metadata(path) {
        Ok(meta) => projection::verify_file(&meta, expected.as_str().ok_or(CHANGED)?),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound && expected.is_null() => Ok(()),
        Err(_) => Err(CHANGED),
    }
}

fn state(db: &Connection, req: &Value) -> Result<Value> {
    let after = req["body"]
        .get("after")
        .map_or(Some(0), Value::as_i64)
        .filter(|n| *n >= 0)
        .ok_or(Error::Invalid("Invalid revision."))?;
    let day = req["today"].as_str().ok_or(Error::Missing)?;
    let managed = req["legacy"].as_bool().ok_or(Error::Missing)?;
    let mut data = views::run(db, "snapshot", &json!({"after":after,"compact":true}))?;
    if managed && data["rev"] == 0 {
        data["prefs"]["theme"] = json!("desk");
        data["prefs"]["home"] = json!(true);
        data["prefs"]["role"] = json!("cdl");
    }
    // The SQLite change sequence alone cannot represent a board-only change
    // or the start of a new local day. Use the same cursor as the source desk.
    data["deliveryRevision"] = if let Some(sig) = req["expected_board"].as_str() {
        let identity: String = db
            .prepare_cached("SELECT token FROM identity WHERE id=1")?
            .query_row([], |r| r.get(0))?;
        json!(&digest(&json!([identity, sig, day]))[..24])
    } else {
        Value::Null
    };
    for field in [
        "desktop",
        "legacy",
        "today",
        "now",
        "deskTheme",
        "deliveryCursor",
    ] {
        data[field] = req[field].clone();
    }
    data["storage"] = json!("rust");
    Ok(data)
}

fn review(db: &Connection, body: &Value, ask: bool) -> Result<Value> {
    let evidence = views::evidence(db, &json!({"item":body["id"]}))?;
    if ask && (evidence[1]["ai"] != "claude-code" || body["approved"] != true) {
        return Err(Error::Invalid(
            "Choose Claude Code and review what you are sharing.",
        ));
    }
    if body["revision"] != evidence[2]["revision"]
        || (ask || body.get("edit").is_some()) && body["edit"] != evidence[2]["edit"]
        || body.get("profile").is_some_and(|rev| rev != &evidence[0])
    {
        return Err(STALE);
    }
    let request = packet::request(
        &json!({"record":evidence[2],"role":evidence[1]["role"],"question":body["question"]}),
    )?;
    if !ask {
        return Ok(request);
    }
    // Only the reviewed sanitized fields have to leave the worker. Return a
    // receipt instead of a second copy of the full raw source for revalidation.
    let stamp = digest(&evidence);
    Ok(json!({"packet":request,"stamp":stamp,"access":evidence[1],"profile":evidence[0]}))
}

pub fn run(db: &Connection, req: &Value, cache: &mut projection::BoardCache) -> Result<Value> {
    let body = &req["body"];
    let action = body["action"].as_str().ok_or(Error::Missing)?;
    let guarded = matches!(
        action,
        "state" | "detail" | "packet" | "ask" | "confirm" | "note" | "undo" | "done"
    );
    if guarded {
        current_file(db, req)?;
    }
    let result = match action {
        "state" => state(db, req)?,
        "detail" => projection::detail_cached(
            db,
            &json!({
                "item":body["id"], "with_drafts":true, "signature":req["expected_board"]
            }),
            cache,
        )?,
        "packet" | "ask" => review(db, body, action == "ask")?,
        "confirm" => {
            let latest = views::evidence(db, &json!({"item":body["id"]}))?;
            if digest(&latest) != body["stamp"] {
                return Err(STALE);
            }
            Value::Null
        }
        "prefs" => {
            views::run(
                db,
                "configure",
                &json!({"data":body["prefs"],"rev":body["rev"],"now":req["now"]}),
            )?;
            json!({"ok":true})
        }
        "add" | "read" | "review" | "done" | "note" | "undo" => {
            views::run(
                db,
                "edit",
                &json!({"action":action,"body":body,"now":req["now"]}),
            )?;
            json!({"ok":true})
        }
        _ => return Err(Error::Invalid("Unknown workspace action.")),
    };
    if guarded {
        current_file(db, req)?;
    }
    Ok(result)
}
