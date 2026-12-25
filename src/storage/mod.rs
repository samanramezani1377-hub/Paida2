use std::{
    path::{Path, PathBuf},
    sync::{Mutex, MutexGuard},
    time::Duration,
};

use anyhow::{Context, Result, bail};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS system_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hosts (
    host TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    last_crawled INTEGER,
    next_crawl_at INTEGER NOT NULL DEFAULT 0,
    crawl_delay_ms INTEGER NOT NULL DEFAULT 1000 CHECK(crawl_delay_ms BETWEEN 0 AND 3600000),
    failure_count INTEGER NOT NULL DEFAULT 0 CHECK(failure_count >= 0),
    quality_score REAL NOT NULL DEFAULT 0.0,
    trusted INTEGER NOT NULL DEFAULT 0 CHECK(trusted IN (0,1)),
    foreign_site INTEGER NOT NULL DEFAULT 0 CHECK(foreign_site IN (0,1))
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    canonical_url TEXT,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'und',
    content_hash TEXT NOT NULL,
    published_at INTEGER,
    fetched_at INTEGER NOT NULL,
    http_status INTEGER NOT NULL,
    indexed_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pages_host_idx ON pages(host);
CREATE INDEX IF NOT EXISTS pages_fetched_idx ON pages(fetched_at);
CREATE INDEX IF NOT EXISTS pages_pending_index_idx ON pages(indexed_at, id) WHERE indexed_at IS NULL;
CREATE TABLE IF NOT EXISTS crawl_queue (
    url TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0 CHECK(depth >= 0),
    priority REAL NOT NULL DEFAULT 0.0,
    scheduled_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    last_error TEXT,
    claimed_at INTEGER,
    kind TEXT NOT NULL DEFAULT 'page' CHECK(kind IN ('page','sitemap'))
);
CREATE INDEX IF NOT EXISTS crawl_queue_due_idx ON crawl_queue(scheduled_at, priority DESC);
CREATE TABLE IF NOT EXISTS sitemap_registry (
    url TEXT PRIMARY KEY,
    discovered_at INTEGER NOT NULL,
    next_refresh_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS robots (
    origin TEXT PRIMARY KEY,
    body BLOB NOT NULL,
    fetched_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
    source_url TEXT NOT NULL,
    target_url TEXT NOT NULL,
    anchor_text TEXT NOT NULL DEFAULT '',
    observed_at INTEGER NOT NULL,
    PRIMARY KEY(source_url, target_url)
);
CREATE INDEX IF NOT EXISTS links_target_idx ON links(target_url);
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY,
    page_url TEXT NOT NULL,
    media_url TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK(media_type IN ('image','video')),
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    duration_seconds REAL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    indexed_at INTEGER,
    UNIQUE(page_url, media_url, media_type)
);
CREATE INDEX IF NOT EXISTS media_type_id_idx ON media(media_type, id);
CREATE INDEX IF NOT EXISTS media_page_idx ON media(page_url);
CREATE INDEX IF NOT EXISTS media_pending_idx ON media(indexed_at, id) WHERE indexed_at IS NULL;
CREATE TABLE IF NOT EXISTS engine_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    desired_running INTEGER NOT NULL DEFAULT 0 CHECK(desired_running IN (0,1)),
    updated_at INTEGER NOT NULL
);
INSERT OR IGNORE INTO engine_state(id, desired_running, updated_at) VALUES (1, 0, unixepoch());
INSERT OR IGNORE INTO system_meta(key, value) VALUES ('schema_version', '1');
"#;

#[derive(Clone, Debug)]
pub struct PageRecord {
    pub url: String,
    pub host: String,
    pub canonical_url: Option<String>,
    pub title: String,
    pub description: String,
    pub body: String,
    pub language: String,
    pub content_hash: String,
    pub published_at: Option<i64>,
    pub fetched_at: i64,
    pub http_status: u16,
}

#[derive(Clone, Debug)]
pub struct PendingPage {
    pub url: String,
    pub host: String,
    pub title: String,
    pub description: String,
    pub body: String,
    pub published_at: Option<i64>,
    pub fetched_at: i64,
}

#[derive(Clone, Debug)]
pub struct PendingMedia {
    pub id: i64,
    pub page_url: String,
    pub page_host: String,
    pub media_url: String,
    pub media_type: String,
    pub title: String,
    pub description: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub active: bool,
}

#[derive(Clone, Debug)]
pub struct QueueItem {
    pub url: String,
    pub host: String,
    pub depth: u32,
    pub attempts: u32,
    pub kind: String,
}

#[derive(Clone, Debug)]
pub struct LinkRecord {
    pub url: String,
    pub anchor: String,
    pub host: String,
    pub depth: u32,
}

#[derive(Clone, Debug)]
pub struct MediaRecord {
    pub url: String,
    pub media_type: String,
    pub title: String,
    pub description: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
}

pub struct Storage {
    path: PathBuf,
    connection: Mutex<Connection>,
}

/// Apply only Paida2's own numbered schema changes. This never reads or imports
/// another application's files, databases, snapshots, or artifacts.
fn apply_schema_migrations(connection: &mut Connection) -> Result<()> {
    let current: String = connection.query_row(
        "SELECT value FROM system_meta WHERE key='schema_version'",
        [],
        |row| row.get(0),
    )?;
    let mut version = current
        .parse::<u32>()
        .context("invalid Paida2 schema version")?;

    if version < 2 {
        let tx = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let has_active: i64 = tx.query_row(
            "SELECT COUNT(*) FROM pragma_table_info('media') WHERE name='active'",
            [],
            |row| row.get(0),
        )?;
        if has_active == 0 {
            tx.execute_batch(
                "ALTER TABLE media ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1));"
            )?;
        }
        tx.execute(
            "UPDATE system_meta SET value='2' WHERE key='schema_version'",
            [],
        )?;
        tx.commit()?;
        version = 2;
    }

    anyhow::ensure!(
        version == 2,
        "database schema version {version} is newer than this binary"
    );
    Ok(())
}

impl Storage {
    pub fn open(data_dir: &Path) -> Result<Self> {
        std::fs::create_dir_all(data_dir)
            .with_context(|| format!("could not create data directory {}", data_dir.display()))?;
        let path = data_dir.join("paida.db");
        let mut connection = Connection::open(&path)
            .with_context(|| format!("could not open database {}", path.display()))?;
        connection.busy_timeout(Duration::from_secs(5))?;
        connection.pragma_update(None, "journal_mode", "WAL")?;
        connection.pragma_update(None, "synchronous", "FULL")?;
        connection.pragma_update(None, "foreign_keys", "ON")?;
        connection.pragma_update(None, "temp_store", "MEMORY")?;
        connection.execute_batch(SCHEMA)?;
        apply_schema_migrations(&mut connection)?;
        Ok(Self {
            path,
            connection: Mutex::new(connection),
        })
    }

    fn conn(&self) -> Result<MutexGuard<'_, Connection>> {
        self.connection
            .lock()
            .map_err(|_| anyhow::anyhow!("database mutex poisoned"))
    }

    pub fn database_path(&self) -> &Path {
        &self.path
    }

    pub fn save_page(&self, page: &PageRecord) -> Result<()> {
        let conn = self.conn()?;
        let tx = conn.unchecked_transaction()?;
        tx.execute(
            r#"INSERT INTO pages(
                url, host, canonical_url, title, description, body, language,
                content_hash, published_at, fetched_at, http_status, created_at, updated_at
            ) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?10,?10)
            ON CONFLICT(url) DO UPDATE SET
                host=excluded.host,
                canonical_url=excluded.canonical_url,
                title=excluded.title,
                description=excluded.description,
                body=excluded.body,
                language=excluded.language,
                content_hash=excluded.content_hash,
                published_at=excluded.published_at,
                fetched_at=excluded.fetched_at,
                http_status=excluded.http_status,
                indexed_at=CASE
                    WHEN pages.content_hash <> excluded.content_hash
                      OR pages.title <> excluded.title
                      OR pages.description <> excluded.description
                    THEN NULL ELSE pages.indexed_at END,
                updated_at=excluded.updated_at"#,
            params![
                page.url,
                page.host,
                page.canonical_url,
                page.title,
                page.description,
                page.body,
                page.language,
                page.content_hash,
                page.published_at,
                page.fetched_at,
                page.http_status
            ],
        )?;
        tx.execute(
            "INSERT INTO hosts(host, first_seen, last_seen) VALUES (?1,?2,?2)
             ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen",
            params![page.host, page.fetched_at],
        )?;
        tx.commit()?;
        Ok(())
    }

    pub fn pending_pages(&self, limit: usize) -> Result<Vec<PendingPage>> {
        let conn = self.conn()?;
        let mut stmt = conn.prepare(
            "SELECT url, host, title, description, body, published_at, fetched_at
             FROM pages WHERE indexed_at IS NULL ORDER BY id LIMIT ?1",
        )?;
        let rows = stmt.query_map([limit.min(10_000) as i64], |row| {
            Ok(PendingPage {
                url: row.get(0)?,
                host: row.get(1)?,
                title: row.get(2)?,
                description: row.get(3)?,
                body: row.get(4)?,
                published_at: row.get(5)?,
                fetched_at: row.get(6)?,
            })
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()
            .context("could not read pending index documents")
    }

    pub fn mark_indexed(&self, urls: &[String], indexed_at: i64) -> Result<()> {
        if urls.is_empty() {
            return Ok(());
        }
        let mut conn = self.conn()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        {
            let mut stmt = tx.prepare("UPDATE pages SET indexed_at=?1 WHERE url=?2")?;
            for url in urls {
                stmt.execute(params![indexed_at, url])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    pub fn pending_media(&self, limit: usize) -> Result<Vec<PendingMedia>> {
        let conn = self.conn()?;
        let mut stmt = conn.prepare(
            "SELECT media.id,media.page_url,pages.host,media.media_url,media.media_type,
                    media.title,media.description,media.width,media.height,media.active
             FROM media JOIN pages ON pages.url=media.page_url
             WHERE media.indexed_at IS NULL ORDER BY media.id LIMIT ?1",
        )?;
        let rows = stmt.query_map([limit.min(10_000) as i64], |row| {
            Ok(PendingMedia {
                id: row.get(0)?,
                page_url: row.get(1)?,
                page_host: row.get(2)?,
                media_url: row.get(3)?,
                media_type: row.get(4)?,
                title: row.get(5)?,
                description: row.get(6)?,
                width: row
                    .get::<_, Option<i64>>(7)?
                    .and_then(|v| u32::try_from(v).ok()),
                height: row
                    .get::<_, Option<i64>>(8)?
                    .and_then(|v| u32::try_from(v).ok()),
                active: row.get::<_, i64>(9)? != 0,
            })
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()
            .context("could not read pending media index documents")
    }

    pub fn mark_media_indexed(&self, ids: &[i64], indexed_at: i64) -> Result<()> {
        if ids.is_empty() {
            return Ok(());
        }
        let mut conn = self.conn()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        {
            let mut stmt = tx.prepare("UPDATE media SET indexed_at=?1 WHERE id=?2")?;
            for id in ids {
                stmt.execute(params![indexed_at, id])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    pub fn enqueue(
        &self,
        url: &str,
        host: &str,
        depth: u32,
        priority: f64,
        scheduled_at: i64,
    ) -> Result<bool> {
        let conn = self.conn()?;
        let changed = conn.execute(
            "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at)
             VALUES (?1,?2,?3,?4,?5) ON CONFLICT(url) DO NOTHING",
            params![url, host, depth, priority, scheduled_at],
        )?;
        Ok(changed == 1)
    }

    pub fn enqueue_sitemap(&self, url: &str, host: &str, now: i64) -> Result<bool> {
        let mut conn = self.conn()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        tx.execute(
            "INSERT OR IGNORE INTO sitemap_registry(url, discovered_at, next_refresh_at)
             VALUES (?1, ?2, 0)",
            params![url, now],
        )?;
        let scheduled = tx.execute(
            "UPDATE sitemap_registry SET next_refresh_at=?2 WHERE url=?1 AND next_refresh_at<=?3",
            params![url, now.saturating_add(86_400), now],
        )?;
        if scheduled > 0 {
            tx.execute(
                "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at,kind)
                 VALUES (?1,?2,0,0.5,?3,'sitemap')
                 ON CONFLICT(url) DO NOTHING",
                params![url, host, now],
            )?;
        }
        tx.commit()?;
        Ok(scheduled > 0)
    }

    pub fn claim_due(&self, now: i64, limit: usize) -> Result<Vec<QueueItem>> {
        let mut conn = self.conn()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let items = {
            let mut stmt = tx.prepare(
                "SELECT url,host,depth,attempts,kind FROM crawl_queue
                 WHERE scheduled_at <= ?1
                   AND (claimed_at IS NULL OR claimed_at <= ?2)
                 ORDER BY priority DESC, scheduled_at ASC LIMIT ?3",
            )?;
            // Claims are leases. A killed or restarted worker cannot strand a URL forever.
            let rows = stmt.query_map(
                params![now, now.saturating_sub(60), limit.min(1000) as i64],
                |row| {
                    Ok(QueueItem {
                        url: row.get(0)?,
                        host: row.get(1)?,
                        depth: row.get(2)?,
                        attempts: row.get(3)?,
                        kind: row.get(4)?,
                    })
                },
            )?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        {
            let mut stmt = tx.prepare("UPDATE crawl_queue SET claimed_at=?1 WHERE url=?2")?;
            for item in &items {
                stmt.execute(params![now, item.url])?;
            }
        }
        tx.commit()?;
        Ok(items)
    }

    pub fn finish_queue_item(&self, url: &str) -> Result<()> {
        self.conn()?
            .execute("DELETE FROM crawl_queue WHERE url=?1", [url])?;
        Ok(())
    }

    pub fn retry_queue_item(&self, url: &str, next_at: i64, error: &str) -> Result<()> {
        self.conn()?.execute(
            "UPDATE crawl_queue SET attempts=attempts+1, scheduled_at=?2, claimed_at=NULL, last_error=?3 WHERE url=?1",
            params![url, next_at, error.chars().take(500).collect::<String>()],
        )?;
        Ok(())
    }

    pub fn save_robots(
        &self,
        origin: &str,
        body: &[u8],
        fetched_at: i64,
        expires_at: i64,
    ) -> Result<()> {
        self.conn()?.execute(
            "INSERT INTO robots(origin,body,fetched_at,expires_at) VALUES (?1,?2,?3,?4)
             ON CONFLICT(origin) DO UPDATE SET body=excluded.body,fetched_at=excluded.fetched_at,expires_at=excluded.expires_at",
            params![origin, body, fetched_at, expires_at],
        )?;
        Ok(())
    }

    pub fn robots(&self, origin: &str, now: i64) -> Result<Option<Vec<u8>>> {
        self.conn()?
            .query_row(
                "SELECT body FROM robots WHERE origin=?1 AND expires_at>?2",
                params![origin, now],
                |row| row.get(0),
            )
            .optional()
            .context("could not read cached robots rules")
    }

    pub fn save_edges(
        &self,
        source_url: &str,
        links: &[LinkRecord],
        media: &[MediaRecord],
        observed_at: i64,
    ) -> Result<()> {
        let mut conn = self.conn()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        {
            let mut link_stmt = tx.prepare(
                "INSERT INTO links(source_url,target_url,anchor_text,observed_at) VALUES (?1,?2,?3,?4)
                 ON CONFLICT(source_url,target_url) DO UPDATE SET anchor_text=excluded.anchor_text,observed_at=excluded.observed_at"
            )?;
            let mut host_stmt = tx.prepare(
                "INSERT INTO hosts(host,first_seen,last_seen) VALUES (?1,?2,?2)
                 ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen",
            )?;
            let mut queue_stmt = tx.prepare(
                "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at) VALUES (?1,?2,?3,0.0,?4)
                 ON CONFLICT(url) DO NOTHING"
            )?;
            for link in links {
                link_stmt.execute(params![source_url, link.url, link.anchor, observed_at])?;
                host_stmt.execute(params![link.host, observed_at])?;
                queue_stmt.execute(params![link.url, link.host, link.depth, observed_at])?;
            }
        }
        {
            // Recrawls may remove media. Tombstones are indexed as deletes so stale results vanish.
            tx.execute(
                "UPDATE media SET active=0,indexed_at=NULL WHERE page_url=?1",
                [source_url],
            )?;
            let mut media_stmt = tx.prepare(
                "INSERT INTO media(page_url,media_url,media_type,title,description,width,height,first_seen,last_seen,active)
                 VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?8,1)
                 ON CONFLICT(page_url,media_url,media_type) DO UPDATE SET
                   title=excluded.title,description=excluded.description,width=excluded.width,
                   height=excluded.height,last_seen=excluded.last_seen,active=1,indexed_at=NULL"
            )?;
            for item in media {
                if item.media_type != "image" && item.media_type != "video" {
                    continue;
                }
                media_stmt.execute(params![
                    source_url,
                    item.url,
                    item.media_type,
                    item.title,
                    item.description,
                    item.width,
                    item.height,
                    observed_at
                ])?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    pub fn stats(&self) -> Result<StorageStats> {
        let conn = self.conn()?;
        let pages: i64 = conn.query_row("SELECT COUNT(*) FROM pages", [], |r| r.get(0))?;
        let hosts: i64 = conn.query_row("SELECT COUNT(*) FROM hosts", [], |r| r.get(0))?;
        let queued: i64 = conn.query_row("SELECT COUNT(*) FROM crawl_queue", [], |r| r.get(0))?;
        let pending_index: i64 = conn.query_row(
            "SELECT COUNT(*) FROM pages WHERE indexed_at IS NULL",
            [],
            |r| r.get(0),
        )?;
        let media: i64 = conn.query_row("SELECT COUNT(*) FROM media WHERE active=1", [], |r| {
            r.get(0)
        })?;
        let pending_media: i64 = conn.query_row(
            "SELECT COUNT(*) FROM media WHERE indexed_at IS NULL",
            [],
            |r| r.get(0),
        )?;
        Ok(StorageStats {
            pages,
            hosts,
            queued,
            pending_index,
            media,
            pending_media,
        })
    }

    pub fn desired_running(&self) -> Result<bool> {
        self.conn()?
            .query_row(
                "SELECT desired_running FROM engine_state WHERE id=1",
                [],
                |r| r.get::<_, i64>(0),
            )
            .map(|v| v != 0)
            .context("could not read engine state")
    }

    pub fn set_desired_running(&self, running: bool, now: i64) -> Result<()> {
        self.conn()?.execute(
            "UPDATE engine_state SET desired_running=?1,updated_at=?2 WHERE id=1",
            params![if running { 1_i64 } else { 0_i64 }, now],
        )?;
        Ok(())
    }

    /// The Tantivy index is a rebuildable projection of the durable database.
    /// When it is missing, make every stored page and media row eligible for re-indexing.
    pub fn reset_index_state(&self) -> Result<()> {
        let mut connection = self.conn()?;
        let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        transaction.execute("UPDATE pages SET indexed_at=NULL", [])?;
        transaction.execute("UPDATE media SET indexed_at=NULL", [])?;
        transaction.commit()?;
        Ok(())
    }

    pub fn ping(&self) -> Result<()> {
        let connection = self.conn()?;
        let value: i64 = connection.query_row("SELECT 1", [], |row| row.get(0))?;
        anyhow::ensure!(value == 1, "database ping returned an unexpected value");
        Ok(())
    }

    pub fn integrity_check(&self) -> Result<()> {
        let conn = self.conn()?;
        let result: String = conn.query_row("PRAGMA integrity_check", [], |row| row.get(0))?;
        if result != "ok" {
            bail!("SQLite integrity_check failed: {result}");
        }
        Ok(())
    }

    pub fn backup_to(&self, destination: &Path) -> Result<()> {
        if destination.exists() {
            bail!(
                "backup destination already exists: {}",
                destination.display()
            );
        }
        if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(parent)?;
        }
        let partial = destination.with_extension(format!(
            "{}partial",
            destination
                .extension()
                .and_then(|v| v.to_str())
                .map(|v| format!("{v}."))
                .unwrap_or_default()
        ));
        if partial.exists() {
            bail!(
                "partial backup already exists; inspect it before removing: {}",
                partial.display()
            );
        }
        let partial_text = partial.to_str().context("backup path is not valid UTF-8")?;
        self.conn()?.execute("VACUUM INTO ?1", [partial_text])?;

        let backup = Connection::open(&partial)?;
        let result: String = backup.query_row("PRAGMA integrity_check", [], |row| row.get(0))?;
        if result != "ok" {
            drop(backup);
            let _ = std::fs::remove_file(&partial);
            bail!("new backup failed integrity_check: {result}");
        }
        drop(backup);
        std::fs::File::open(&partial)?.sync_all()?;
        // Never replace a known-good backup. The final rename occurs only after validation.
        if destination.exists() {
            bail!(
                "backup destination appeared during backup: {}",
                destination.display()
            );
        }
        std::fs::rename(&partial, destination)?;
        if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::File::open(parent)?.sync_all()?;
        }
        Ok(())
    }

    pub fn restore_new(source: &Path, data_dir: &Path) -> Result<()> {
        let source_db = Connection::open_with_flags(
            source,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        let result: String = source_db.query_row("PRAGMA integrity_check", [], |row| row.get(0))?;
        if result != "ok" {
            bail!("backup integrity_check failed: {result}");
        }
        let tables: i64 = source_db.query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='system_meta'",
            [],
            |row| row.get(0),
        )?;
        if tables != 1 {
            bail!("source is not a Paida2 database backup");
        }
        std::fs::create_dir_all(data_dir)?;
        let target = data_dir.join("paida.db");
        if target.exists() {
            bail!("restore target already exists: {}", target.display());
        }
        let partial = data_dir.join("paida.db.restore.partial");
        let mut partial_file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&partial)
            .with_context(|| {
                format!(
                    "restore staging path already exists or cannot be created: {}",
                    partial.display()
                )
            })?;
        let mut source_file = std::fs::File::open(source)?;
        std::io::copy(&mut source_file, &mut partial_file)?;
        partial_file.sync_all()?;
        drop(partial_file);
        let verify = Connection::open(&partial)?;
        // A database-only backup deliberately excludes the derived search index.
        // Clear its cursors so both text and media documents are rebuilt on first start.
        verify.execute("UPDATE pages SET indexed_at=NULL", [])?;
        verify.execute("UPDATE media SET indexed_at=NULL", [])?;
        let result: String = verify.query_row("PRAGMA integrity_check", [], |row| row.get(0))?;
        if result != "ok" {
            drop(verify);
            let _ = std::fs::remove_file(&partial);
            bail!("copied restore failed integrity_check: {result}");
        }
        drop(verify);
        drop(source_db);
        std::fs::rename(partial, target)?;
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct StorageStats {
    pub pages: i64,
    pub hosts: i64,
    pub queued: i64,
    pub pending_index: i64,
    pub media: i64,
    pub pending_media: i64,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn storage() -> (tempfile::TempDir, Storage) {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        (dir, storage)
    }

    fn page(url: &str, body: &str, fetched_at: i64) -> PageRecord {
        PageRecord {
            url: url.into(),
            host: "example.test".into(),
            canonical_url: None,
            title: "عنوان آزمایشی".into(),
            description: String::new(),
            body: body.into(),
            language: "fa".into(),
            content_hash: format!("hash-{body}"),
            published_at: None,
            fetched_at,
            http_status: 200,
        }
    }

    #[test]
    fn applies_numbered_paida2_schema_migrations() {
        let (_dir, db) = storage();
        let version: String = db
            .conn()
            .unwrap()
            .query_row(
                "SELECT value FROM system_meta WHERE key='schema_version'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(version, "2");
        let has_active: i64 = db
            .conn()
            .unwrap()
            .query_row(
                "SELECT COUNT(*) FROM pragma_table_info('media') WHERE name='active'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(has_active, 1);
    }

    #[test]
    fn creates_a_fresh_empty_database() {
        let (_dir, db) = storage();
        let stats = db.stats().unwrap();
        assert_eq!(stats.pages, 0);
        assert_eq!(stats.hosts, 0);
        assert_eq!(stats.queued, 0);
        db.integrity_check().unwrap();
    }

    #[test]
    fn updates_existing_page_and_marks_changed_content_pending() {
        let (_dir, db) = storage();
        db.save_page(&page("https://example.test/a", "first", 10))
            .unwrap();
        db.mark_indexed(&["https://example.test/a".into()], 11)
            .unwrap();
        db.save_page(&page("https://example.test/a", "second", 12))
            .unwrap();
        assert_eq!(db.stats().unwrap().pending_index, 1);
    }

    #[test]
    fn queue_claim_is_atomic_and_retryable() {
        let (_dir, db) = storage();
        assert!(
            db.enqueue("https://example.test/", "example.test", 0, 1.0, 5)
                .unwrap()
        );
        assert!(
            !db.enqueue("https://example.test/", "example.test", 0, 1.0, 5)
                .unwrap()
        );
        assert_eq!(db.claim_due(5, 10).unwrap().len(), 1);
        assert!(db.claim_due(5, 10).unwrap().is_empty());
        db.retry_queue_item("https://example.test/", 20, "temporary")
            .unwrap();
        assert_eq!(db.claim_due(20, 10).unwrap().len(), 1);
    }

    #[test]
    fn queue_claim_gives_each_host_one_slot_per_batch() {
        let (_dir, db) = storage();
        db.enqueue("https://a.example/1", "a.example", 0, 10.0, 5)
            .unwrap();
        db.enqueue("https://a.example/2", "a.example", 0, 9.0, 5)
            .unwrap();
        db.enqueue("https://b.example/1", "b.example", 0, 1.0, 5)
            .unwrap();

        let first = db.claim_due(5, 10).unwrap();
        assert_eq!(first.len(), 2);
        let mut hosts = first
            .iter()
            .map(|item| item.host.clone())
            .collect::<Vec<_>>();
        hosts.sort();
        assert_eq!(hosts, vec!["a.example".to_owned(), "b.example".to_owned()]);

        let second = db.claim_due(5, 10).unwrap();
        assert_eq!(second.len(), 1);
        assert_eq!(second[0].host, "a.example");
    }

    #[test]
    fn backup_and_restore_validate_database_and_never_overwrite() {
        let (dir, db) = storage();
        db.save_page(&page("https://example.test/a", "synthetic", 10))
            .unwrap();
        db.save_edges(
            "https://example.test/a",
            &[],
            &[MediaRecord {
                url: "https://cdn.example.test/photo.jpg".into(),
                media_type: "image".into(),
                title: "تصویر آزمایشی".into(),
                description: String::new(),
                width: Some(640),
                height: Some(480),
            }],
            10,
        )
        .unwrap();
        db.mark_indexed(&["https://example.test/a".into()], 11)
            .unwrap();
        db.mark_media_indexed(&[1], 11).unwrap();
        assert_eq!(db.stats().unwrap().pending_index, 0);
        assert_eq!(db.stats().unwrap().pending_media, 0);

        let backup = dir.path().join("backup.db");
        db.backup_to(&backup).unwrap();
        let restore_dir = dir.path().join("restored");
        Storage::restore_new(&backup, &restore_dir).unwrap();
        let restored = Storage::open(&restore_dir).unwrap();
        assert_eq!(restored.stats().unwrap().pages, 1);
        assert_eq!(restored.stats().unwrap().pending_index, 1);
        assert_eq!(restored.stats().unwrap().pending_media, 1);
        assert!(Storage::restore_new(&backup, &restore_dir).is_err());
    }
}
