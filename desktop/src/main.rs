#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

#[cfg(feature = "desktop")]
mod host;
use dandori_native::{Board, Delta, Draft, Feed};
use std::{env, fs, io::Read, path::PathBuf, sync::Mutex, time::SystemTime};
const SAMPLE: &[u8] = include_bytes!("../../core/setup/sample-board.json");
type Result<T> = std::result::Result<T, &'static str>;

struct Input {
    path: PathBuf,
    signature: Option<(SystemTime, u64)>,
}
impl Input {
    fn inspect(&self) -> Result<(SystemTime, u64)> {
        let stat = self
            .path
            .symlink_metadata()
            .map_err(|_| "Board unavailable")?;
        if !stat.is_file()
            || stat.len() > 64 * 1024 * 1024
            || self.path.file_name() != Some("board.json".as_ref())
        {
            return Err("Select a regular board.json file under 64 MiB");
        }
        Ok((
            stat.modified().map_err(|_| "Missing modification time")?,
            stat.len(),
        ))
    }
    fn update(&mut self, feed: &mut Feed) -> Result<()> {
        let sig = self.inspect()?;
        if self.signature == Some(sig) {
            return Ok(());
        }
        let mut raw = Vec::with_capacity(sig.1 as usize);
        fs::File::open(&self.path)
            .map_err(|_| "Board unavailable")?
            .take(sig.1 + 1)
            .read_to_end(&mut raw)
            .map_err(|_| "Read failed")?;
        if raw.len() as u64 != sig.1 || self.inspect()? != sig {
            return Err("Waiting for an update to finish");
        }
        feed.replace(&raw)?;
        self.signature = Some(sig);
        Ok(())
    }
}
struct Session {
    feed: Feed,
    input: Option<Input>,
}
impl Session {
    fn refresh(&mut self) -> Result<()> {
        if let Some(input) = &mut self.input {
            input.update(&mut self.feed)?;
        }
        Ok(())
    }
}
#[cfg(feature = "desktop")]
#[tauri::command]
fn changes(after: u64, state: tauri::State<'_, Mutex<Session>>) -> Result<(bool, Delta)> {
    let mut session = state.lock().map_err(|_| "Session unavailable")?;
    session.refresh()?;
    Ok((session.input.is_none(), session.feed.delta(after)))
}
#[cfg(feature = "desktop")]
#[tauri::command]
fn drafts(id: u64, revision: u64, state: tauri::State<'_, Mutex<Session>>) -> Result<Vec<Draft>> {
    let mut session = state.lock().map_err(|_| "Session unavailable")?;
    session.refresh()?;
    session.feed.drafts(id, revision)
}
fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    #[cfg(feature = "desktop")]
    if args.first().is_some_and(|arg| arg == "--transfer") {
        if cfg!(feature = "fixture")
            || args.len() != 3
            || (args[1] != "export" && args[1] != "restore")
        {
            return Err("Use --transfer export FILE or --transfer restore FILE in a terminal");
        }
        let path = host::worker()
            .filter(|p| p.is_file() && !p.is_symlink())
            .ok_or("Missing engine")?;
        let status = std::process::Command::new(path)
            .env_remove("DANDORI_CLIENT")
            .env_remove("DANDORI_PORT")
            .arg("--native-transfer")
            .args(&args[1..])
            .status()
            .map_err(|_| "Transfer helper unavailable")?;
        return if status.success() {
            Ok(())
        } else {
            Err("Workspace transfer failed")
        };
    }
    #[cfg(feature = "desktop")]
    if args.is_empty() || args == ["--native"] {
        let path = host::worker().ok_or("Missing engine")?;
        if path.is_file() || !args.is_empty() || !cfg!(debug_assertions) {
            let fixture = cfg!(feature = "fixture");
            return host::run(&path, fixture);
        }
    }
    let mut session = Session {
        feed: Feed::new(Board::parse(SAMPLE)?),
        input: None,
    };
    match args.as_slice() {
        [] => {}
        [action, path] if action == "--watch" || action == "--audit" => {
            session.input = Some(Input {
                path: path.into(),
                signature: None,
            });
            session.refresh()?;
            if action == "--audit" {
                let cards = session.feed.delta(0).cards;
                let rows: Vec<_> = cards
                    .iter()
                    .map(|row| (row.id, &row.state, row.drafts))
                    .collect();
                println!(
                    "{}",
                    serde_json::to_string(&rows).map_err(|_| "Cannot produce audit")?
                );
                return Ok(());
            }
        }
        _ => return Err("Use --watch board.json or --audit board.json"),
    }
    #[cfg(feature = "desktop")]
    return tauri::Builder::default()
        .manage(Mutex::new(session))
        .invoke_handler(tauri::generate_handler![changes, drafts])
        .run(tauri::generate_context!())
        .map_err(|_| "Native window unavailable");
    #[cfg(not(feature = "desktop"))]
    Err("Build with the desktop feature to open a window")
}
fn main() {
    if let Err(error) = run() {
        eprintln!("{error}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn atomic_replacement_gap_and_read_error() {
        let root = env::temp_dir().join(format!(
            "dandori-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let path = root.join("board.json");
        let mut input = Input {
            path: path.clone(),
            signature: None,
        };
        let mut feed = Feed::new(Board::default());
        fs::write(&path, SAMPLE).unwrap();
        input.update(&mut feed).unwrap();
        let first = feed.delta(0);
        assert_eq!(first.cards.len(), 13);
        let mut edited: serde_json::Value = serde_json::from_slice(SAMPLE).unwrap();
        edited["tickets"][0]["items"][0]["title"] = "変更済み".into();
        let pending = root.join("new.json");
        fs::write(&pending, serde_json::to_vec(&edited).unwrap()).unwrap();
        fs::rename(pending, &path).unwrap();
        input.update(&mut feed).unwrap();
        let change = feed.delta(first.revision);
        assert_eq!(change.cards.len(), 1);
        assert_eq!(change.cards[0].title, "変更済み");
        fs::write(&path, b"{").unwrap();
        assert!(input.update(&mut feed).is_err());
        assert_eq!(feed.delta(change.revision).revision, change.revision);
        fs::remove_file(path).unwrap();
        fs::remove_dir(root).unwrap();
    }
}
