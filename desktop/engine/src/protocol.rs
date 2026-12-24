//! Read-only MCP protocol policy. The transport decodes JSON and projects
//! metadata only. No endpoint, session, cursor, credential, tool argument
//! value, server description, or unreviewed record enters these commands.
use crate::{Error, Result};
use serde_json::{json, Value};

const INVALID: Error = Error::Invalid("Invalid connector control message.");
const LEGACY: [&str; 3] = ["2025-11-25", "2025-06-18", "2025-03-26"];

// Only a rejected initial discovery can negotiate an older session. Never
// resend a tool invocation after an HTTP, protocol, or ambiguous read error.
fn http(req: &Value) -> Result<&'static str> {
    let method = req["method"].as_str().ok_or(INVALID)?;
    let notification = method == "notifications/initialized";
    let status = req["status"].as_u64().ok_or(INVALID)?;
    Ok(match status {
        401 => "auth",
        403 => "permission",
        429 | 503 => "rate_limit",
        410 | 412 => "cursor",
        400 if method == "tools/list" && req["seq"] == 1 => "probe",
        202 if notification => "accepted",
        200 if matches!(method, "initialize" | "tools/list" | "tools/call") => {
            match req["media"].as_str() {
                Some("application/json") => "json",
                Some("text/event-stream") => "sse",
                _ => "protocol",
            }
        }
        _ => "http",
    })
}

fn envelope(req: &Value) -> Result<&'static str> {
    let expected = req["seq"].as_u64().filter(|n| *n > 0).ok_or(INVALID)?;
    if req["sse"] == true && req["has_id"] == false {
        // Some older servers omit the JSON-RPC version on progress events.
        // Never discard an error or a result with a missing correlation ID.
        return Ok(
            if req["has_method"] == true && req["has_error"] == false && req["result"] == false {
                "progress"
            } else {
                "protocol"
            },
        );
    }
    if req["version"] != "2.0"
        || req["id"].as_u64() != Some(expected)
        || req["has_error"] != false
        || req["has_method"] != false
        || req["result"] != true
    {
        return Ok("protocol");
    }
    if req["method"] == "initialize"
        && (req["capabilities"] != true
            || !req["negotiated"]
                .as_str()
                .is_some_and(|v| LEGACY.contains(&v)))
    {
        return Ok("protocol");
    }
    Ok("result")
}

// Match the existing tool-name policy, including camelCase word boundaries.
pub(crate) fn read_name(name: &str) -> bool {
    if name == "notion-query-meeting-notes" {
        return true;
    }
    if name.is_empty() || name.len() > 128 || name.starts_with(['-', '.']) {
        return false;
    }
    let mut words = String::with_capacity(name.len());
    let mut lower = false;
    for c in name.chars() {
        if !c.is_ascii_alphanumeric() && !matches!(c, '_' | '.' | '-') {
            return false;
        }
        if lower && c.is_ascii_uppercase() {
            words.push('_');
        }
        lower = c.is_ascii_lowercase();
        words.push(c.to_ascii_lowercase());
    }
    let mut read = false;
    for word in words.split(['_', '.', '-']) {
        match word {
            "read" | "get" | "find" | "list" | "search" | "fetch" | "history" | "replies"
            | "lookup" => read = true,
            "add" | "create" | "delete" | "deleteall" | "put" | "post" | "send" | "edit"
            | "modify" | "patch" | "write" | "update" | "install" | "execute" | "remove"
            | "run" | "publish" | "upload" | "set" | "grant" | "revoke" | "mutate" | "invoke"
            | "sql" | "shell" | "command" | "eval" | "action" => return false,
            _ => {}
        }
    }
    read
}

fn eligible(tool: &Value) -> bool {
    tool["name"].as_str().is_some_and(read_name)
        && tool["read_only"] == true
        && tool["destructive"] == false
        && tool["object"] == true
        && tool["properties"] == true
        && tool["header"] == false
}

fn input(req: &Value) -> Result<bool> {
    let required = req["required"].as_array().ok_or(INVALID)?;
    let args = req["args"].as_object().ok_or(INVALID)?;
    Ok(required
        .iter()
        .all(|key| key.as_str().is_some_and(|key| args.contains_key(key)))
        && args.values().all(|arg| {
            arg["declared"] == true
                && arg["allowed"] == true
                && (arg["expected"].is_null()
                    || arg["expected"] == arg["actual"]
                    || (arg["actual"] == "integer" && arg["expected"] == "number"))
        }))
}

fn complete(req: &Value) -> Result<bool> {
    let size = req["rows"].as_u64().ok_or(INVALID)?;
    let seen = req["seen"].as_u64().ok_or(INVALID)?;
    if size.saturating_add(seen) > 5000
        || req["error"] != false
        || req["ok"] != true
        || req["truncated"] != false
        || req["partial"] != false
    {
        return Ok(false);
    }
    // A page token can advance the current scan, never the durable cursor.
    Ok(req["page"] == true
        || (req["more"] == false
            && req["last"] == true
            && (req["delta"] == false || req["checkpoint"] == true)))
}

pub fn handle(req: &Value) -> Result<Value> {
    match req["kind"].as_str() {
        Some("http") => Ok(json!(http(req)?)),
        Some("probe") => Ok(json!(
            if matches!(req["code"].as_i64(), Some(-32022..=-32020)) {
                "protocol"
            } else {
                "legacy"
            }
        )),
        Some("envelope") => Ok(json!(envelope(req)?)),
        Some("catalog") => {
            let tools = req["tools"]
                .as_array()
                .filter(|v| v.len() <= 1000)
                .ok_or(INVALID)?;
            Ok(Value::Array(
                tools
                    .iter()
                    .map(|tool| Value::Bool(eligible(tool)))
                    .collect(),
            ))
        }
        Some("input") => Ok(Value::Bool(input(req)?)),
        Some("page") => Ok(Value::Bool(complete(req)?)),
        _ => Err(INVALID),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_call_replay_or_notification_confusion() -> Result<()> {
        for (method, seq, status, outcome) in [
            ("tools/list", 1, 400, "probe"),
            ("tools/list", 2, 400, "http"),
            ("tools/call", 1, 400, "http"),
            ("tools/call", 2, 412, "cursor"),
            ("initialize", 2, 401, "auth"),
            ("tools/call", 3, 503, "rate_limit"),
            ("notifications/initialized", 3, 200, "http"),
            ("notifications/initialized", 3, 202, "accepted"),
        ] {
            assert_eq!(
                http(&json!({"method":method,"seq":seq,"status":status}))?,
                outcome
            );
        }
        Ok(())
    }

    #[test]
    fn explicit_read_only_names() {
        for name in [
            "GetTask",
            "slack_read_thread",
            "notion-query-meeting-notes",
            "search.tasks",
        ] {
            assert!(read_name(name));
        }
        for name in [
            "listAndDelete",
            "run_get",
            "fetch.shell",
            "list\n",
            "delete",
            "listAndSet",
        ] {
            assert!(!read_name(name));
        }
    }

    #[test]
    fn page_is_never_a_checkpoint() -> Result<()> {
        let mut p = json!({"rows":10,"seen":4990,"error":false,"ok":true,"truncated":false,
            "partial":false,"page":true,"more":true,"last":false,"delta":true,"checkpoint":false});
        assert!(complete(&p)?);
        p["page"] = json!(false);
        assert!(!complete(&p)?);
        p["more"] = json!(false);
        p["last"] = json!(true);
        assert!(!complete(&p)?);
        p["checkpoint"] = json!(true);
        assert!(complete(&p)?);
        p["rows"] = json!(11);
        assert!(!complete(&p)?);
        Ok(())
    }
}
