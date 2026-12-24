//! Copy one verified SQLite read transaction, including WAL changes. The
//! caller publishes the checked file without overwriting a previous backup.
use crate::{token, Error, Result};
use rusqlite::{
    backup::{Backup, StepResult},
    Connection, OpenFlags,
};
use serde_json::Value;
use std::{fs, path::Path};

pub fn create(db: &Connection) -> Result<Value> {
    let directory = Path::new(db.path().ok_or(Error::Storage)?)
        .parent()
        .ok_or(Error::Storage)?;
    let name = format!(".backup-{}.sqlite3", token()?);
    let path = directory.join(&name);
    let mut opts = fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    drop(opts.open(&path)?);
    if let Err(err) = copy(db, &path) {
        let _ = fs::remove_file(&path);
        return Err(err);
    }
    Ok(Value::String(name))
}

fn copy(source: &Connection, path: &Path) -> Result<()> {
    let mut out = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    out.execute_batch("PRAGMA trusted_schema=OFF; PRAGMA synchronous=FULL;")?;
    {
        let backup = Backup::new(source, &mut out)?;
        if !matches!(backup.step(-1)?, StepResult::Done) {
            return Err(Error::Storage);
        }
    }
    out.execute_batch("PRAGMA journal_mode=DELETE;")?;
    if out.query_row("PRAGMA integrity_check", [], |row| row.get::<_, String>(0))? != "ok" {
        return Err(Error::Storage);
    }
    out.close().map_err(|_| Error::Storage)
}
