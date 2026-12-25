//! Recovery copies for Today. Archive the exact bytes that passed the
//! revision check. Never reopen the board to take a second, racing snapshot.
use crate::{job_write, token, Error, Result};
use serde_json::Value;
use std::{
    fs,
    path::{Path, PathBuf},
};

const KEEP: usize = 40;
const FAILED: Error = Error::Invalid(
    "Could not save a recovery copy. Check history folder permissions and available space.",
);

fn directory(path: &Path) -> std::io::Result<()> {
    let meta = fs::symlink_metadata(path)?;
    let valid = meta.is_dir() && !meta.is_symlink();
    #[cfg(windows)]
    let valid = {
        use std::os::windows::fs::MetadataExt;
        valid && meta.file_attributes() & 0x400 == 0
    };
    if !valid {
        return Err(std::io::ErrorKind::InvalidInput.into());
    }
    Ok(())
}

fn create(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    let result = {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().mode(0o700).create(path)
    };
    #[cfg(not(unix))]
    let result = fs::create_dir(path);
    match result {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => directory(path),
        Err(e) => Err(e),
    }
}

fn stamp(value: &str) -> bool {
    value.len() == 22
        && value.bytes().enumerate().all(|(i, b)| {
            if i == 8 || i == 15 {
                b == b'-'
            } else {
                b.is_ascii_digit()
            }
        })
}

pub fn save(path: &Path, original: &[u8], request: &Value) -> Result<PathBuf> {
    let at = request["backup_stamp"]
        .as_str()
        .filter(|v| stamp(v))
        .ok_or(FAILED)?;
    let reason = match request["reason"].as_str() {
        Some("tick") => "tick",
        Some("undo") => "undo",
        _ => return Err(FAILED),
    };
    let dir = path.with_file_name("history");
    create(&dir).map_err(|_| FAILED)?;
    let destination = dir.join(format!("board-{at}-{reason}-{}.json", token()?));
    job_write::publish(&destination, original, None).map_err(|_| FAILED)?;
    Ok(destination)
}

// Pruning happens after commit. A full disk or interruption here leaves
// extra copies, never a failed move or the loss of the just-saved revision.
pub fn prune(latest: &Path) -> std::io::Result<()> {
    let Some(dir) = latest.parent() else {
        return Ok(());
    };
    directory(dir)?;
    let mut candidates = Vec::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let path = entry.path();
        if path == latest || !entry.file_type()?.is_file() {
            continue;
        }
        let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        // Accept legacy second-resolution names too. Ignore unrelated files.
        let Some(name) = name
            .strip_prefix("board-")
            .and_then(|s| s.strip_suffix(".json"))
        else {
            continue;
        };
        if name.len() > 16
            && name.bytes().take(16).enumerate().all(|(i, b)| {
                if i == 8 || i == 15 {
                    b == b'-'
                } else {
                    b.is_ascii_digit()
                }
            })
        {
            candidates.push(path);
        }
    }
    candidates.sort_unstable();
    let excess = candidates.len().saturating_sub(KEEP - 1);
    for old in candidates.into_iter().take(excess) {
        directory(dir)?;
        fs::remove_file(old)?;
    }
    Ok(())
}
