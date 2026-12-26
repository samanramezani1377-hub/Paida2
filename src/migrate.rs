//! Moves the data of an existing Paida installation into a new data directory.
//! The source is opened read-only and every table is compared after copying.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, bail};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::backup;

const REPORT: &str = "migrate-report.json";

#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Table {
    pub rows: u64,
    pub sha256: String,
}

pub type Report = BTreeMap<String, BTreeMap<String, Table>>;

pub struct Sources {
    pub from: PathBuf,
    /// Media database, when it is not inside `from`.
    pub images_db: Option<PathBuf>,
    pub admin_db: Option<PathBuf>,
}

fn read_only(db: &Path) -> Result<Connection> {
    Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("opening {}", db.display()))
}

fn fingerprint(c: &Connection) -> Result<BTreeMap<String, Table>> {
    let names: Vec<String> = c
        .prepare(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
        )?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let mut tables = BTreeMap::new();
    for name in names {
        let mut statement = c.prepare(&format!("SELECT * FROM \"{name}\""))?;
        let columns = statement.column_count();
        let mut rows = statement.query([])?;
        let mut hash = Sha256::new();
        let mut count = 0;
        while let Some(row) = rows.next()? {
            count += 1;
            for i in 0..columns {
                match row.get_ref(i)? {
                    ValueRef::Null => hash.update(b"n"),
                    ValueRef::Integer(v) => {
                        hash.update(b"i");
                        hash.update(v.to_le_bytes());
                    }
                    ValueRef::Real(v) => {
                        hash.update(b"r");
                        hash.update(v.to_le_bytes());
                    }
                    ValueRef::Text(v) | ValueRef::Blob(v) => {
                        hash.update(b"b");
                        hash.update((v.len() as u64).to_le_bytes());
                        hash.update(v);
                    }
                }
            }
        }
        let sha256 = hash.finalize().iter().map(|b| format!("{b:02x}")).collect();
        tables.insert(
            name,
            Table {
                rows: count,
                sha256,
            },
        );
    }
    Ok(tables)
}

/// Copies one database. A target that exists was verified by an earlier,
/// interrupted run, so it is left as it is.
fn copy_verified(source: &Path, target: &Path) -> Result<Option<BTreeMap<String, Table>>> {
    if target.exists() {
        return Ok(None);
    }
    if let Some(parent) = target.parent() {
        fs::create_dir_all(parent)?;
    }
    let partial = target.with_extension("db.partial");
    if partial.exists() {
        fs::remove_file(&partial)?;
    }
    let c = read_only(source)?;
    let to = partial.to_str().context("target path is not UTF-8")?;
    c.execute("VACUUM INTO ?1", [to])
        .with_context(|| format!("copying {}", source.display()))?;
    let before = fingerprint(&c)?;
    backup::check(&partial)?;
    let after = fingerprint(&read_only(&partial)?)?;
    if before != after {
        bail!(
            "copy of {} differs from the source; is the old service still running?",
            source.display()
        );
    }
    fs::rename(&partial, target)?;
    Ok(Some(after))
}

fn media_source(sources: &Sources) -> Option<PathBuf> {
    if let Some(path) = &sources.images_db {
        return Some(path.clone());
    }
    [
        sources.from.join("images/images.db"),
        sources.from.join("images-store/images/images.db"),
    ]
    .into_iter()
    .find(|p| p.exists())
}

pub fn migrate(sources: &Sources, to: &Path, admin_target: &Path) -> Result<Report> {
    let main = sources.from.join("paida.db");
    if !main.exists() {
        bail!("there is no paida.db in {}", sources.from.display());
    }
    fs::create_dir_all(to)?;
    if fs::canonicalize(to)? == fs::canonicalize(&sources.from)? {
        bail!("the source and the target must be different directories");
    }
    if to.join(REPORT).exists() {
        bail!("{} has already been migrated", to.display());
    }
    let mut plan = vec![("paida.db", main, to.join("paida.db"))];
    if let Some(path) = media_source(sources) {
        plan.push(("images.db", path, to.join("images/images.db")));
    }
    if let Some(path) = &sources.admin_db {
        plan.push(("admin.db", path.clone(), admin_target.to_path_buf()));
    }
    let mut report = Report::new();
    for (name, source, target) in plan {
        if !source.exists() {
            bail!("{} does not exist", source.display());
        }
        eprintln!("copying and verifying {name}");
        if let Some(tables) = copy_verified(&source, &target)? {
            report.insert(name.to_string(), tables);
        }
    }
    eprintln!("building the indexes");
    backup::rebuild_indexes(to)?;
    fs::write(to.join(REPORT), serde_json::to_vec_pretty(&report)?)?;
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::index::SearchIndex;
    use crate::store::{Doc, Store};

    fn found(data: &Path) -> usize {
        let store = Store::open(data).unwrap();
        SearchIndex::open(data)
            .unwrap()
            .search(&store, "شیراز", 0, 10)
            .unwrap()
            .len()
    }

    #[test]
    fn migrate_backup_and_restore_keep_the_data() {
        let base = std::env::temp_dir().join(format!("paida-migrate-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let (old, new, copies) = (base.join("old"), base.join("new"), base.join("copies"));
        let store = Store::open(&old).unwrap();
        store
            .add_seed("example.ir", "https://example.ir/")
            .unwrap();
        let text = "گزارش سفر به شیراز و دیدن حافظیه".to_string();
        store
            .save_page(
                &Doc {
                    url: "https://example.ir/".into(),
                    title: "سفر به شیراز".into(),
                    description: String::new(),
                    text_chars: text.chars().count(),
                    text,
                    published: None,
                    outbound_links: 0,
                    ext_links: Some(0),
                },
                200,
            )
            .unwrap();
        drop(store);

        let sources = Sources {
            from: old.clone(),
            images_db: None,
            admin_db: None,
        };
        let report = migrate(&sources, &new, &new.join("admin.db")).unwrap();
        assert_eq!(report["paida.db"]["urls"].rows, 1);
        assert_eq!(found(&new), 1);
        assert!(migrate(&sources, &new, &new.join("admin.db")).is_err());

        backup::backup(&new, &new.join("admin.db"), &copies).unwrap();
        // A second backup replaces the first.
        backup::backup(&new, &new.join("admin.db"), &copies).unwrap();
        Store::open(&new)
            .unwrap()
            .remove("https://example.ir/", 410, "gone")
            .unwrap();
        backup::restore(&new, &new.join("admin.db"), &copies).unwrap();
        assert_eq!(found(&new), 1);
        let _ = fs::remove_dir_all(&base);
    }
}
