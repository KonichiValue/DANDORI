//! Validate a delivery snapshot before it can change Today, including closed
//! jobs referenced from scripts and milestones. Never put client text in errors.
use crate::{
    projection::{drafts, job_id, truthy, unsent},
    Error, Result,
};
use regex::Regex;
use serde_json::Value;
use std::{collections::HashSet, sync::LazyLock};

const INVALID: Error =
    Error::Invalid("The existing board needs attention before it can be mirrored.");
static TRUNCATED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r#"(?i)(?:https?://|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\.(?:com|jp|energy|systems|tech|io|so|org|net)/)[^\s<>()"'`]*(?:…|\.\.\.)"#
).expect("draft link pattern")
});

fn require(ok: bool) -> Result<()> {
    if ok {
        Ok(())
    } else {
        Err(INVALID)
    }
}
fn list(value: &Value) -> Result<&[Value]> {
    if value.is_null() {
        return Ok(&[]);
    }
    value.as_array().map(Vec::as_slice).ok_or(INVALID)
}
fn strings(obj: &Value, keys: &[&str]) -> Result<()> {
    require(
        keys.iter()
            .all(|k| obj[*k].is_null() || obj[*k].is_string()),
    )
}
fn objects(obj: &Value, keys: &[&str]) -> Result<()> {
    require(
        keys.iter()
            .all(|k| obj[*k].is_null() || obj[*k].is_object()),
    )
}
fn optional_flag(v: &Value) -> bool {
    v.is_null() || v.is_boolean()
}
fn day(v: &Value) -> bool {
    let Some(date) = v.as_str() else { return false };
    let bytes = date.trim().as_bytes();
    bytes.len() == 10
        && bytes.iter().enumerate().all(|(i, b)| {
            if i == 4 || i == 7 {
                *b == b'-'
            } else {
                b.is_ascii_digit()
            }
        })
}
fn dates(obj: &Value, keys: &[&str]) -> Result<()> {
    require(keys.iter().all(|k| !truthy(&obj[*k]) || day(&obj[*k])))
}
fn present(v: &Value) -> bool {
    v.as_str().is_some_and(|s| !s.trim().is_empty())
}
fn integer(v: &Value) -> bool {
    v.is_i64() || v.is_u64()
}
fn phase(row: &Value) -> bool {
    row.is_object()
        && row
            .get("state")
            .is_none_or(|v| matches!(v.as_str(), Some("done" | "now" | "next" | "blocked")))
}
fn status(v: &Value) -> bool {
    v.is_null()
        || matches!(
            v.as_str(),
            Some("on-track" | "at-risk" | "off-track" | "done")
        )
}
fn project_status(v: &Value, options: &[Value]) -> bool {
    v.is_null()
        || v.as_str()
            .is_some_and(|s| s.is_empty() || options.is_empty() || options.contains(v))
}

fn preparation(prep: &Value) -> Result<()> {
    if prep.is_null() {
        return Ok(());
    }
    require(prep.is_object())?;
    for key in [
        "issue",
        "script",
        "open_questions",
        "decisions",
        "pushback",
        "unknowns",
    ] {
        require(prep.get(key).is_none_or(Value::is_array))?;
    }
    for block in list(&prep["script"])? {
        for line in list(&block["lines"])? {
            if (line.get("say_ja").is_some() || line.get("say_en").is_some())
                && !truthy(&line["ja_ruby"])
                && !truthy(&line["en"])
            {
                return Err(Error::Invalid(
                    "A meeting script is missing its Japanese or English spoken lines.",
                ));
            }
        }
    }
    strings(prep, &["gist"])?;
    objects(prep, &["explainer"])?;
    let exp = &prep["explainer"];
    strings(exp, &["badge", "summary", "why_say"])?;
    for key in ["flow", "visuals", "journey", "facts", "if_asked"] {
        for row in list(&exp[key])? {
            require(row.is_object() && (key != "journey" || phase(row)))?;
        }
    }
    Ok(())
}

fn materials(p: &Value) -> Result<()> {
    for entry in list(&p["earlier"])? {
        require(entry["text"].is_string())?;
    }
    for key in ["findings", "unanswered", "sources", "files"] {
        for row in list(&p[key])? {
            if row.is_string() {
                continue;
            }
            require(row.is_object() && key != "findings")?;
            if key == "files" {
                require(
                    ["path", "url", "how"].iter().any(|k| present(&row[*k]))
                        && row.get("draft").is_none_or(integer),
                )?;
            }
        }
    }
    Ok(())
}

fn job(row: &Value, options: Option<&[Value]>) -> Result<()> {
    strings(
        row,
        &[
            "title",
            "why",
            "state",
            "urgency",
            "done_when",
            "progress_note",
            "where_it_stands",
            "state_note",
        ],
    )?;
    objects(
        row,
        &[
            "remind",
            "steps_done",
            "waits_on",
            "hold",
            "draft",
            "prepared",
        ],
    )?;
    require(row["est_minutes"].is_null() || row["est_minutes"].is_number())?;
    require(row["after"].is_null() || integer(&row["after"]) || row["after"].is_string())?;
    list(&row["history"])?;
    require(list(&row["steps"])?.iter().all(Value::is_string))?;
    require(list(&row["drafts"])?.iter().all(Value::is_object))?;
    if let Some(done) = row["steps_done"].as_object() {
        require(done.values().all(Value::is_string))?;
    }
    if let Some(u) = row["urgency"].as_str() {
        require(matches!(
            u.trim().to_ascii_lowercase().as_str(),
            "today" | "this-week" | "monitor"
        ))?;
    }
    dates(row, &["due_by"])?;
    dates(&row["waits_on"], &["chase_on"])?;
    let remind = &row["remind"];
    if !remind.is_null() {
        require(day(&remind["on"]) && present(&remind["why"]))?;
        if truthy(&remind["at"]) {
            let bytes = remind["at"].as_str().ok_or(INVALID)?.trim().as_bytes();
            require(matches!(
                bytes,
                [b'0'..=b'1', b'0'..=b'9', b':', b'0'..=b'5', b'0'..=b'9']
                    | [b'2', b'0'..=b'3', b':', b'0'..=b'5', b'0'..=b'9']
            ))?;
        }
    }
    materials(&row["prepared"])?;
    let open = match row.get("state").map_or(Some("todo"), Value::as_str) {
        Some("todo" | "waiting" | "hold") => true,
        Some("done" | "sent" | "dropped") => false,
        _ => return Err(INVALID),
    };
    for draft in drafts(row) {
        require(draft.get("step").is_none_or(integer))?;
        if let Some(options) = options {
            require(project_status(&draft["asana_status"], options))?;
        }
        for (k, v) in draft.as_object().ok_or(INVALID)? {
            if !k.starts_with("body") || !truthy(v) {
                continue;
            }
            let body = v.as_str().ok_or(INVALID)?;
            if !body.trim().is_empty()
                && !matches!(k.as_str(), "body_ruby" | "body_ja" | "body" | "body_en")
            {
                return Err(Error::Invalid(
                    "A draft uses an unreadable body field. Check the original board.",
                ));
            }
            if open
                && unsent(draft)
                && (body.contains('…') || body.contains("..."))
                && TRUNCATED.is_match(body)
            {
                return Err(Error::Invalid(
                    "An unsent draft has a shortened link. Check the original board.",
                ));
            }
        }
    }
    Ok(())
}

fn linked(ids: &HashSet<String>, v: &Value) -> Result<()> {
    for id in list(v)? {
        require(if let Some(s) = id.as_str() {
            ids.contains(s)
        } else {
            integer(id) && ids.contains(&id.to_string())
        })?;
    }
    Ok(())
}
fn milestones(board: &Value, ids: &HashSet<String>) -> Result<()> {
    let mut seen = HashSet::new();
    for row in list(&board["milestones"])? {
        require(truthy(&row["id"]) && seen.insert(job_id(row)?) && present(&row["name"]))?;
        dates(row, &["target"])?;
        require(status(&row["status"]) && optional_flag(&row["in_huddle"]))?;
        for stage in list(&row["phases"])? {
            require(phase(stage) && truthy(&stage["what"]))?;
            dates(stage, &["due"])?;
            linked(ids, &stage["items"])?;
        }
        for ticket in list(&row["tickets"])? {
            require(truthy(&ticket["ref"]) || truthy(&ticket["title"]))?;
        }
        linked(ids, &row["items"])?;
    }
    let huddle = &board["huddle"];
    list(&huddle["plate"])?;
    for row in list(&huddle["milestones"])? {
        require(truthy(&row["id"]) || truthy(&row["name"]))?;
        require(
            status(&row["status"]) || matches!(row["status"].as_str(), Some("" | "not-started")),
        )?;
    }
    for row in list(&huddle["blockers"])? {
        if row.is_string() {
            continue;
        }
        require(
            truthy(&row["blocker"])
                && (row["status"].is_null()
                    || matches!(
                        row["status"].as_str(),
                        Some("" | "blocked" | "waiting" | "resolved")
                    )),
        )?;
    }
    Ok(())
}
fn priorities(prio: &Value) -> Result<()> {
    for row in list(&prio["builds"])? {
        require(truthy(&row["kt"]) && optional_flag(&row["push"]))?;
        dates(row, &["due_on", "committed_on"])?;
        for field in [
            "client_order",
            "status",
            "size",
            "wave",
            "why",
            "hold_why",
            "ticket",
        ] {
            require(!row[field].is_array() && !row[field].is_object())?;
        }
    }
    objects(prio, &["raised", "last_round"])?;
    for field in ["ordered", "not_pushed"] {
        list(&prio["last_round"][field])?;
    }
    dates(&prio["raised"], &["round"])?;
    list(&prio["raised"]["kts"])?;
    Ok(())
}

pub fn validate(board: &Value, options: &[Value]) -> Result<()> {
    let mut tickets = HashSet::new();
    let mut refs = HashSet::new();
    let mut ids = HashSet::new();
    let mut high = 0;
    objects(board, &["huddle", "prioritization"])?;
    for ticket in board["tickets"].as_array().ok_or(INVALID)? {
        let id = job_id(ticket)?;
        require(!id.trim().is_empty() && tickets.insert(id))?;
        if let Some(tag) = ticket["ref"].as_str().filter(|s| !s.is_empty()) {
            require(refs.insert(tag))?;
        }
        let asana = &ticket["asana"];
        let options = asana.is_object().then_some(options);
        if let Some(choices) = options {
            strings(asana, &["status_why"])?;
            require(project_status(&asana["status_should"], choices))?;
        }
        preparation(&ticket["prep"])?;
        for item in list(&ticket["items"])? {
            let id = job_id(item)?;
            if id.bytes().all(|b| b.is_ascii_digit()) {
                high = high.max(id.parse::<u64>().map_err(|_| INVALID)?);
            }
            if !ids.insert(id) {
                return Err(Error::Invalid(
                    "Two jobs share a number. Check the original board.",
                ));
            }
            job(item, options)?;
        }
    }
    require(board["next_id"].as_u64().is_some_and(|n| n > high))?;
    for row in list(&board["script"]["before_start"])? {
        require(row.is_string() || row.is_object())?;
    }
    milestones(board, &ids)?;
    priorities(&board["prioritization"])
}
