//! Persistent scheduling for source reads. The caller holds one write transaction
//! for each command. Provider I/O happens between claim and finish.
use crate::{apply, change, prefs, purge, token, Error, Result};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use time::{
    format_description::well_known::{Iso8601, Rfc3339},
    Duration, OffsetDateTime,
};

fn field<'a>(obj: &'a Value, key: &str) -> Result<&'a str> {
    obj[key]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or(Error::Invalid("Missing connection field."))
}

fn optional_string<'a>(obj: &'a Value, key: &str) -> Result<Option<&'a str>> {
    if obj[key].is_null() {
        Ok(None)
    } else {
        field(obj, key).map(Some)
    }
}

fn records(page: &Value) -> Result<&[Value]> {
    if page["complete"] != true {
        return Err(Error::Invalid("The source returned an incomplete result."));
    }
    page["items"]
        .as_array()
        .map(Vec::as_slice)
        .ok_or(Error::Invalid("Missing source records."))
}

fn interval(db: &Connection) -> Result<i64> {
    prefs(db)?.1["interval"]
        .as_i64()
        .filter(|n| (0..=30).contains(n))
        .ok_or(Error::Storage)
}

// Match the calendar cadence independently of machine time zone. Only a
// timestamp with an explicit UTC offset can reschedule another provider.
fn meeting_delay(db: &Connection, now: i64, mut seconds: i64) -> Result<i64> {
    let checked = OffsetDateTime::from_unix_timestamp(now)
        .map_err(|_| Error::Invalid("Invalid meeting check timestamp."))?;
    // Import order is unrelated to meeting time. Use the (src,remote) index
    // and project just the end time, including events in large calendar pages.
    let mut stmt = db.prepare_cached(
        "SELECT json_extract(data,'$.ends_at') FROM records
         WHERE src IN (SELECT id FROM sources WHERE feature='calendar')
         AND lower(coalesce(json_extract(data,'$.status'),'')) NOT IN ('cancelled','canceled')",
    )?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let Ok(ts) = row.get_ref(0)?.as_str() else {
            continue;
        };
        let Ok(end) = OffsetDateTime::parse(ts, &Rfc3339)
            .or_else(|_| OffsetDateTime::parse(ts, &Iso8601::PARSING))
        else {
            continue;
        };
        let age = checked - end;
        let delay = if age < -Duration::seconds(seconds) {
            continue;
        } else if age < Duration::minutes(2) {
            // First whole second at or after two minutes from completion.
            end.unix_timestamp() + i64::from(end.nanosecond() != 0) + 120 - now
        } else if age <= Duration::minutes(30) {
            300
        } else if age <= Duration::hours(4) {
            900
        } else {
            continue;
        };
        seconds = seconds.min(delay);
        if seconds == 1 {
            break;
        }
    }
    Ok(seconds)
}

fn next_due(db: &Connection, now: i64, feature: &str, initial: bool) -> Result<i64> {
    let normal = 60 * interval(db)?;
    if normal == 0 {
        return Ok(if initial { now } else { now + 1800 });
    }
    if !matches!(feature, "calendar" | "meetings") {
        return Ok(now + normal);
    }
    let delay = meeting_delay(db, now, normal)?;
    if feature == "calendar" && delay < normal {
        // A calendar nudge never shortens failure backoff or Retry-After.
        db.execute(
            "UPDATE sources SET due=min(due,?1)
             WHERE feature='meetings' AND blocked=0 AND error=''",
            [now + delay],
        )?;
    }
    // Initial calendar setup wakes the note reader but keeps the configured
    // calendar cadence. Subsequent calendar checks also look for attachments.
    Ok(now
        + if initial && feature == "calendar" {
            normal
        } else {
            delay
        })
}

fn connect(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let cfg = &req["cfg"];
    let account = field(cfg, "id")?;
    let feature = field(req, "feature")?;
    let src = format!("{account}.{feature}");
    let page = &req["result"];
    let rows = records(page)?;
    let current: Option<String> = db
        .query_row("SELECT generation FROM sources WHERE id=?1", [&src], |r| {
            r.get(0)
        })
        .optional()?;
    if current.as_deref() != optional_string(req, "expected")? {
        return Err(Error::Conflict(
            "Connection changed. Review the source again.",
        ));
    }
    if current.is_some() {
        purge(db, &src, now, None)?;
    }
    db.execute(
        "INSERT OR REPLACE INTO sources(id,account,feature,label,config,generation,
                cursor,checked,due) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?8)",
        params![
            src,
            account,
            feature,
            field(req, "label")?,
            serde_json::to_string(cfg)?,
            token()?,
            optional_string(page, "cursor")?,
            now
        ],
    )?;
    apply(db, &src, rows, now, true)?;
    db.execute(
        "UPDATE sources SET due=?1 WHERE id=?2",
        params![next_due(db, now, feature, true)?, src],
    )?;
    change(db, 0, "connected", now)?;
    Ok(Value::Null)
}

fn remove(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let src = field(req, "src")?;
    let (account, config): (String, String) = db
        .query_row(
            "SELECT account,config FROM sources WHERE id=?1 AND generation=?2",
            [src, field(req, "generation")?],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?
        .ok_or(Error::Conflict("Connection changed. Check Settings."))?;
    purge(db, src, now, None)?;
    db.execute("DELETE FROM sources WHERE id=?1", [src])?;
    change(db, 0, "disconnected", now)?;
    let shared: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sources WHERE account=?1)",
        [account],
        |r| r.get(0),
    )?;
    if shared {
        Ok(Value::Null)
    } else {
        Ok(serde_json::from_str(&config)?)
    }
}

fn pause_account(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let ids = db
        .prepare_cached("SELECT id FROM sources WHERE account=?1")?
        .query_map([field(req, "account")?], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for src in ids {
        purge(db, &src, now, None)?;
        db.execute(
            "UPDATE sources SET generation=?1,blocked=1,error='auth',lease=NULL,
                    expires=0,cursor=NULL,checked=NULL WHERE id=?2",
            params![token()?, src],
        )?;
        change(db, 0, "paused", now)?;
    }
    Ok(Value::Null)
}

pub fn due(db: &Connection) -> Result<Option<i64>> {
    if interval(db)? == 0 {
        return Ok(None);
    }
    Ok(db.query_row(
        "SELECT min(max(CASE WHEN lease IS NULL THEN due ELSE expires END,retry))
         FROM sources WHERE blocked=0",
        [],
        |r| r.get(0),
    )?)
}

// Reserve at most one executor pool's worth of reads in one transaction.
// Manual checks and other instances see the same leases. No provider I/O
// is performed here, and an idle poll creates no journal entry.
fn schedule(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let capacity = req["capacity"]
        .as_u64()
        .filter(|n| (1..=3).contains(n))
        .ok_or(Error::Invalid("Invalid number of available readers."))?;
    let mut jobs = Vec::new();
    let mut next = due(db)?;
    while next.is_some_and(|when| when <= now) && jobs.len() < capacity as usize {
        // No caller-supplied source can turn an automatic check into a manual one.
        let task = claim(db, &Value::Null, now)?;
        if task.is_null() {
            break;
        }
        jobs.push(task);
        next = due(db)?;
    }
    Ok(json!({"jobs":jobs,"next":next}))
}

fn claim(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let source = optional_string(req, "src")?;
    if source.is_none() && interval(db)? == 0 {
        return Ok(Value::Null);
    }
    // A manual check can skip the normal cadence but never the provider's
    // retry deadline, an active lease or an account paused for sign-in.
    let mut stmt = db.prepare_cached(
        "SELECT id,account,feature,label,config,generation,cursor,checked,due,
                failures,error,expires,retry,blocked
         FROM sources WHERE expires<=?1 AND retry<=?1
         AND ((?2 IS NULL AND (due<=?1 OR lease IS NOT NULL) AND blocked=0)
              OR (id=?2 AND NOT (blocked=1 AND checked IS NULL)))
         ORDER BY due,id LIMIT 1",
    )?;
    let selected = stmt
        .query_row(params![now, source], |r| {
            Ok(json!({
                "id":r.get::<_,String>(0)?, "account":r.get::<_,String>(1)?,
                "feature":r.get::<_,String>(2)?, "label":r.get::<_,String>(3)?,
                "config":r.get::<_,String>(4)?, "generation":r.get::<_,String>(5)?,
                "cursor":r.get::<_,Option<String>>(6)?, "checked":r.get::<_,Option<i64>>(7)?,
                "due":r.get::<_,i64>(8)?, "failures":r.get::<_,i64>(9)?,
                "error":r.get::<_,String>(10)?, "expires":r.get::<_,i64>(11)?,
                "retry":r.get::<_,i64>(12)?, "blocked":r.get::<_,i64>(13)?
            }))
        })
        .optional()?;
    let Some(mut job) = selected else {
        return Ok(Value::Null);
    };
    let lease = token()?;
    db.execute(
        "UPDATE sources SET expires=?1,lease=?2 WHERE id=?3",
        params![now + 180, lease, field(&job, "id")?],
    )?;
    change(db, 0, "running", now)?;
    job["lease"] = Value::String(lease);
    Ok(job)
}

fn fail(
    db: &Connection,
    src: &str,
    now: i64,
    failures: i64,
    had_cursor: bool,
    error: &Value,
) -> Result<Value> {
    let code = error["code"].as_str().unwrap_or("incomplete");
    let retry = error["retry_after"].as_i64().unwrap_or(0).max(0);
    let delay = retry.max((30i64 << failures.clamp(0, 7)).min(3600));
    let jitter = i64::from(getrandom::u32().map_err(|_| Error::Storage)? % 11);
    // One immediate snapshot can repair a rejected change token. A rejected
    // snapshot has no token, so it follows ordinary bounded retry backoff.
    let due = if code == "cursor" && had_cursor {
        now.saturating_add(retry)
    } else {
        now.saturating_add(delay).saturating_add(jitter)
    };
    let blocked = matches!(code, "auth" | "schema" | "config" | "permission");
    let revoked = matches!(code, "auth" | "permission");
    if revoked {
        purge(db, src, now, None)?;
    }
    db.execute(
        "UPDATE sources SET failures=failures+1,error=?1,blocked=?2,due=?3,
                retry=?4,expires=0,lease=NULL,cursor=CASE WHEN ?5 THEN NULL ELSE cursor END
                WHERE id=?6",
        params![
            code,
            blocked,
            due,
            now.saturating_add(retry),
            revoked || code == "cursor",
            src
        ],
    )?;
    change(db, 0, "failed", now)?;
    Ok(json!(0))
}

fn finish(db: &Connection, req: &Value, now: i64) -> Result<Value> {
    let job = &req["job"];
    let src = field(job, "id")?;
    // A response from a superseded lease or a previous identity cannot
    // advance the current source, even when that response is an error.
    let owned = db
        .query_row(
            "SELECT feature,failures,checked IS NULL,cursor IS NOT NULL FROM sources
         WHERE id=?1 AND lease=?2 AND generation=?3 AND expires>?4",
            params![src, field(job, "lease")?, field(job, "generation")?, now],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, bool>(2)?,
                    r.get::<_, bool>(3)?,
                ))
            },
        )
        .optional()?;
    let Some((feature, failures, initial, had_cursor)) = owned else {
        return Ok(json!(0));
    };
    let page = &req["result"];
    if !req["error"].is_null() || page["complete"] != true {
        return fail(db, src, now, failures, had_cursor, &req["error"]);
    }
    let count = apply(db, src, records(page)?, now, initial)?;
    db.execute(
        "UPDATE sources SET checked=?1,due=?2,cursor=?3,failures=0,error='',blocked=0,
                expires=0,retry=0,lease=NULL WHERE id=?4",
        params![
            now,
            next_due(db, now, &feature, false)?,
            optional_string(page, "cursor")?,
            src
        ],
    )?;
    change(db, 0, "checked", now)?;
    Ok(json!(count))
}

pub fn run(db: &Connection, op: &str, req: &Value) -> Result<Value> {
    let now = req["now"]
        .as_i64()
        .filter(|v| *v <= i64::MAX - 1800)
        .ok_or(Error::Invalid("Invalid connection timestamp."))?;
    match op {
        "connect" => connect(db, req, now),
        "remove" => remove(db, req, now),
        "pause_account" => pause_account(db, req, now),
        "claim" => claim(db, req, now),
        "schedule" => schedule(db, req, now),
        "finish" => finish(db, req, now),
        _ => Err(Error::Invalid("Unknown connection action.")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn database() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        crate::init(&db).unwrap();
        db
    }

    fn source(db: &Connection, feature: &str, items: Value) {
        run(
            db,
            "connect",
            &json!({"now":0,"cfg":{"id":"demo"},
             "feature":feature,"label":"Test","expected":null,
             "result":{"complete":true,"cursor":"checkpoint","items":items}}),
        )
        .unwrap();
    }

    #[test]
    fn scheduler_respects_lease_retry_capacity_and_pause() -> Result<()> {
        let db = database();
        for kind in ["work", "chat", "calendar", "reviews", "meetings"] {
            source(&db, kind, json!([]));
        }
        db.execute("UPDATE sources SET blocked=1 WHERE feature='chat'", [])?;
        db.execute("UPDATE sources SET retry=402 WHERE feature='calendar'", [])?;
        assert!(schedule(&db, &json!({"capacity":4}), 0).is_err());
        let changes = db.total_changes();
        let quiet = schedule(&db, &json!({"capacity":3}), 299)?;
        assert_eq!(quiet, json!({"next":300,"jobs":[]}));
        assert_eq!(db.total_changes(), changes);
        let batch = schedule(&db, &json!({"capacity":2,"src":"demo.chat"}), 300)?;
        assert_eq!(batch["jobs"].as_array().unwrap().len(), 2);
        assert_eq!(batch["next"], 300);
        let second = schedule(&db, &json!({"capacity":3}), 300)?;
        assert_eq!(second["jobs"].as_array().unwrap().len(), 1);
        assert_eq!(second["next"], 402);
        assert_eq!(
            schedule(&db, &json!({"capacity":3}), 401)?["jobs"],
            json!([])
        );
        let next = schedule(&db, &json!({"capacity":3}), 402)?;
        assert_eq!(next["jobs"][0]["feature"], "calendar");
        assert_eq!(next["next"], 480);
        assert_eq!(
            schedule(&db, &json!({"capacity":3}), 480)?["jobs"]
                .as_array()
                .unwrap()
                .len(),
            3
        );
        Ok(())
    }

    fn job(db: &Connection, now: i64, src: Option<&str>) -> Value {
        run(db, "claim", &json!({"now":now,"src":src})).unwrap()
    }

    #[test]
    fn malformed_batch_rolls_back_evidence_and_cursor_together() {
        let mut db = database();
        source(&db, "work", json!([]));
        let read = job(&db, 300, None);
        let mut finish = json!({"op":"finish","now":305,"job":read,
                               "result":{"complete":true,"cursor":"next",
                                 "items":[{"id":"1","title":"First","revision":"v1"},
                                          {"id":"2","title":"Missing revision"}]}});
        assert!(crate::dispatch(&mut db, &finish).is_err());
        let evidence: i64 = db
            .query_row("SELECT count(*) FROM records", [], |r| r.get(0))
            .unwrap();
        assert_eq!(evidence, 0);
        let cursor: String = db
            .query_row("SELECT cursor FROM sources", [], |r| r.get(0))
            .unwrap();
        assert_eq!(cursor, "checkpoint");
        finish["result"]["items"][1]["revision"] = json!("v2");
        assert_eq!(crate::dispatch(&mut db, &finish).unwrap(), 2);
        // Replaying that completed lease cannot generate a duplicate notification.
        assert_eq!(crate::dispatch(&mut db, &finish).unwrap(), 0);
        assert_eq!(job(&db, 605, None)["cursor"], "next");
    }

    #[test]
    fn expired_lease_and_partial_page_cannot_advance_cursor() {
        let db = database();
        source(&db, "work", json!([]));
        assert!(job(&db, 299, None).is_null());
        let first = job(&db, 300, None);
        assert!(job(&db, 479, Some("demo.work")).is_null());
        let replacement = job(&db, 480, None);
        assert_ne!(first["lease"], replacement["lease"]);
        let stale =
            json!({"job":first,"now":481,"result":{"complete":true,"cursor":"lost","items":[]}});
        assert_eq!(run(&db, "finish", &stale).unwrap(), 0);
        let partial = json!({"job":replacement,"now":482,"result":{"complete":false,"cursor":"lost","items":[]}});
        assert_eq!(run(&db, "finish", &partial).unwrap(), 0);
        assert!(job(&db, 511, None).is_null());
        let retry = job(&db, 522, None);
        assert_eq!(retry["cursor"], "checkpoint");
        assert_eq!(retry["checked"], 0);
        assert_eq!(retry["failures"], 1);
        let finished =
            json!({"job":retry,"now":523,"result":{"complete":true,"cursor":"new","items":[]}});
        run(&db, "finish", &finished).unwrap();
        let done = job(&db, 823, None);
        assert_eq!(done["cursor"], "new");
        assert_eq!(done["failures"], 0);
        assert_eq!(done["checked"], 523);
    }

    #[test]
    fn retry_after_and_cursor_loss_are_independent() {
        let db = database();
        source(&db, "work", json!([]));
        let read = job(&db, 300, None);
        run(
            &db,
            "finish",
            &json!({"job":read,"now":305,"error":{"code":"rate_limit","retry_after":80}}),
        )
        .unwrap();
        assert!(job(&db, 384, Some("demo.work")).is_null());
        let retry = job(&db, 385, Some("demo.work"));
        assert_eq!(retry["cursor"], "checkpoint");
        run(
            &db,
            "finish",
            &json!({"job":retry,"now":400,"error":{"code":"cursor"}}),
        )
        .unwrap();
        let full = job(&db, 470, None);
        assert_eq!(full["id"], "demo.work");
        assert!(full["cursor"].is_null());
        assert_eq!(full["checked"], 0);
    }

    #[test]
    fn paused_account_invalidates_jobs_and_separates_features() {
        let db = database();
        source(
            &db,
            "chat",
            json!([{"id":"17","revision":"abc","title":"Remote task"}]),
        );
        source(&db, "work", json!([]));
        let read = job(&db, 300, Some("demo.chat"));
        run(&db, "pause_account", &json!({"account":"demo","now":301})).unwrap();
        assert!(job(&db, 500, Some("demo.chat")).is_null());
        assert!(job(&db, 500, None).is_null());
        run(
            &db,
            "finish",
            &json!({"job":read,"now":501,"result":{"complete":true,"items":[]}}),
        )
        .unwrap();
        let n: i64 = db.query_row("SELECT COUNT(*) FROM sources WHERE checked IS NULL AND cursor IS NULL AND blocked=1",[],|r|r.get(0)).unwrap();
        assert_eq!(n, 2);
        let records: i64 = db
            .query_row("SELECT COUNT(*) FROM records", [], |r| r.get(0))
            .unwrap();
        assert_eq!(records, 0);
        assert!(matches!(
            run(
                &db,
                "remove",
                &json!({"src":"demo.chat","generation":read["generation"],"now":510})
            ),
            Err(Error::Conflict(_))
        ));
        for (src, last) in [("demo.chat", false), ("demo.work", true)] {
            let generation: String = db
                .query_row("SELECT generation FROM sources WHERE id=?1", [src], |r| {
                    r.get(0)
                })
                .unwrap();
            let removed = run(
                &db,
                "remove",
                &json!({"src":src,"generation":generation,"now":600}),
            )
            .unwrap();
            assert_eq!(removed.is_object(), last);
        }
    }

    #[test]
    fn notes_expedited_in_either_connection_order() {
        for calendar_first in [true, false] {
            let db = database();
            let events = json!([{"id":"t","title":"Team sync","revision":"a","ends_at":"1970-01-01T09:00:00+09:00"},
                {"id":"c","title":"Cancelled","revision":"b","ends_at":"1969-12-31T23:59:00Z","status":"cancelled"},
                {"id":"d","title":"Local time","revision":"c","ends_at":"1969-12-31T23:59:00"}]);
            if calendar_first {
                source(&db, "calendar", events);
                source(&db, "meetings", json!([]));
            } else {
                source(&db, "meetings", json!([]));
                source(&db, "calendar", events);
            }
            assert!(job(&db, 119, None).is_null());
            assert_eq!(job(&db, 120, None)["id"], "demo.meetings");
            for (at, minutes) in [
                (0, 2),
                (60, 1),
                (120, 5),
                (1800, 5),
                (1801, 15),
                (14400, 15),
                (14401, 30),
            ] {
                assert_eq!(meeting_delay(&db, at, 1800).unwrap(), 60 * minutes);
            }
        }
    }
}
