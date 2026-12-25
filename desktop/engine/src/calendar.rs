//! One schedule for the calendar loop, sweep preflight and visible receipt.
//! Local microseconds are civil time, not UTC. The host resolves the winning
//! date with its timezone database, including any intervening DST change.
//! The worker sees no meeting identities, notes, links or provider secrets.
use crate::{Error, Result};
use serde_json::{json, Value};
use time::{Duration, OffsetDateTime, Time, Weekday};

const BAD_TIME: Error = Error::Invalid("Invalid calendar time.");

fn local(value: &Value) -> Result<OffsetDateTime> {
    let us = value.as_i64().ok_or(BAD_TIME)?;
    let clock =
        OffsetDateTime::from_unix_timestamp_nanos(i128::from(us) * 1000).map_err(|_| BAD_TIME)?;
    if clock.year() < 1 {
        return Err(BAD_TIME);
    }
    Ok(clock)
}

fn work_time(target: OffsetDateTime) -> Result<OffsetDateTime> {
    let mut day = target.date();
    if target.hour() >= 20 {
        day = day.next_day().ok_or(BAD_TIME)?;
    }
    while matches!(day.weekday(), Weekday::Saturday | Weekday::Sunday) {
        day = day.next_day().ok_or(BAD_TIME)?;
    }
    if day != target.date() || target.hour() < 7 {
        return Ok(day
            .with_time(Time::from_hms(7, 0, 0).map_err(|_| BAD_TIME)?)
            .assume_utc());
    }
    Ok(target)
}

pub(crate) fn plan(req: &Value) -> Result<Value> {
    let now = local(&req["now"])?;
    let checked = match req.get("checked") {
        Some(Value::Null) => None,
        Some(value) => Some(local(value)?),
        None => return Err(Error::Missing),
    };
    let ends = req["ends"].as_array().ok_or(Error::Missing)?;
    let mut target = match checked {
        Some(last) => last.checked_add(Duration::hours(1)).ok_or(BAD_TIME)?,
        None => now,
    };
    let mut stale = checked.is_none();
    let mut waiting = 0;
    for value in ends {
        let end = local(value)?;
        let age = now - end;
        if age.is_negative() {
            continue;
        }
        // A sweep must still look for missing notes after fast polling stops.
        stale |= checked.is_some_and(|last| last < end);
        if age > Duration::hours(2) {
            continue;
        }
        waiting += 1;
        let first = end.checked_add(Duration::minutes(2)).ok_or(BAD_TIME)?;
        let deadline = match checked {
            Some(last) if last >= first => {
                let minutes = if age < Duration::minutes(30) { 5 } else { 15 };
                last.checked_add(Duration::minutes(minutes))
                    .ok_or(BAD_TIME)?
            }
            _ => first,
        };
        target = target.min(deadline);
    }
    let delayed = checked.is_none() || now - target > Duration::seconds(65);
    let next = work_time(target.max(now))?;
    let due = next <= now;
    let late = delayed && due;
    let mut out = json!({
        "next_local": i64::try_from(next.unix_timestamp_nanos() / 1000).map_err(|_| BAD_TIME)?,
        "waiting": waiting, "due": due, "late": late, "stale": stale
    });
    if let Some(status) = req.get("status") {
        let state = status["state"].as_str().ok_or(Error::Missing)?;
        let automatic = status["automatic"].as_bool().ok_or(Error::Missing)?;
        let retry = status["retry_after"].as_i64().ok_or(BAD_TIME)?;
        let limit = status["limited_until"].as_i64().ok_or(BAD_TIME)?;
        let failed = state == "failed";
        out["failed"] = json!(failed);
        out["behind"] = json!(failed || (automatic && late && state != "running"));
        // Provider delays are absolute UTC timestamps. Enforce the floor only
        // after the host resolves local wall time to an instant.
        out["not_before"] = json!(automatic.then_some(retry.max(limit)));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    // Thursday 1970-01-01 at 11:00 local.
    const END: i64 = 11 * 3_600_000_000;
    const MIN: i64 = 60_000_000;

    fn schedule(age: i64, checked: i64) -> Result<Value> {
        plan(&json!({"now": END+age, "checked": END+checked, "ends":[END]}))
    }

    #[test]
    fn cadence_and_preflight_have_different_horizons() -> Result<()> {
        assert_eq!(schedule(-1, -MIN)?["waiting"], 0);
        assert_eq!(schedule(2 * MIN - 1, -MIN)?["due"], false);
        assert_eq!(schedule(2 * MIN, -MIN)?["due"], true);
        assert_eq!(
            schedule(30 * MIN - 1, 29 * MIN)?["next_local"],
            END + 34 * MIN
        );
        assert_eq!(schedule(30 * MIN, 29 * MIN)?["next_local"], END + 44 * MIN);
        assert_eq!(schedule(120 * MIN, MIN)?["waiting"], 1);
        let expired = schedule(120 * MIN + 1, -MIN)?;
        assert_eq!(expired["waiting"], 0);
        assert_eq!(expired["stale"], true);
        Ok(())
    }

    #[test]
    fn delay_grace_and_backoff_do_not_hide_failure() -> Result<()> {
        let mut req = json!({"now":END+185_000_000,"checked":END-MIN,"ends":[END],
            "status":{"automatic":true,"state":"idle","retry_after":60,"limited_until":90}});
        assert_eq!(plan(&req)?["late"], false);
        req["now"] = json!(END + 185_000_001);
        assert_eq!(plan(&req)?["behind"], true);
        req["status"]["state"] = json!("running");
        assert_eq!(plan(&req)?["behind"], false);
        assert_eq!(plan(&req)?["not_before"], 90);
        req["status"]["automatic"] = json!(false);
        req["status"]["state"] = json!("failed");
        assert!(plan(&req)?["not_before"].is_null());
        assert_eq!(plan(&req)?["behind"], true);
        Ok(())
    }

    #[test]
    fn invalid_or_overflowing_clocks_are_rejected() {
        for bad in [
            json!(i64::MAX),
            json!(i64::MIN),
            json!(true),
            json!(253402300799999999i64),
        ] {
            assert!(plan(&json!({"now":bad, "checked":null, "ends":[]})).is_err());
        }
    }
}
