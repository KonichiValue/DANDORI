//! Pure, bounded MCP page normalization. Only fields from the reviewed mapping
//! enter this function. No endpoint, credentials, tools or SQL are involved.
use crate::{digest, Error, Result};
use serde_json::{Map, Value};
use std::collections::HashMap;

const INVALID: &str = "Incomplete source page.";

fn invalid() -> Error {
    Error::Invalid(INVALID)
}

fn clean(data: &Value) -> Result<Value> {
    let mut record = Map::new();
    for (name, raw) in data.as_object().ok_or_else(invalid)? {
        let limit = match name.as_str() {
            "id" => 512,
            "text" => 100_000,
            "title" | "url" | "updated_at" | "author" | "revision" | "status" | "starts_at"
            | "ends_at" | "assignee" | "thread_id" | "meeting_id" => 4096,
            "deleted" if raw.is_boolean() => {
                record.insert(name.clone(), raw.clone());
                continue;
            }
            _ => return Err(invalid()),
        };
        // Python str.strip also treats the four ASCII separators as spaces.
        let value = match raw {
            Value::String(v) => v
                .trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
                .to_owned(),
            Value::Number(v) if v.is_i64() || v.is_u64() => v.to_string(),
            _ => return Err(invalid()),
        };
        if value.chars().count() > limit {
            return Err(invalid());
        }
        // The adapter also applies the original URL parser and Unicode
        // printability rules before the result can leave the read boundary.
        if name == "url" && !value.is_empty() {
            let (scheme, rest) = value.split_once("://").ok_or_else(invalid)?;
            let host = rest.split(['/', '?', '#']).next().unwrap_or_default();
            if !scheme.eq_ignore_ascii_case("https")
                || host.is_empty()
                || host.contains('@')
                || value
                    .chars()
                    .any(|c| c.is_control() || c.is_whitespace() || c == '\\')
            {
                return Err(invalid());
            }
        }
        record.insert(name.clone(), Value::String(value));
    }
    let mut item = Value::Object(record);
    let id = item["id"].as_str().ok_or_else(invalid)?;
    let needs_title = item["title"].as_str().is_none_or(str::is_empty);
    if id.is_empty()
        || id.chars().any(char::is_control)
        || (needs_title
            && item["text"].as_str().is_none_or(str::is_empty)
            && item["deleted"] != true)
    {
        return Err(invalid());
    }
    // Hash mapped evidence, including any upstream revision, before deriving
    // display fields. This matches earlier checkpoints across app upgrades.
    item["revision"] = Value::String(digest(&item));
    if needs_title {
        item["title"] = Value::String(
            item["text"]
                .as_str()
                .unwrap_or_default()
                .chars()
                .take(140)
                .collect(),
        );
    }
    Ok(item)
}

pub fn normalize(req: &Value) -> Result<Value> {
    let rows = req["rows"]
        .as_array()
        .filter(|v| v.len() <= 5000)
        .ok_or_else(invalid)?;
    let mut items = rows.iter().map(clean).collect::<Result<Vec<_>>>()?;
    let mut seen = HashMap::with_capacity(items.len());
    for item in &items {
        let id = item["id"].as_str().ok_or_else(invalid)?;
        if seen.insert(id, item).is_some_and(|first| first != item) {
            return Err(invalid());
        }
    }
    // One patch per row lets the adapter retain the already projected
    // evidence. Large transcripts don't travel back through the pipe just
    // because the worker verified their contents.
    for (source, record) in rows.iter().zip(&mut items) {
        record
            .as_object_mut()
            .ok_or_else(invalid)?
            .retain(|key, value| key == "revision" || source[key] != *value);
    }
    Ok(Value::Array(items))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn compatible_revisions_and_unicode_titles() {
        let input = json!({"id":123,"text":"\u{1c} 会議📝　","author":"Sam","updated_at":"00:02","revision":"provider"});
        let value = clean(&input).unwrap();
        assert_eq!(value["title"], "会議📝");
        assert_eq!(value["id"], "123");
        assert_eq!(
            value["revision"],
            "08cd6f0c3dc7156c308ef131b1144fedde59c5dbbbcffaab16d75fed20f16f85"
        );
        let removed = clean(&json!({"id":123,"deleted":true})).unwrap();
        assert_eq!(
            removed["revision"],
            "e19b8278248c0e3a502c50766f9a2a3169b725ae3af97c106559106258983865"
        );
        assert_eq!(removed["title"], "");
        let long = clean(&json!({"id":"x","text":"📝".repeat(141)})).unwrap();
        assert_eq!(long["title"], "📝".repeat(140));
    }

    #[test]
    fn patch_verifies_large_meeting_without_echoing_its_text() {
        let row = json!({"id":" 42 ","title":"Meeting notes","text":"会".repeat(100_000)});
        let batch = normalize(&json!({"rows":[row]})).unwrap();
        let patch = batch[0].as_object().unwrap();
        assert_eq!(patch.len(), 2);
        assert_eq!(patch["id"], "42");
        assert_eq!(patch["revision"].as_str().unwrap().len(), 64);
        assert!(!patch.contains_key("text"));
    }

    #[test]
    fn invalid_or_conflicting_rows_reject_the_whole_page() {
        let good = json!({"id":"x","title":"Change"});
        assert_eq!(
            normalize(&json!({"rows":[good,good]}))
                .unwrap()
                .as_array()
                .unwrap()
                .len(),
            2
        );
        for row in [
            json!({"id":"x","title":"Conflicts"}),
            json!({"id":"x","deleted":true}),
            json!({"id":"a","deleted":1}),
            json!({"id":"a","deleted":false}),
            json!({"id":"a","title":false}),
            json!({"id":"a","title":1.5}),
            json!({"id":"a","title":"Ok","private":"no"}),
            json!({"id":"a","title":"Ok","url":"http://example.org"}),
            json!({"id":"a","title":"Ok","url":"https://user@example.org"}),
            json!({"id":"a","title":"Ok","url":"https:///missing"}),
            json!({"id":"a","title":"Ok","url":"https://a.example\\data"}),
            json!({"id":"a\nb","title":"Hi"}),
            json!({"id":"あ".repeat(513),"title":"Hi"}),
            json!({"id":"a","text":"a".repeat(100_001)}),
            json!({"id":"a","title":"a".repeat(4097)}),
            Value::Null,
        ] {
            assert!(normalize(&json!({"rows":[good,row]})).is_err());
        }
        assert!(normalize(&json!({"rows":vec![good;5001]})).is_err());
    }
}
