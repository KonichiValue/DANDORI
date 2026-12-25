//! Select the evidence behind one reviewed Today handoff. The host retains
//! presentation and local app launch. No path, SQL or free-form selector is
//! accepted here. A missing focus must never expand the request to the board.
use crate::{
    projection::{self, drafts, truthy, unsent},
    Error, Result,
};
use rusqlite::Connection;
use serde_json::{json, Value};

const CARD: Error = Error::Invalid("This card is unavailable. Choose a current job or ticket.");
const DRAFT: Error = Error::Invalid("This draft is unavailable. Choose a current draft.");

fn fields(row: &Value, keys: &str) -> Value {
    Value::Object(
        keys.split_whitespace()
            .filter_map(|k| row.get(k).map(|v| (k.to_owned(), v.clone())))
            .collect(),
    )
}

fn rows(row: &Value) -> impl DoubleEndedIterator<Item = &Value> {
    row.as_array()
        .into_iter()
        .flatten()
        .filter(|v| v.is_object())
}

fn matches_id(value: &Value, id: &str) -> bool {
    value.as_str() == Some(id) || value.as_number().is_some_and(|n| n.to_string() == id)
}

fn open(job: &Value) -> bool {
    job.get("state")
        .is_none_or(|v| matches!(v.as_str(), Some("todo" | "waiting" | "hold")))
}

fn job_data(job: &Value, focus: usize, portable: bool) -> Value {
    let mut out = fields(job, "id title state urgency due_by waits_on hold held_until state_note blocked_by source_quote source_url link why where_it_stands progress_note done_when steps steps_done");
    let research = &job["prepared"];
    if truthy(research) {
        let mut prepared = fields(research, "built_at conclusion findings unanswered sources");
        if !portable && truthy(&research["files"]) {
            prepared["files"] = research["files"].clone();
        }
        // Even when all details are local-only, keep the undated research
        // indicator so the reviewer knows to check the original.
        if !truthy(&prepared) {
            prepared["built_at"] = Value::Null;
        }
        out["prepared"] = prepared;
    }
    // Retain original numbering even for a sent or otherwise minimal draft.
    // The renderer only needs the actual text of the reviewed messages.
    out["drafts"] = Value::Array(
        drafts(job)
            .enumerate()
            .map(|(i, d)| {
                if i + 1 == focus || (focus == 0 && unsent(d)) {
                    return d.clone();
                }
                let meta = fields(d, "target step sent posted sent_at link");
                if truthy(&meta) {
                    meta
                } else {
                    json!({"target":""})
                }
            })
            .collect(),
    );
    out
}

fn select(board: &Value, req: &Value) -> Result<Value> {
    let (kind, id) = req["focus"]
        .as_str()
        .and_then(|s| s.trim().split_once(':'))
        .ok_or(CARD)?;
    let portable = req["portable"].as_bool().ok_or(CARD)?;
    let mode = req["mode"].as_str().ok_or(CARD)?;
    if id.is_empty() || !matches!(mode, "script" | "default" | "work" | "catchup") {
        return Err(CARD);
    }
    let focus = req["draft"]
        .as_u64()
        .and_then(|n| usize::try_from(n).ok())
        .ok_or(DRAFT)?;
    let mut hits = rows(&board["tickets"]).filter_map(|t| match kind {
        "ticket" if matches_id(&t["ref"], id) || matches_id(&t["id"], id) => Some((t, None)),
        "item" if id.bytes().all(|b| b.is_ascii_digit()) => rows(&t["items"])
            .find(|j| matches_id(&j["id"], id))
            .map(|j| (t, Some(j))),
        _ => None,
    });
    let (ticket, item) = hits.next().ok_or(CARD)?;
    if hits.next().is_some() {
        return Err(CARD);
    }
    if focus > 0 && item.is_none_or(|job| drafts(job).count() < focus) {
        return Err(DRAFT);
    }
    let mut t = fields(
        ticket,
        "id ref title_en title_ja asana_url asana where_it_stands closes_when threads",
    );
    if !portable && truthy(&ticket["internal_ticket"]) {
        t["internal_ticket"] = ticket["internal_ticket"].clone();
    }
    // Research age depends on *all* event dates. Only the last ten bodies
    // appear in the brief. Avoid transferring older discussion text.
    let events = ticket["events"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default();
    t["events"] = Value::Array(
        events
            .iter()
            .enumerate()
            .map(|(i, e)| {
                if events.len() - i > 10 {
                    fields(e, "on")
                } else {
                    fields(e, "on at who where what source_url")
                }
            })
            .collect(),
    );
    if truthy(&ticket["prep"]) {
        t["prep"] = if item.is_none() && matches!(mode, "default" | "script") {
            ticket["prep"].clone()
        } else {
            fields(&ticket["prep"], "issue")
        };
    }
    t["items"] = if let Some(job) = item {
        json!([job_data(job, focus, portable)])
    } else {
        let jobs = &ticket["items"];
        let mut omit = rows(jobs).filter(|j| !open(j)).count().saturating_sub(6);
        Value::Array(
            rows(jobs)
                .filter_map(|j| {
                    if open(j) {
                        return Some(job_data(j, 0, portable));
                    }
                    if portable {
                        return None;
                    }
                    // Retain the true closed count used by the shared formatter.
                    if omit > 0 {
                        omit -= 1;
                        return Some(fields(j, "state"));
                    }
                    Some(fields(j, "id state title state_note"))
                })
                .collect(),
        )
    };
    let mut out = fields(board, "checked_at");
    out["tickets"] = Value::Array(vec![t]);
    if mode == "script" {
        let script = &board["script"];
        out["script"] = fields(script, "for_date at");
        let day = script["for_date"].as_str().filter(|v| !v.is_empty());
        let at = script["at"].as_str().filter(|v| !v.is_empty());
        // Retain ambiguous matches so the host can flag them. Do not forward
        // other sessions or private notes to a ticket-scoped handoff.
        out["sessions"] = Value::Array(
            rows(&board["sessions"])
                .filter(|s| {
                    day.is_some()
                        && s["date"].as_str() == day
                        && (at.is_none() || at == s["at"].as_str())
                })
                .map(|s| fields(s, "date at title label skipped"))
                .collect(),
        );
    }
    Ok(out)
}

pub fn read(db: &Connection, req: &Value, cache: &mut projection::BoardCache) -> Result<Value> {
    let signature = req["expected_board"].as_str().ok_or(CARD)?;
    let board = cache.read(db, signature)?;
    select(&board, req)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn script_uses_the_matching_slot() -> Result<()> {
        let board = json!({"tickets":[{"ref":"T"}],"script":{"for_date":"2026-10-05","at":"10:30"},
            "sessions":[{"date":"2026-10-05","at":"08:00","title":"unrelated"},
            {"date":"2026-10-05","at":"10:30","title":"Review","notes":["private"]}]});
        let req = json!({"focus":"ticket:T","draft":0,"mode":"script","portable":true});
        let out = select(&board, &req)?;
        assert_eq!(out["sessions"].as_array().unwrap().len(), 1);
        assert_eq!(out["sessions"][0]["title"], "Review");
        assert!(!out.to_string().contains("private"));
        Ok(())
    }

    #[test]
    fn only_selected_evidence_leaves_the_worker() -> Result<()> {
        let board = json!({"tickets":[{"ref":"A","internal_ticket":"secret","prep":{"issue":["課題"],"script":["secret"]},
         "items":[{"id":1,"title":"secret"},{"id":2,"draft":{"sent":true,"body_en":"secret"},
         "drafts":[{"body_ruby":"{確認|かくにん}"},{"body_en":"secret"}],
         "prepared":{"conclusion":"verified","files":["secret"],"earlier":"secret"}}]},
         {"ref":"B","title_ja":"secret"}]});
        let mut req = json!({"focus":"item:2","draft":2,"mode":"work","portable":true});
        let result = select(&board, &req)?;
        assert!(!result.to_string().contains("secret"));
        let d = &result["tickets"][0]["items"][0]["drafts"];
        assert_eq!(d[1]["body_ruby"], "{確認|かくにん}");
        assert_eq!(d.as_array().unwrap().len(), 3);
        for bad in ["board", "item:3", "ticket:B", "item:", "item:2x"] {
            req["focus"] = json!(bad);
            assert!(select(&board, &req).is_err());
        }
        Ok(())
    }
}
