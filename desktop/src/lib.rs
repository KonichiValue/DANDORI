//! Read-only native projection. No account, network, or filesystem access in this module.
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Debug, Serialize, Clone, PartialEq, Eq)]
pub struct Card {
    pub id: u64,
    pub ticket: String,
    pub title: String,
    pub state: String,
    pub summary: String,
    pub drafts: usize,
}

#[derive(Serialize, PartialEq, Eq, Debug, Clone)]
pub struct Draft {
    target: String,
    english: String,
    japanese: String,
    posted: bool,
}

#[derive(Debug, PartialEq, Eq)]
struct Entry {
    card: Card,
    drafts: Vec<Draft>,
}

#[derive(Debug, Default)]
pub struct Board {
    checked: String,
    tickets: usize,
    jobs: BTreeMap<u64, Entry>,
}

#[derive(Serialize, Debug)]
pub struct Summary {
    pub tickets: usize,
    pub jobs: usize,
    pub open: usize,
    pub drafts: usize,
}

#[derive(Serialize)]
pub struct Delta {
    pub revision: u64,
    pub reset: bool,
    pub checked: String,
    pub cards: Vec<Card>,
    pub removed: Vec<u64>,
}

type Result<T> = std::result::Result<T, &'static str>;

fn text(value: &Value, field: &str) -> String {
    value[field].as_str().unwrap_or_default().to_owned()
}

fn preferred(item: &Value, ticket: &Value, field: &str, fallback: &str) -> String {
    let s = text(item, field);
    if s.is_empty() {
        text(ticket, fallback)
    } else {
        s
    }
}

impl Board {
    pub fn parse(raw: &[u8]) -> Result<Self> {
        let data: Value = serde_json::from_slice(raw).map_err(|_| "Invalid board JSON")?;
        let tickets = data["tickets"].as_array().ok_or("Missing tickets")?;
        let mut jobs = BTreeMap::new();
        for ticket in tickets {
            if !ticket.is_object() {
                return Err("Invalid ticket");
            }
            let Some(items) = ticket.get("items") else {
                continue;
            };
            for item in items.as_array().ok_or("Invalid job list")? {
                let id = item["id"]
                    .as_u64()
                    .or_else(|| item["id"].as_str()?.parse().ok())
                    .filter(|n| *n > 0 && *n < 1 << 53)
                    .ok_or("Invalid job number")?;
                let held = item["hold"].as_object().is_some_and(|o| !o.is_empty());
                let state = item
                    .get("state")
                    .map_or(Some(if held { "hold" } else { "todo" }), Value::as_str)
                    .ok_or("Invalid job state")?;
                if !matches!(
                    state,
                    "todo" | "waiting" | "hold" | "done" | "sent" | "dropped"
                ) {
                    return Err("Unknown job state");
                }
                let drafts: Vec<_> = std::iter::once(&item["draft"])
                    .chain(item["drafts"].as_array().into_iter().flatten())
                    .filter(|d| d.as_object().is_some_and(|o| !o.is_empty()))
                    .map(|d| Draft {
                        target: text(d, "target"),
                        english: text(d, "body_en"),
                        japanese: preferred(d, d, "body_ruby", "body_ja"),
                        posted: ["posted", "sent"].iter().any(|k| {
                            !matches!(&d[*k], Value::Null | Value::Bool(false)) && d[*k] != ""
                        }),
                    })
                    .collect();
                let card = Card {
                    id,
                    ticket: text(ticket, "ref"),
                    title: preferred(item, ticket, "title", "title_en"),
                    state: state.into(),
                    summary: preferred(item, ticket, "where_it_stands", "where_it_stands"),
                    drafts: drafts.len(),
                };
                if jobs.insert(id, Entry { card, drafts }).is_some() {
                    return Err("Duplicate job number");
                }
            }
        }
        Ok(Self {
            checked: text(&data, "checked_at"),
            tickets: tickets.len(),
            jobs,
        })
    }
    pub fn summary(&self) -> Summary {
        Summary {
            tickets: self.tickets,
            jobs: self.jobs.len(),
            open: self
                .jobs
                .values()
                .filter(|r| matches!(r.card.state.as_str(), "todo" | "waiting" | "hold"))
                .count(),
            drafts: self.jobs.values().map(|r| r.drafts.len()).sum(),
        }
    }
}

pub struct Feed {
    current: Board,
    revision: u64,
    changed: Vec<u64>,
    removed: Vec<u64>,
}

impl Feed {
    pub fn new(board: Board) -> Self {
        Self {
            current: board,
            revision: 1,
            changed: Vec::new(),
            removed: Vec::new(),
        }
    }
    pub fn replace(&mut self, raw: &[u8]) -> Result<()> {
        let next = Board::parse(raw)?;
        let changed: Vec<_> = next
            .jobs
            .iter()
            .filter(|(id, row)| self.current.jobs.get(id) != Some(*row))
            .map(|(id, _)| *id)
            .collect();
        let removed: Vec<_> = self
            .current
            .jobs
            .keys()
            .filter(|id| !next.jobs.contains_key(id))
            .copied()
            .collect();
        if changed.is_empty()
            && removed.is_empty()
            && next.checked == self.current.checked
            && next.tickets == self.current.tickets
        {
            return Ok(());
        }
        self.current = next;
        self.changed = changed;
        self.removed = removed;
        self.revision += 1;
        Ok(())
    }
    pub fn delta(&self, after: u64) -> Delta {
        let reset = after == 0 || after > self.revision || self.revision - after > 1;
        let cards = if reset {
            self.current.jobs.values().map(|r| r.card.clone()).collect()
        } else if after == self.revision {
            vec![]
        } else {
            self.changed
                .iter()
                .map(|k| self.current.jobs[k].card.clone())
                .collect()
        };
        Delta {
            revision: self.revision,
            checked: self.current.checked.clone(),
            reset,
            cards,
            removed: if reset || after == self.revision {
                vec![]
            } else {
                self.removed.clone()
            },
        }
    }
    pub fn drafts(&self, id: u64, revision: u64) -> Result<Vec<Draft>> {
        if self.revision != revision {
            return Err("The board changed. Review this job again.");
        }
        Ok(self
            .current
            .jobs
            .get(&id)
            .ok_or("Job no longer present")?
            .drafts
            .clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const ONE: &[u8] =
        br#"{"tickets":[{"items":[{"id":1,"title":"a","draft":{"target":"one"}}]}]}"#;
    const TWO:&[u8]=br#"{"tickets":[{"items":[{"id":"1","title":"a","draft":{"target":"two"}},{"id":2,"state":"done"}]}]}"#;
    #[test]
    fn reject_duplicate_and_unknown_states() {
        for raw in [
            r#"{"tickets":[{"items":[{"id":1},{"id":"1"}]}]}"#,
            r#"{"tickets":[{"items":[{"id":1,"state":"maybe"}]}]}"#,
            "{}",
            "bad",
        ] {
            assert!(Board::parse(raw.as_bytes()).is_err());
        }
    }
    #[test]
    fn replay_and_invalid_input_preserve_last_good_revision() {
        let mut f = Feed::new(Board::parse(ONE).unwrap());
        f.replace(ONE).unwrap();
        assert!(f.replace(b"broken").is_err());
        assert_eq!(f.delta(1).cards.len(), 0);
        assert_eq!(f.drafts(1, 1).unwrap()[0].target, "one");
    }
    #[test]
    fn draft_only_change_invalidates_detail_and_gap_recovers() {
        let mut f = Feed::new(Board::parse(ONE).unwrap());
        f.replace(TWO).unwrap();
        assert!(f.drafts(1, 1).is_err());
        assert_eq!(f.delta(1).cards.len(), 2);
        assert_eq!(f.current.summary().open, 1);
        f.replace(ONE).unwrap();
        assert_eq!(f.delta(2).removed, vec![2]);
        assert!(f.delta(1).reset);
        assert!(f.delta(9).reset);
    }
}
