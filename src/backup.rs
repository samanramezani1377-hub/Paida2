//! One dataset, one backup. A backup is built aside, checked, and only then
//! takes the place of the previous one.

use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, PoisonError};
use std::time::SystemTime;

use anyhow::{Context, Result, bail};
use rusqlite::Connection;

use crate::index::{INDEX_DIR, SearchIndex};
use crate::store::Store;
use crate::{images, media_index};

const MAIN_DB: &str = "paida.db";
const MEDIA_DB: &str = "images/images.db";
const ADMIN_DB: &str = "admin.db";
const RESTORE_REQUEST: &str = "restore.request";
const DONE_FILE: &str = "complete";

static RUNNING: Mutex<()> = Mutex::new(());

pub fn default_dir(data: &Path) -> PathBuf {
    if let Some(dir) = std::env::var_os("PAIDA_BACKUP_DIR") {
        return PathBuf::from(dir);
    }
    let name = data
        .file_name()
        .map_or_else(|| "data".into(), |n| n.to_string_lossy().into_owned());
    data.with_file_name(format!("{name}-backup"))
}

pub fn last_backup(dir: &Path) -> Option<SystemTime> {
    fs::metadata(dir.join(DONE_FILE)).ok()?.modified().ok()
}

/// Held by every command that writes the data directory as a whole.
pub fn lock(data: &Path) -> Result<File> {
    fs::create_dir_all(data)?;
    let file = File::options()
        .create(true)
        .append(true)
        .open(data.join("paida.lock"))?;
    if file.try_lock().is_err() {
        bail!("another Paida process is using {}", data.display());
    }
    Ok(file)
}

pub(crate) fn check(db: &Path) -> Result<()> {
    let c = Connection::open(db)?;
    let result: String = c.query_row("PRAGMA quick_check", [], |r| r.get(0))?;
    if result != "ok" {
        bail!("{} failed its integrity check: {result}", db.display());
    }
    Ok(())
}

/// A consistent copy of a database that may be in use.
fn copy_db(source: &Path, target: &Path) -> Result<()> {
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent)?;
    }
    let c = Connection::open(source)?;
    c.busy_timeout(std::time::Duration::from_secs(60))?;
    let to = target.to_str().context("backup path is not UTF-8")?;
    c.execute("VACUUM INTO ?1", [to])
        .with_context(|| format!("copying {}", source.display()))?;
    check(target)
}

fn remove_dir(dir: &Path) -> Result<()> {
    if dir.exists() {
        fs::remove_dir_all(dir)?;
    }
    Ok(())
}

pub fn backup(data: &Path, admin_db: &Path, dir: &Path) -> Result<()> {
    let _running = RUNNING.lock().unwrap_or_else(PoisonError::into_inner);
    if !data.join(MAIN_DB).exists() {
        bail!("there is no database in {}", data.display());
    }
    let partial = dir.with_extension("partial");
    let old = dir.with_extension("old");
    remove_dir(&partial)?;
    let built = (|| -> Result<()> {
        for (source, name) in [
            (data.join(MAIN_DB), MAIN_DB),
            (data.join(MEDIA_DB), MEDIA_DB),
            (admin_db.to_path_buf(), ADMIN_DB),
        ] {
            if source.exists() {
                copy_db(&source, &partial.join(name))?;
            }
        }
        fs::write(partial.join(DONE_FILE), b"ok\n")?;
        Ok(())
    })();
    if let Err(error) = built {
        let _ = remove_dir(&partial);
        return Err(error);
    }
    // The old backup is removed only when a previous one is safely in place.
    if dir.exists() {
        remove_dir(&old)?;
        fs::rename(dir, &old)?;
    }
    fs::rename(&partial, dir)?;
    remove_dir(&old)
}

/// The backup to restore from: the current one, or the previous one if a
/// replacement was interrupted between its two renames.
fn usable(dir: &Path) -> Result<PathBuf> {
    for candidate in [dir.to_path_buf(), dir.with_extension("old")] {
        if candidate.join(DONE_FILE).exists() {
            return Ok(candidate);
        }
    }
    bail!("no complete backup in {}", dir.display())
}

pub fn request_restore(data: &Path) -> Result<()> {
    usable(&default_dir(data))?;
    fs::write(data.join(RESTORE_REQUEST), b"restore\n")?;
    Ok(())
}

/// Removes the request before acting on it, so a failure cannot loop.
pub fn take_restore_request(data: &Path) -> Result<bool> {
    let file = data.join(RESTORE_REQUEST);
    if !file.exists() {
        return Ok(false);
    }
    fs::remove_file(file)?;
    Ok(true)
}

fn with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    PathBuf::from(name)
}

/// Replaces the databases with the backup. The replaced files are kept in
/// `<data>.pre-restore` until the next restore. The service must be stopped.
pub fn restore(data: &Path, admin_db: &Path, dir: &Path) -> Result<()> {
    let from = usable(dir)?;
    let files = [
        (MAIN_DB, data.join(MAIN_DB)),
        (MEDIA_DB, data.join(MEDIA_DB)),
        (ADMIN_DB, admin_db.to_path_buf()),
    ];
    // Everything is copied and checked before anything is moved.
    for (name, target) in &files {
        let source = from.join(name);
        if source.exists() {
            if let Some(parent) = target.parent() {
                fs::create_dir_all(parent)?;
            }
            let staged = with_suffix(target, ".restore");
            fs::copy(&source, &staged)?;
            check(&staged)?;
        }
    }
    let aside = with_suffix(data, ".pre-restore");
    remove_dir(&aside)?;
    for (name, target) in &files {
        let staged = with_suffix(target, ".restore");
        if !staged.exists() {
            continue;
        }
        for suffix in ["", "-wal", "-shm"] {
            let current = with_suffix(target, suffix);
            if current.exists() {
                let kept = with_suffix(&aside.join(name), suffix);
                if let Some(parent) = kept.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::rename(&current, &kept)?;
            }
        }
        fs::rename(&staged, target)?;
    }
    rebuild_indexes(data)
}

/// Indexes are derived data: build them again from the databases.
pub(crate) fn rebuild_indexes(data: &Path) -> Result<()> {
    remove_dir(&data.join(INDEX_DIR))?;
    remove_dir(&data.join("images/index-v2"))?;
    remove_dir(&data.join("images/video-index-v2"))?;
    let marker = data.join(format!("{INDEX_DIR}.built"));
    if marker.exists() {
        fs::remove_file(marker)?;
    }
    let store = Store::open(data)?;
    store.mark_all_dirty()?;
    SearchIndex::open_current(data, &store)?.update(&store)?;
    let media = images::open(data)?;
    media.execute_batch("UPDATE images SET index_dirty=1; UPDATE videos SET index_dirty=1;")?;
    drop(media);
    media_index::initialize(data)?;
    media_index::process_pending(data)?;
    Ok(())
}
