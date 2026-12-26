use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use tokio::time;
use tracing::{error, info};

use crate::{
    admin::{EngineControl, verify_token},
    answer::{DirectAnswer, extract_direct_answer, should_try_answer},
    crawl::{self, FetchLimits, Fetcher},
    index::{SearchHit, SearchIndex},
    storage::{Storage, StorageStats},
};

#[derive(Clone, Debug, Default, serde::Serialize)]
pub struct BackupStatus {
    pub available: bool,
    pub count: usize,
    pub latest_file: Option<String>,
    pub latest_bytes: Option<u64>,
    pub latest_modified_at: Option<u64>,
}

pub struct Engine {
    data_dir: PathBuf,
    pub storage: Arc<Storage>,
    pub index: Arc<SearchIndex>,
    pub control: Arc<EngineControl>,
    fetcher: Fetcher,
}

impl Engine {
    pub async fn open(
        data_dir: &Path,
        database_url: &str,
        vespa_url: &str,
        embedding_url: &str,
        fetch_limits: FetchLimits,
    ) -> Result<Self> {
        std::fs::create_dir_all(data_dir)?;
        let storage = Arc::new(Storage::open(database_url).await?);
        storage.initialize_crawler_autostart(unix_now()).await?;
        let index = Arc::new(SearchIndex::open(vespa_url, embedding_url).await?);

        // A fresh or externally rebuilt Vespa cluster is only a projection. Replaying
        // PostgreSQL's indexed_at outbox is safe because document IDs and PUTs are idempotent.
        if index.needs_rebuild().await? {
            storage.reset_index_state().await?;
        }
        let control = Arc::new(EngineControl::default());
        control.set_running(storage.desired_running().await?);
        Ok(Self {
            data_dir: data_dir.to_path_buf(),
            storage,
            index,
            control,
            fetcher: Fetcher::new(fetch_limits),
        })
    }

    pub async fn search(&self, query: &str, offset: usize, limit: usize) -> Result<Vec<SearchHit>> {
        self.index.search(query, offset, limit).await
    }

    /// Keep regular search authoritative; attach an answer only on the first page.
    pub async fn search_with_answer(
        &self,
        query: &str,
        offset: usize,
        limit: usize,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let hits = self.index.search(query, offset, limit).await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        Ok((hits, answer))
    }

    pub async fn search_news_with_answer(
        &self,
        query: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let hits = self.index.search_news(query, offset, limit, now).await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        Ok((hits, answer))
    }

    async fn answer_from_hits(&self, query: &str, hits: &[SearchHit]) -> Option<DirectAnswer> {
        if hits.is_empty() || !should_try_answer(query) {
            return None;
        }
        let urls = hits
            .iter()
            .take(5)
            .map(|hit| hit.url.clone())
            .collect::<Vec<_>>();
        match tokio::time::timeout(Duration::from_millis(500), self.storage.answer_pages(&urls))
            .await
        {
            Ok(Ok(pages)) => extract_direct_answer(query, &pages),
            Ok(Err(error)) => {
                tracing::warn!(
                    error = %error,
                    "direct-answer lookup failed; preserving normal search results"
                );
                None
            }
            Err(_) => {
                tracing::warn!("direct-answer lookup timed out; preserving normal search results");
                None
            }
        }
    }

    pub async fn stats(&self) -> Result<StorageStats> {
        self.storage.stats().await
    }

    /// Report filesystem metadata for the rolling backups created and validated by Paida2.
    /// This is deliberately read-only; it does not restore, delete, or rewrite backup files.
    pub fn backup_status(&self) -> BackupStatus {
        let directory = self.data_dir.join("backup");
        let Ok(entries) = std::fs::read_dir(directory) else {
            return BackupStatus::default();
        };
        let mut backups = entries
            .filter_map(std::result::Result::ok)
            .filter_map(|entry| {
                let metadata = entry.metadata().ok()?;
                if !metadata.is_file() {
                    return None;
                }
                let name = entry.file_name().to_string_lossy().into_owned();
                if !name.starts_with("paida-") || !name.ends_with(".dump") {
                    return None;
                }
                let modified = metadata
                    .modified()
                    .ok()
                    .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
                    .map(|duration| duration.as_secs())
                    .unwrap_or_default();
                Some((modified, name, metadata.len()))
            })
            .collect::<Vec<_>>();
        backups.sort_by_key(|item| item.0);
        let Some((modified, name, bytes)) = backups.last().cloned() else {
            return BackupStatus::default();
        };
        BackupStatus {
            available: true,
            count: backups.len(),
            latest_file: Some(name),
            latest_bytes: Some(bytes),
            latest_modified_at: Some(modified),
        }
    }

    pub async fn sync_index(&self, limit: usize) -> Result<usize> {
        self.index
            .index_pending(&self.storage, limit, unix_now())
            .await
    }

    pub async fn start_crawling(&self) -> Result<()> {
        self.storage.set_desired_running(true, unix_now()).await?;
        self.control.set_running(true);
        Ok(())
    }

    pub async fn stop_crawling(&self) -> Result<()> {
        self.storage.set_desired_running(false, unix_now()).await?;
        self.control.set_running(false);
        Ok(())
    }

    pub fn admin_authorized(&self, token: &str) -> bool {
        verify_token(&self.data_dir, token)
    }

    /// The indexer is asynchronous and independent of the crawler's lifecycle.
    pub async fn run_index_maintenance(self: Arc<Self>, batch_size: usize) {
        let mut interval = time::interval(Duration::from_secs(2));
        loop {
            interval.tick().await;
            match self.sync_index(batch_size).await {
                Ok(count) if count > 0 => info!(indexed = count, "Vespa documents indexed"),
                Ok(_) => {}
                Err(err) => {
                    error!(error = %err, "index maintenance failed; PostgreSQL outbox retained for retry");
                    time::sleep(Duration::from_secs(2)).await;
                }
            }
        }
    }

    /// Crawl is a separate resource-controlled loop; it never owns the search index writer.
    pub async fn run_crawler(self: Arc<Self>, batch_size: usize) {
        let mut throttle = HashMap::<String, Instant>::new();
        loop {
            if !self.control.is_running() {
                time::sleep(Duration::from_secs(1)).await;
                continue;
            }

            match crawl::crawl_batch(&self.storage, &self.fetcher, batch_size, &mut throttle).await
            {
                Ok(0) => time::sleep(Duration::from_millis(500)).await,
                Ok(count) => info!(completed = count, "crawl batch completed"),
                Err(err) => {
                    error!(error = %err, "crawler batch failed");
                    time::sleep(Duration::from_secs(2)).await;
                }
            }
        }
    }

    fn create_daily_backup(&self) -> Result<std::path::PathBuf> {
        let directory = self.data_dir.join("backup");
        std::fs::create_dir_all(&directory)?;
        let day = unix_now().div_euclid(86_400);
        let destination = directory.join(format!("paida-{day}.dump"));
        if !destination.exists() {
            self.storage.backup_to(&destination)?;
        }

        // Retention cleanup is strictly after a successful pg_dump + pg_restore list validation.
        let mut backups = std::fs::read_dir(&directory)?
            .filter_map(std::result::Result::ok)
            .filter_map(|entry| {
                let name = entry.file_name().to_string_lossy().into_owned();
                (name.starts_with("paida-") && name.ends_with(".dump"))
                    .then_some((name, entry.path()))
            })
            .collect::<Vec<_>>();
        backups.sort_by(|left, right| left.0.cmp(&right.0));
        let remove_count = backups.len().saturating_sub(7);
        for (_, path) in backups.into_iter().take(remove_count) {
            std::fs::remove_file(path)?;
        }
        Ok(destination)
    }

    /// Keep a seven-day rolling set of verified backups of Paida2's PostgreSQL database.
    pub async fn run_backup_maintenance(self: Arc<Self>) {
        let mut interval = time::interval(Duration::from_secs(86_400));
        loop {
            interval.tick().await;
            let engine = Arc::clone(&self);
            match tokio::task::spawn_blocking(move || engine.create_daily_backup()).await {
                Ok(Ok(path)) => info!(backup = %path.display(), "daily PostgreSQL backup verified"),
                Ok(Err(err)) => error!(error = %err, "daily backup failed; prior backups retained"),
                Err(err) => error!(error = %err, "daily backup task failed"),
            }
        }
    }

    pub fn shutdown(&self) {
        self.control.set_running(false);
    }
}

pub fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}
