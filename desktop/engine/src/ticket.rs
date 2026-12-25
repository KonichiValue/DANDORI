//! Local-only, on-demand reads from the same verified shadow as Today.
//! Explicit fields keep drafts, account metadata and unrelated evidence out of
//! list responses and prevent arbitrary nested objects crossing the API.
use crate::{hex, projection, Error, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};

type States = HashMap<String, String>;

fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}

fn rows(v: &Value) -> impl Iterator<Item = &Value> {
    v.as_array().into_iter().flatten().filter(|v| v.is_object())
}

fn pick(row: &Value, names: &str) -> Value {
    Value::Object(
        names
            .split_whitespace()
            .filter_map(|name| {
                let v = &row[name];
                (v.is_string() || v.is_number() || v.is_boolean()).then(|| (name.into(), v.clone()))
            })
            .collect(),
    )
}

fn list(v: &Value, names: &str) -> Value {
    Value::Array(rows(v).map(|r| pick(r, names)).collect())
}

fn key(v: &Value) -> Option<String> {
    match v {
        Value::String(s) => Some(s.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.to_string()),
        _ => None,
    }
}

fn ids(v: &Value) -> Vec<String> {
    let mut known = HashSet::new();
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(key)
        .filter(|id| known.insert(id.clone()))
        .collect()
}

fn open(s: &str) -> bool {
    matches!(s, "todo" | "waiting" | "hold")
}

// Resolve timing once, using the workspace day rather than the device clock.
// An open prerequisite prevents the dependent task from crowding out its owner.
fn scheduled_day(value: &Value) -> Option<&str> {
    let date = text(value);
    let raw = date.get(..10)?;
    let bytes = raw.as_bytes();
    if bytes[4] != b'-' || bytes[7] != b'-' || !raw.is_ascii() {
        return None;
    }
    let year: i32 = raw[..4].parse().ok()?;
    let month: u8 = raw[5..7].parse().ok()?;
    let day = raw[8..].parse().ok()?;
    if year < 1
        || !bytes
            .iter()
            .enumerate()
            .all(|(i, b)| i == 4 || i == 7 || b.is_ascii_digit())
    {
        return None;
    }
    time::Date::from_calendar_date(year, month.try_into().ok()?, day).ok()?;
    Some(raw)
}

fn timing(source: &Value, row: &mut Value, today: &str) {
    let status = text(&row["state"]);
    let date = match status {
        "waiting" => scheduled_day(&source["waits_on"]["chase_on"]),
        "hold" => scheduled_day(&source["hold"]["revisit"]),
        "todo" => scheduled_day(&source["due_by"]),
        _ => None,
    };
    let ready = if status == "todo" && !text(&row["after"]).is_empty() {
        false
    } else if let Some(day) = date {
        day <= today
    } else {
        status == "todo"
            && matches!(
                text(&source["urgency"])
                    .trim()
                    .to_ascii_lowercase()
                    .as_str(),
                "today" | "now" | "urgent"
            )
    };
    row["action_today"] = json!(ready);
    row["action_date"] = json!(date.unwrap_or_default());
}

fn job(source: &Value, states: &States, full: bool, today: &str) -> Result<Value> {
    let id = projection::job_id(source)?;
    let state = &states[&id];
    let mut row = pick(
        source,
        if full {
            "title urgency due_by why done_when progress_note where_it_stands link where state_note opened closed_at"
        } else {
            "title urgency due_by"
        },
    );
    let steps: Vec<_> = source["steps"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    let done = |s: &str| projection::truthy(&source["steps_done"][s]);
    row["id"] = json!(id);
    row["state"] = json!(state);
    row["total"] = json!(steps.len());
    row["done"] = json!(steps.iter().filter(|s| done(s)).count());
    row["draft_count"] = json!(if matches!(state.as_str(), "todo" | "hold") {
        projection::drafts(source)
            .filter(|d| projection::unsent(d))
            .count()
    } else {
        0
    });
    row["after"] = json!(key(&source["after"])
        .filter(|k| states.get(k).is_some_and(|s| open(s)))
        .unwrap_or_default());
    timing(source, &mut row, today);
    if state == "hold" {
        row["hold"] = pick(&source["hold"], "until revisit why");
    }
    if full || state == "waiting" {
        row["waits_on"] = pick(&source["waits_on"], "who since chase_on");
    }
    if full {
        row["history"] = list(&source["history"], "at state note");
        row["steps"] = Value::Array(
            steps
                .iter()
                .enumerate()
                .map(|(i, s)| {
                    let revision = hex(&Sha256::digest(s.as_bytes()));
                    json!({"index":i+1,"text":s,"done":done(s),"revision":&revision[..24]})
                })
                .collect(),
        );
    }
    Ok(row)
}

fn prep(p: &Value) -> Value {
    let mut out = pick(
        p,
        "built_at gist estimate why_it_matters board_position order",
    );
    for name in ["issue", "unknowns"] {
        out[name] = Value::Array(
            p[name]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|x| !text(x).is_empty())
                .cloned()
                .collect(),
        );
    }
    for (name, keys) in [
        ("open_questions", "en ja_ruby who"),
        ("decisions", "need why fallback"),
        ("pushback", "they_say say_ja say_en"),
    ] {
        out[name] = list(&p[name], keys);
    }
    out["script"] = Value::Array(
        rows(&p["script"])
            .map(|b| {
                let mut block = pick(b, "heading heading_en");
                block["lines"] = list(&b["lines"], "ja_ruby en");
                block
            })
            .collect(),
    );
    let ex = &p["explainer"];
    let mut explanation = pick(ex, "summary why_say");
    explanation["if_asked"] = list(&ex["if_asked"], "q a say_ja");
    explanation["facts"] = list(&ex["facts"], "label value");
    explanation["journey"] = list(&ex["journey"], "state label detail");
    out["explainer"] = explanation;
    out
}

fn builds(t: &Value, board: &Value) -> Result<Value> {
    const KEYS: &str =
        "kt name url status wave engineer squad due_on wave_end stage waiting_on safe_to_say";
    let mut builds = Vec::<Value>::new();
    let internal = &t["internal_ticket"];
    if projection::truthy(internal) {
        let b = &internal["build"];
        let mut row = pick(internal, "name url");
        row.as_object_mut()
            .ok_or(Error::Storage)?
            .extend(pick(b, KEYS).as_object().ok_or(Error::Storage)?.clone());
        if !projection::truthy(&row["status"]) && !text(&b["asana_status"]).is_empty() {
            row["status"] = b["asana_status"].clone();
        }
        if projection::truthy(&row) {
            builds.push(row);
        }
    }
    for entry in rows(&board["prioritization"]["builds"]) {
        if !projection::truthy(&entry["ticket"]) || entry["ticket"] != t["ref"] {
            continue;
        }
        let row = pick(entry, KEYS);
        if let Some(prior) = builds
            .iter_mut()
            .find(|r| projection::truthy(&row["kt"]) && r["kt"] == row["kt"])
        {
            for (k, v) in row.as_object().ok_or(Error::Storage)? {
                if projection::truthy(v) {
                    prior[k] = v.clone();
                }
            }
        } else if projection::truthy(&row) {
            builds.push(row);
        }
    }
    Ok(Value::Array(builds))
}

fn milestone(ms: &Value, states: &States) -> Value {
    let mut row = pick(
        ms,
        "id name name_ja target target_note status outcome lead support notes source_url asana_url",
    );
    row["tickets"] = list(&ms["tickets"], "ref title asana_url assignee state");
    row["phases"] = Value::Array(
        rows(&ms["phases"])
            .map(|p| {
                let mut phase = pick(p, "what when state who due note");
                phase["items"] = json!(ids(&p["items"]));
                phase
            })
            .collect(),
    );
    let items = ids(&ms["items"]);
    let tracked: Vec<_> = items.iter().filter_map(|n| states.get(n)).collect();
    row["items"] = json!(items);
    row["done"] = json!(tracked.iter().filter(|s| !open(s)).count());
    row["total"] = json!(tracked.len());
    row
}

fn when(event: &Value) -> (&str, &str) {
    let at = text(&event["at"]);
    (text(&event["on"]), if at.is_empty() { "00:00" } else { at })
}

fn minute(s: &str) -> String {
    s.chars()
        .take(16)
        .map(|c| if c == ' ' { 'T' } else { c })
        .collect()
}

fn ticket(
    t: &Value,
    data: &Value,
    states: &States,
    script: &Value,
    today: &str,
    full: bool,
) -> Result<Value> {
    let mut row = pick(
        t,
        if full {
            "ref title_en title_ja asana_url where_it_stands"
        } else {
            "ref title_en title_ja"
        },
    );
    let p = &t["prep"];
    let asana = &t["asana"];
    let jobs: Vec<_> = rows(&t["items"])
        .map(|j| job(j, states, full, today))
        .collect::<Result<_>>()?;
    let scripted = rows(&p["script"]).next().is_some();
    let mut events: Vec<_> = rows(&t["events"]).collect();
    let mut built = minute(text(&p["built_at"]));
    if built.is_empty() {
        built = minute(text(&script["built_at"]));
    }
    let stale = scripted
        && (built.is_empty()
            || text(&script["for_date"]) < today
            || minute(text(&t["last_activity"]["at"])) > built
            || events.iter().any(|e| {
                let (date, at) = when(e);
                date.len() == 10 && minute(&format!("{date}T{at}")) > built
            }));
    row["priority"] = json!(text(&asana["priority"]));
    row["status"] = json!(text(&asana["status"]));
    row["completed"] = json!(projection::truthy(&asana["completed"]));
    row["order"] = json!(p["order"].as_i64());
    row["has_script"] = json!(scripted);
    row["stale"] = json!(stale);
    row["total"] = json!(jobs.len());
    row["done"] = json!(jobs.iter().filter(|j| !open(text(&j["state"]))).count());
    row["jobs"] = Value::Array(jobs);
    if full {
        row["asana"] = pick(
            asana,
            "status status_should assignee completed section due_on",
        );
        row["build_stage"] = json!(text(&t["internal_ticket"]["build"]["stage"]));
        row["closes_when"] = list(&t["closes_when"], "what who state note");
        row["terms"] = list(&t["terms"], "term say means source_url");
        events.sort_by_key(|e| std::cmp::Reverse(when(e)));
        row["events"] = Value::Array(
            events
                .into_iter()
                .map(|e| pick(e, "on at who what so_what where source_url"))
                .collect(),
        );
        row["prep"] = prep(p);
        row["builds"] = builds(t, data)?;
        let jobs: HashSet<_> = rows(&row["jobs"]).map(|j| text(&j["id"])).collect();
        let linked = |p: &Value| ids(&p["items"]).iter().any(|id| jobs.contains(id.as_str()));
        let milestones = rows(&data["milestones"])
            .filter(|ms| {
                rows(&ms["tickets"]).any(|t| t["ref"] == row["ref"])
                    || linked(ms)
                    || rows(&ms["phases"]).any(linked)
            })
            .map(|ms| ms["id"].clone())
            .collect();
        row["milestones"] = Value::Array(milestones);
    }
    Ok(row)
}

const MILESTONE_FIELDS: &str = "id name name_ja target status confidence update";

fn huddle(data: &Value) -> Value {
    let h = &data["huddle"];
    let mut result = pick(h, "for_date at");
    let mut updates: Vec<_> = rows(&h["milestones"]).collect();
    let mut milestones = Vec::new();
    for m in rows(&data["milestones"]) {
        let update = updates.iter().rfind(|u| u["id"] == m["id"]).copied();
        updates.retain(|u| u["id"] != m["id"]);
        if m["in_huddle"] == false || (m["status"] == "done" && update.is_none()) {
            continue;
        }
        let mut merged = pick(m, MILESTONE_FIELDS);
        if let Some(u) = update {
            for field in MILESTONE_FIELDS.split_whitespace() {
                if projection::truthy(&u[field]) && (u[field].is_string() || u[field].is_number()) {
                    merged[field] = u[field].clone();
                }
            }
        }
        milestones.push(merged);
    }
    milestones.extend(
        updates
            .into_iter()
            .filter(|u| projection::truthy(&u["name"]) || projection::truthy(&u["update"]))
            .map(|u| pick(u, MILESTONE_FIELDS)),
    );
    result["milestones"] = Value::Array(milestones);
    result["blockers"] = Value::Array(
        h["blockers"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|b| {
                let entry = match b {
                    Value::Object(_) => pick(b, "blocker status milestone waiting_on next_step"),
                    Value::String(s) => json!({"blocker":s}),
                    _ => return None,
                };
                match text(&entry["blocker"])
                    .trim()
                    .trim_end_matches('.')
                    .to_ascii_lowercase()
                    .as_str()
                {
                    "" | "no blocker" | "no blockers" => None,
                    _ => Some(entry),
                }
            })
            .collect(),
    );
    result["plate"] = Value::Array(
        h["plate"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|s| s.is_string())
            .cloned()
            .collect(),
    );
    result
}

// Keep planning separate from deadlines. A suggested workday never turns
// into a due date or an overdue alert. The home week carries missed chases.
fn week(data: &Value, today: &str, offset: i64) -> Result<Value> {
    use time::{Date, Duration, Weekday};
    if !(-52..=52).contains(&offset) {
        return Err(Error::Invalid("Choose a week within one year."));
    }
    let today = Date::parse(
        today,
        &time::format_description::well_known::Iso8601::DEFAULT,
    )
    .map_err(|_| Error::Missing)?;
    let n = i64::from(today.weekday().number_days_from_monday());
    let delta = if n >= 5 { 7 - n } else { -n };
    let start = today
        .checked_add(Duration::days(delta + offset * 7))
        .ok_or(Error::Missing)?;
    start.checked_add(Duration::days(4)).ok_or(Error::Missing)?;
    let mut days: Vec<_> = (0..5)
        .map(|i| json!({"date":(start+Duration::days(i)).to_string(),"jobs":[]}))
        .collect();
    for t in rows(&data["tickets"]) {
        for j in rows(&t["items"]) {
            let status = projection::job_state(j);
            if !open(status) {
                continue;
            }
            let real = match status {
                "todo" => scheduled_day(&j["due_by"]),
                "hold" => scheduled_day(&j["hold"]["revisit"]),
                _ => scheduled_day(&j["waits_on"]["chase_on"]),
            };
            let when = if let Some(date) = real {
                Date::parse(
                    date,
                    &time::format_description::well_known::Iso8601::DEFAULT,
                )
                .map_err(|_| Error::Missing)?
            } else if status == "todo" || status == "hold" {
                match text(&j["urgency"]).trim().to_ascii_lowercase().as_str() {
                    "" | "monitor" | "waiting" | "watch" => continue,
                    "today" | "now" | "urgent" => today,
                    _ if n >= 4 => today,
                    _ => today.next_day().ok_or(Error::Missing)?,
                }
            } else {
                continue;
            };
            let day = if offset == 0 && (when < today || when < start) {
                today.max(start)
            } else {
                when
            };
            let pos = (day - start).whole_days();
            if !(0..7).contains(&pos) {
                continue;
            }
            let index = if matches!(day.weekday(), Weekday::Saturday | Weekday::Sunday) {
                4
            } else {
                pos as usize
            };
            days[index]["jobs"].as_array_mut().ok_or(Error::Storage)?.push(json!({
                "id":projection::job_id(j)?,"on":when.to_string(),"guess":real.is_none(),"late":real.is_some()&&when<today
            }));
        }
    }
    Ok(json!({"days":days}))
}

fn room_view(data: &Value, room: &str, today: &str) -> Result<Value> {
    let mut result = match room {
        "rollup" => {
            let r = &data["xws"];
            let mut result = pick(r, "for_date at headline");
            result["raised"] = Value::Array(
                rows(&r["raised"])
                    .map(|item| {
                        let mut entry = pick(item, "ref why");
                        entry["say"] = list(&item["say"], "ja_ruby en");
                        entry
                    })
                    .collect(),
            );
            result
        }
        "huddle" => huddle(data),
        "notes" => {
            let mut notes = Vec::new();
            for (key, title) in [
                ("meeting_note", "Main meeting"),
                ("migration_note", "Programme meeting"),
            ] {
                let value = &data[key];
                if !value.is_object() || !projection::truthy(value) {
                    continue;
                }
                let mut note = pick(value, "date found title gist url");
                if text(&note["title"]).is_empty() {
                    note["title"] = json!(title);
                }
                notes.push(note);
            }
            notes.extend(rows(&data["other_notes"]).map(|n| pick(n, "date found title gist url")));
            notes.sort_by(|a, b| text(&b["date"]).cmp(text(&a["date"])));
            let sessions: Vec<_> = rows(&data["sessions"])
                .filter(|s| s["skipped"] != true && rows(&s["notes"]).next().is_some())
                .map(|s| {
                    let mut entry = pick(s, "date at label title");
                    entry["notes"] = list(&s["notes"], "ref think say_ja say_en");
                    entry
                })
                .collect();
            json!({"for_date":today,"notes":notes,"sessions":sessions})
        }
        _ => return Err(Error::Invalid("Unknown meeting.")),
    };
    result["stale"] = json!(text(&result["for_date"]) < today);
    result["kind"] = json!(room);
    Ok(json!({"room":result}))
}

fn rooms(data: &Value, today: &str) -> Value {
    let mut groups = Vec::new();
    for (kind, key) in [("rollup", "xws"), ("huddle", "huddle")] {
        let block = &data[key];
        if !projection::truthy(block)
            && !(kind == "huddle"
                && rows(&data["milestones"])
                    .any(|m| m["in_huddle"] != false && m["status"] != "done"))
        {
            continue;
        }
        let mut summary = pick(block, "for_date at");
        summary["kind"] = json!(kind);
        summary["stale"] = json!(text(&block["for_date"]) < today);
        groups.push(summary);
    }
    if ["meeting_note", "migration_note", "other_notes"]
        .iter()
        .any(|key| projection::truthy(&data[key]))
        || rows(&data["sessions"])
            .any(|s| s["skipped"] != true && rows(&s["notes"]).next().is_some())
    {
        groups.push(json!({"kind":"notes","stale":false}));
    }
    Value::Array(groups)
}

fn project(data: &Value, selected: Option<&str>, today: &str) -> Result<Value> {
    let mut states = HashMap::new();
    for t in rows(&data["tickets"]) {
        for j in rows(&t["items"]) {
            states.insert(projection::job_id(j)?, projection::job_state(j).to_owned());
        }
    }
    let meta = if projection::truthy(&data["script"]) {
        &data["script"]
    } else {
        &data["standup"]
    };
    let mut script = pick(meta, "for_date at built_at headline");
    if script.get("for_date").is_none() {
        script["for_date"] = json!(text(&meta["date"]));
    }
    if let Some(selected) = selected {
        let mut matching = rows(&data["tickets"]).filter(|t| t["ref"] == selected);
        let active = matching
            .next()
            .filter(|_| matching.next().is_none())
            .ok_or(Error::Conflict(
                "Select the ticket again from the latest board.",
            ))?;
        return Ok(json!({"ticket":ticket(active,data,&states,&script,today,true)?}));
    }
    let tickets: Vec<_> = rows(&data["tickets"])
        .map(|t| ticket(t, data, &states, &script, today, false))
        .collect::<Result<_>>()?;
    let milestones: Vec<_> = rows(&data["milestones"])
        .map(|m| milestone(m, &states))
        .collect();
    let sessions: Vec<_> = rows(&data["sessions"])
        .map(|s| {
            let mut row = pick(s, "kind date at label title place focus skipped reason");
            row["timetable"] = list(&s["timetable"], "at what mine");
            row["agenda"] = list(&s["agenda"], "topic why owner");
            row["bring"] = Value::Array(
                s["bring"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|s| !text(s).is_empty())
                    .cloned()
                    .collect(),
            );
            row
        })
        .collect();
    script["before_start"] = Value::Array(
        meta["before_start"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| match v {
                Value::String(s) => Some(json!({"what":s})),
                Value::Object(_) => Some(pick(v, "label what ref")),
                _ => None,
            })
            .collect(),
    );
    let mut brief = Value::Null;
    if text(&data["brief"]["for_date"]) == today {
        brief = pick(&data["brief"], "for_date built_at");
        brief["lines"] = Value::Array(
            rows(&data["brief"]["lines"])
                .take(5)
                .map(|l| {
                    let mut entry = pick(l, "what kind ref source_url at");
                    entry["items"] = json!(ids(&l["items"]));
                    entry
                })
                .collect(),
        );
    }
    Ok(json!({
        "brief":brief,
        "checked_at":text(&data["checked_at"]),
        "rooms":rooms(data,today),
        "sessions":sessions,
        "script":script,
        "tickets":tickets,
        "milestones":milestones
    }))
}

/// Join one requested Week to the same verified board used for its jobs.
/// Calendar attachments, links and event identities stay at the host.
pub fn minutes(db: &Connection, req: &Value, cache: &mut projection::BoardCache) -> Result<Value> {
    let signature = req["expected_board"].as_str().ok_or(Error::Missing)?;
    let board = cache.read(db, signature)?;
    minutes::join(&board, req)
}

mod minutes {
    use super::*;
    use regex::Regex;
    use serde::Deserialize;
    use std::sync::LazyLock;

    static DOCUMENT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"/d/([\pL\pN_-]{20,})").unwrap());
    static TIME_SUFFIX: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\s+\d{1,2}:\d{2}.*$").unwrap());
    static PUNCTUATION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^\pL\pN]+").unwrap());

    fn key(value: &str) -> String {
        if value.is_empty() {
            String::new()
        } else {
            hex(&Sha256::digest(value))
        }
    }

    fn doc(url: &Value) -> String {
        let url = text(url);
        if !url.contains("/d/") {
            return String::new();
        }
        DOCUMENT
            .captures(url)
            .map(|m| key(&m[1]))
            .unwrap_or_default()
    }

    #[derive(Deserialize)]
    struct Entry<'a> {
        slot: usize,
        name: &'a str,
        main: bool,
        at: &'a str,
        until: &'a str,
    }

    #[derive(Deserialize)]
    struct Call<'a> {
        day: &'a str,
        #[serde(borrow)]
        docs: HashSet<&'a str>,
        #[serde(borrow)]
        entries: Vec<Entry<'a>>,
    }

    #[derive(Deserialize)]
    struct Candidate<'a> {
        day: &'a str,
        room: &'a str,
        title: &'a str,
        #[serde(borrow)]
        docs: Vec<&'a str>,
        #[serde(borrow)]
        links: Vec<&'a str>,
    }

    #[derive(Deserialize)]
    struct Standup<'a> {
        day: &'a str,
        ready: bool,
        #[serde(borrow)]
        docs: Vec<&'a str>,
    }

    #[derive(Deserialize)]
    struct Inputs<'a> {
        #[serde(borrow)]
        calls: Vec<Call<'a>>,
        #[serde(borrow)]
        candidates: Vec<Candidate<'a>>,
        #[serde(borrow)]
        standup: Option<Standup<'a>>,
    }

    fn unread<'a>(
        board: &Value,
        input: &Inputs<'a>,
        mut seen: HashSet<String>,
    ) -> HashSet<&'a str> {
        let mut links = HashSet::new();
        let mut named = Vec::new();
        for note in rows(&board["other_notes"]) {
            let title = TIME_SUFFIX
                .replace(text(&note["title"]), "")
                .trim()
                .to_lowercase();
            named.push((text(&note["date"]), title));
        }
        for note in
            rows(&board["other_notes"]).chain([&board["meeting_note"], &board["migration_note"]])
        {
            links.insert(key(text(&note["url"])));
            seen.insert(doc(&note["url"]));
        }
        seen.remove("");
        links.remove("");
        let mut late = HashSet::new();
        for event in &input.candidates {
            let read = if !event.room.is_empty() {
                // A ticket citation cannot replace the room's own note.
                let note = &board[event.room];
                let date = text(&note["date"]);
                date > event.day
                    || (date == event.day && note["found"] == true && covers(note, &event.docs))
            } else {
                event.links.iter().any(|&url| links.contains(url))
                    || event.docs.iter().any(|&id| seen.contains(id))
                    || named.iter().any(|(day, title)| {
                        *day == event.day
                            && !title.is_empty()
                            && (title.starts_with(event.title) || event.title.starts_with(title))
                    })
            };
            if !read {
                late.extend(event.docs.iter().copied());
            }
        }
        if let Some(call) = &input.standup {
            let note = &board["meeting_note"];
            let done = if note["found"] == true {
                text(&note["date"])
            } else {
                ""
            };
            // A same-day fallback can precede the shared call's transcript.
            if done < call.day || (done == call.day && call.ready && !covers(note, &call.docs)) {
                late.extend(call.docs.iter().copied());
            }
        }
        late
    }

    fn covers(note: &Value, docs: &[&str]) -> bool {
        let id = doc(&note["url"]);
        !id.is_empty() && docs.contains(&id.as_str())
    }

    /// A citation applies to the timed segment of a shared call, falling back
    /// to all matching segments if it has no time or that time falls outside.
    fn matches(entry: &Entry, citation: bool, name: &str) -> bool {
        citation
            || match name {
                "standup" | "thestandup" => entry.main,
                _ => name.chars().take(6).count() == 6 && entry.name.contains(name),
            }
    }

    pub(super) fn join(board: &Value, request: &Value) -> Result<Value> {
        let input = Inputs::deserialize(request).map_err(|_| Error::Missing)?;
        if request["pending"] == true {
            // The receipt has no visible calls to join. Only compare citation
            // keys, once, even when a user has thousands of calendar events.
            let seen = rows(&board["tickets"])
                .flat_map(|ticket| rows(&ticket["events"]))
                .map(|event| doc(&event["source_url"]))
                .filter(|id| !id.is_empty())
                .collect();
            let mut pending = unread(board, &input, seen);
            pending.remove("");
            return Ok(json!(pending.len()));
        }
        let mut days = HashMap::<&str, Vec<usize>>::new();
        let mut slots = Vec::new();
        for (i, call) in input.calls.iter().enumerate() {
            if call.entries.iter().any(|e| e.slot >= call.entries.len()) {
                return Err(Error::Missing);
            }
            slots.push(vec![Vec::<&str>::new(); call.entries.len()]);
            days.entry(call.day).or_default().push(i);
        }
        let all: Vec<_> = (0..input.calls.len()).collect();
        let mut seen = HashSet::new();
        let has_docs = input.calls.iter().any(|call| !call.docs.is_empty());
        // Bound fan-out before constructing a potentially large JSON reply.
        let mut remaining = crate::MAX as usize;
        // Scan in board order once, including undated citations. No timeline,
        // text, draft, or unrelated board record leaves this process.
        for ticket in rows(&board["tickets"]) {
            let reference = text(&ticket["ref"]);
            for event in rows(&ticket["events"]) {
                let document = if has_docs {
                    doc(&event["source_url"])
                } else {
                    String::new()
                };
                let day = text(&event["on"]);
                let indices = if day.is_empty() {
                    Some(&all)
                } else {
                    days.get(day)
                };
                if let Some(indices) = indices {
                    let at = text(&event["at"]);
                    let room = text(&event["where"])
                        .split(['(', ',', '（', '、'])
                        .next()
                        .unwrap_or_default();
                    let lower = room.to_lowercase();
                    let name = PUNCTUATION.replace_all(&lower, "");
                    for &i in indices {
                        let call = &input.calls[i];
                        let cited = !document.is_empty() && call.docs.contains(document.as_str());
                        if !cited && day != call.day {
                            continue;
                        }
                        let eligible = |e: &Entry| matches(e, cited, &name);
                        let inside = |e: &Entry| !at.is_empty() && e.at <= at && at < e.until;
                        let timed = call.entries.iter().any(|e| eligible(e) && inside(e));
                        for entry in &call.entries {
                            if eligible(entry) && (!timed || inside(entry)) {
                                let list = &mut slots[i][entry.slot];
                                if list.last().copied() != Some(reference)
                                    && (!reference.is_empty() || !list.contains(&reference))
                                {
                                    remaining = remaining.checked_sub(reference.len() + 32).ok_or(
                                        Error::Invalid("The Week has too many linked tickets."),
                                    )?;
                                    list.push(reference);
                                }
                            }
                        }
                    }
                }
                if !document.is_empty() {
                    seen.insert(document);
                }
            }
        }
        let late = unread(board, &input, seen);
        Ok(Value::Array(
            input
                .calls
                .iter()
                .zip(slots)
                .map(|(call, refs)| json!({"refs":refs, "unread":!call.docs.is_disjoint(&late)}))
                .collect(),
        ))
    }
}

pub fn read(db: &Connection, req: &Value, cache: &mut projection::BoardCache) -> Result<Value> {
    // The dispatcher has already verified this revision in our transaction.
    let signature = req["expected_board"].as_str().ok_or(Error::Missing)?;
    let selected = match &req["ref"] {
        Value::Null => None,
        Value::String(s) => Some(s.as_str()),
        _ => return Err(Error::Missing),
    };
    let data = cache.read(db, signature)?;
    let today = req["today"].as_str().ok_or(Error::Missing)?;
    match &req["room"] {
        Value::Null => project(&data, selected, today),
        Value::String(room) if room == "week" && selected.is_none() => {
            week(&data, today, req["offset"].as_i64().ok_or(Error::Missing)?)
        }
        Value::String(room) if selected.is_none() => room_view(&data, room, today),
        _ => Err(Error::Invalid("Select a room or a ticket.")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn week_preserves_real_dates_and_marks_suggestions() -> Result<()> {
        let data = json!({"tickets":[{"items":[
            {"id":9,"state":"waiting","waits_on":{"chase_on":"2026-12-21"}},
            {"id":10,"urgency":"this-week"},
            {"id":11,"due_by":"2026-12-27"},
            {"id":12,"hold":{"revisit":"2026-12-24"}},
            {"id":14,"hold":{"until":"Approval"}},
            {"id":15},
            {"id":13,"state":"done","due_by":"2026-12-24"}
        ]}]});
        let page = week(&data, "2026-12-24", 0)?;
        let days = &page["days"];
        assert_eq!(days[0]["date"], "2026-12-21");
        assert_eq!(days[3]["jobs"][0]["late"], true);
        assert_eq!(days[3]["jobs"][1]["id"], "12");
        assert_eq!(days[4]["jobs"].as_array().unwrap().len(), 2);
        assert_eq!(days[4]["jobs"][0]["guess"], true);
        assert_eq!(days[4]["jobs"][1]["on"], "2026-12-27");
        assert_eq!(
            week(&data, "2026-12-26", 0)?["days"][0]["date"],
            "2026-12-28"
        );
        assert!(week(&data, "2026-12-26", 53).is_err());
        Ok(())
    }
    #[test]
    fn focus_respects_dependencies_and_the_workspace_day() -> Result<()> {
        let b = json!({"tickets":[{"ref":"A","items":[
          {"id":1,"state":"todo","urgency":"urgent","due_by":"2027-01-01"},
          {"id":2,"state":"waiting","waits_on":{"who":"Provider","chase_on":"2026-12-24"}},
          {"id":3,"state":"hold","hold":{"until":"after review","revisit":"2026-12-20"}},
          {"id":4,"state":"todo","after":2,"urgency":"today"},
          {"id":5,"state":"waiting","waits_on":{"chase_on":"2026-02-31"}},
          {"id":6,"state":"done","due_by":"2026-12-20"},
          {"id":7,"state":"todo","urgency":"NOW"}
        ]}]});
        let view = project(&b, None, "2026-12-24")?;
        let jobs = &view["tickets"][0]["jobs"];
        assert_eq!(
            rows(jobs)
                .filter(|j| j["action_today"] == true)
                .map(|j| text(&j["id"]))
                .collect::<Vec<_>>(),
            ["2", "3", "7"]
        );
        assert_eq!(jobs[1]["waits_on"]["who"], "Provider");
        assert_eq!(jobs[4]["action_date"], "");
        Ok(())
    }

    #[test]
    fn narrow_index_and_ordered_evidence() -> Result<()> {
        let board = json!({"tickets":[{"ref":"R","items":[{"id":4,"state":"done","draft":{"body_en":"PRIVATE"}}],
             "events":[{"on":"2026-10-11","what":"old"},{"on":"2026-10-12","what":"new"}],
             "prep":{"built_at":"2026-10-11T10:00","script":[{"lines":[{"ja_ruby":"{本日|ほんじつ}"}]}]}}],
             "script":{"for_date":"2026-10-12"},"milestones":[{"id":"m","items":[4,4]}]});
        let index = project(&board, None, "2026-10-12")?;
        assert_eq!(index["milestones"][0]["done"], 1);
        assert!(index["tickets"][0]["stale"] == true);
        assert!(!index.to_string().contains("本日"));
        let details = project(&board, Some("R"), "2026-10-12")?;
        assert_eq!(details["ticket"]["events"][0]["what"], "new");
        assert_eq!(details["ticket"]["milestones"], json!(["m"]));
        assert!(!details.to_string().contains("PRIVATE"));
        assert!(matches!(
            project(&board, Some("gone"), "2026-10-12"),
            Err(Error::Conflict(_))
        ));
        Ok(())
    }
}
