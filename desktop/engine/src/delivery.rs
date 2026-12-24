//! Pure transitions for the delivery desk. The file owner sends a projection
//! of one job and commits the resulting patch under the existing board lock.
//! The transition never contacts a provider or receives private draft bodies.
use crate::{Error, Result};
use serde_json::{json, Value};

const INVALID: Error = Error::Invalid("Review the latest job before changing it.");

fn log(job: &mut Value, at: &str, note: &str) {
    let state = job["state"].as_str().unwrap_or("todo");
    let entry = json!({"at":at,"state":state,"note":note});
    job["history"]
        .as_array_mut()
        .expect("new history")
        .push(entry);
}
fn move_to(
    job: &mut Value,
    state: &str,
    at: &str,
    note: &str,
    who: &str,
    chase: &str,
) -> Result<()> {
    job["state"] = json!(state);
    let clock = at.get(11..16).ok_or(INVALID)?;
    job["state_at"] = json!(clock);
    job["state_note"] = json!(note);
    if matches!(state, "done" | "sent" | "dropped") {
        job["closed_at"] = json!(at);
    } else {
        job.as_object_mut().ok_or(INVALID)?.remove("closed_at");
    }
    if state == "waiting" {
        if who.is_empty() || chase.is_empty() {
            return Err(INVALID);
        }
        if !job["waits_on"].is_object() {
            job["waits_on"] = json!({});
        }
        let waits = job["waits_on"].as_object_mut().ok_or(INVALID)?;
        waits.insert("who".into(), json!(who));
        waits.entry("since").or_insert(json!(clock));
        waits.insert("chase_on".into(), json!(chase));
        job["sent_by_you"] = json!(true);
    }
    let message = if note.is_empty() && !who.is_empty() {
        format!("with {who}")
    } else {
        note.to_owned()
    };
    log(job, at, &message);
    Ok(())
}

fn step(
    job: &mut Value,
    steps: &[Value],
    index: usize,
    undo: bool,
    at: &str,
    unsent: bool,
) -> Result<()> {
    let text = steps
        .get(index.checked_sub(1).ok_or(INVALID)?)
        .and_then(Value::as_str)
        .ok_or(Error::Invalid("That step is no longer available."))?;
    let mut done = job["steps_done"].as_object().cloned().unwrap_or_default();
    if done.contains_key(text) != undo {
        return Ok(());
    }
    let verb = if undo {
        done.remove(text);
        "back to do"
    } else {
        done.insert(text.into(), json!(at));
        "done"
    };
    let complete = steps.iter().all(|s| {
        s.as_str()
            .and_then(|v| done.get(v))
            .and_then(Value::as_str)
            .is_some_and(|v| !v.is_empty())
    });
    if done.is_empty() {
        job.as_object_mut().ok_or(INVALID)?.remove("steps_done");
    } else {
        job["steps_done"] = Value::Object(done);
    }
    let note = format!(
        "step {index} {verb}: {}",
        text.chars().take(80).collect::<String>()
    );
    match job["state"].as_str().unwrap_or("todo") {
        "todo" if !undo && complete && !unsent => move_to(job, "done", at, &note, "", ""),
        "done" if undo => move_to(job, "todo", at, &note, "", ""),
        _ => {
            log(job, at, &note);
            Ok(())
        }
    }
}

fn post(
    req: &Value,
    job: &mut Value,
    drafts: &mut [Value],
    steps: &[Value],
    at: &str,
) -> Result<()> {
    let index = req["draft"]
        .as_u64()
        .and_then(|i| i.checked_sub(1))
        .ok_or(INVALID)? as usize;
    let draft = drafts.get(index).ok_or(INVALID)?;
    if draft["open"] != true {
        return Err(Error::Conflict("That draft is already marked sent."));
    }
    let close = req["close"] == true;
    let who = req["who"].as_str().ok_or(INVALID)?;
    let note = req["note"].as_str().ok_or(INVALID)?;
    let chase = req["chase"].as_str().ok_or(INVALID)?;
    let reply = req["reply"].as_str().ok_or(INVALID)?;
    let sends = req["sends"].as_u64().unwrap_or(0);
    let others = drafts
        .iter()
        .enumerate()
        .filter(|(i, d)| *i != index && d["open"] == true);
    let more = others.clone().count() > 0;
    if sends > 0 && !others.clone().any(|(_, d)| d["step"] == sends) {
        step(job, steps, sends as usize, false, at, true)?;
    }
    if more {
        let pending = if who.is_empty() { reply } else { who };
        if !close && !pending.is_empty() {
            drafts[index]["pending_reply"] = json!(pending);
        }
        log(job, at, note);
        return Ok(());
    }
    let mut names = Vec::new();
    for (i, d) in drafts.iter().enumerate() {
        let name = if i == index {
            reply
        } else {
            d["pending_reply"].as_str().unwrap_or("")
        };
        if !name.is_empty() && !names.contains(&name) {
            names.push(name);
        }
    }
    let recipient = if close {
        String::new()
    } else if !who.is_empty() {
        who.to_owned()
    } else {
        names.join(" and ")
    };
    if !close && recipient.is_empty() && draft["expects_reply"] != false {
        return Err(Error::Invalid(
            "A reply is expected. Choose who will respond.",
        ));
    }
    for d in drafts {
        d.as_object_mut().ok_or(INVALID)?.remove("pending_reply");
    }
    job.as_object_mut().ok_or(INVALID)?.remove("hold");
    job["sent_by_you"] = json!(true);
    let state = if recipient.is_empty() {
        "sent"
    } else {
        "waiting"
    };
    move_to(job, state, at, note, &recipient, chase)
}

pub fn transition(req: &Value) -> Result<Value> {
    let mut job = req["job"].clone();
    if !job.is_object() {
        return Err(INVALID);
    }
    job["history"] = json!([]);
    let mut drafts = req["drafts"].as_array().cloned().ok_or(INVALID)?;
    let steps = req["steps"].as_array().ok_or(INVALID)?;
    let at = req["at"].as_str().ok_or(INVALID)?;
    let who = req["who"].as_str().ok_or(INVALID)?;
    let note = req["note"].as_str().ok_or(INVALID)?;
    let chase = req["chase"].as_str().ok_or(INVALID)?;
    match req["action"].as_str().ok_or(INVALID)? {
        "step" => step(
            &mut job,
            steps,
            req["index"].as_u64().ok_or(INVALID)? as usize,
            req["undo"] == true,
            at,
            drafts.iter().any(|d| d["open"] == true),
        )?,
        "posted" => post(req, &mut job, &mut drafts, steps, at)?,
        "mine" => {
            let fields = job.as_object_mut().ok_or(INVALID)?;
            fields.remove("hold");
            fields.remove("waits_on");
            for d in &mut drafts {
                d.as_object_mut().ok_or(INVALID)?.remove("pending_reply");
            }
            job["sent_by_you"] = json!(false);
            move_to(&mut job, "todo", at, note, "", "")?;
        }
        "chase" if !chase.is_empty() => {
            if !job["waits_on"].is_object() {
                job["waits_on"] = json!({});
            }
            job["waits_on"]["chase_on"] = json!(chase);
        }
        "waiting" => move_to(&mut job, "waiting", at, note, who, chase)?,
        state @ ("done" | "sent" | "dropped") => move_to(&mut job, state, at, note, "", "")?,
        _ => return Err(INVALID),
    }
    Ok(json!({"job":job,"pending":drafts.iter().map(|d|&d["pending_reply"]).collect::<Vec<_>>()}))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn base() -> Value {
        json!({"job":{"state":"todo"},"at":"2026-12-24T10:30:00+09:00","who":"","chase":"2026-12-28","steps":["Reply"],"drafts":[],"action":"step","index":1,"note":""})
    }
    #[test]
    fn last_step_cannot_close_an_unposted_reply() {
        let mut req = base();
        assert_eq!(transition(&req).unwrap()["job"]["state"], "done");
        req["drafts"] = json!([{"open":true}]);
        let state = transition(&req).unwrap();
        assert_eq!(state["job"]["state"], "todo");
        req["job"] = state["job"].clone();
        assert_eq!(transition(&req).unwrap()["job"]["history"], json!([]));
    }
    #[test]
    fn final_information_message_preserves_pending_replies() {
        let mut req = base();
        req["action"] = json!("posted");
        req["draft"] = json!(2);
        req["drafts"] =
            json!([{"open":false,"pending_reply":"Engineer"},{"open":true,"expects_reply":false}]);
        req["reply"] = json!("");
        let result = transition(&req).unwrap();
        assert_eq!(result["job"]["waits_on"]["who"], "Engineer");
        assert_eq!(result["pending"], json!([null, null]));
        req["close"] = json!(true);
        assert_eq!(transition(&req).unwrap()["job"]["state"], "sent");
    }
}
