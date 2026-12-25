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
    crawl::{self, FetchLimits, Fetcher},
    index::{SearchHit, SearchIndex},
    storage::{Storage, StorageStats},
};

pub struct Engine {
    data_dir: PathBuf,
    pub storage: Arc<Storage>,
    pub index: Arc<SearchIndex>,
    pub control: Arc<EngineControl>,
    fetcher: Fetcher,
}

impl Engine {
    pub fn open(
        data_dir: &Path,
        index_memory_bytes: usize,
        fetch_limits: FetchLimits,
    ) -> Result<Self> {
        std::fs::create_dir_all(data_dir)?;
        let storage = Arc::new(Storage::open(data_dir)?);
        let index_path = data_dir.join("index");
        // The database is authoritative. If the derived index is absent after
        // restore or disk loss, schedule every stored document for a fresh index.
        if !index_path.join("meta.json").exists() {
            storage.reset_index_state()?;
        }
        let index = Arc::new(SearchIndex::open(&index_path, index_memory_bytes)?);
        let control = Arc::new(EngineControl::default());
        control.set_running(storage.desired_running()?);
        Ok(Self {
            data_dir: data_dir.to_path_buf(),
            storage,
            index,
            control,
            fetcher: Fetcher::new(fetch_limits),
        })
    }

    pub fn search(&self, query: &str, offset: usize, limit: usize) -> Result<Vec<SearchHit>> {
        self.index.search(query, offset, limit)
    }

    pub fn stats(&self) -> Result<StorageStats> {
        self.storage.stats()
    }

    pub fn sync_index(&self, limit: usize) -> Result<usize> {
        self.index.index_pending(&self.storage, limit, unix_now())
    }

    pub fn start_crawling(&self) -> Result<()> {
        self.storage.set_desired_running(true, unix_now())?;
        self.control.set_running(true);
        Ok(())
    }

    pub fn stop_crawling(&self) -> Result<()> {
        self.storage.set_desired_running(false, unix_now())?;
        self.control.set_running(false);
        Ok(())
    }

    pub fn admin_authorized(&self, token: &str) -> bool {
        verify_token(&self.data_dir, token)
    }

    /// The indexer always runs, including while crawling is paused.
    pub async fn run_index_maintenance(self: Arc<Self>, batch_size: usize) {
        let mut interval = time::interval(Duration::from_secs(2));
        loop {
            interval.tick().await;
            let engine = Arc::clone(&self);
            match tokio::task::spawn_blocking(move || engine.sync_index(batch_size)).await {
                Ok(Ok(count)) if count > 0 => info!(indexed = count, "indexed pending pages"),
                Ok(Ok(_)) => {}
                Ok(Err(err)) => error!(error = %err, "index maintenance failed"),
                Err(err) => error!(error = %err, "index maintenance task failed"),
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
        let destination = directory.join(format!("paida-{day}.db"));
        if !destination.exists() {
            // backup_to stages a .partial file and validates it before atomic publication.
            self.storage.backup_to(&destination)?;
        }

        // Retention cleanup is strictly after a successful, integrity-checked backup.
        let mut backups = std::fs::read_dir(&directory)?
            .filter_map(std::result::Result::ok)
            .filter_map(|entry| {
                let name = entry.file_name().to_string_lossy().into_owned();
                (name.starts_with("paida-") && name.ends_with(".db"))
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

    /// Keep a seven-day rolling set of verified backups of Paida2's own database.
    pub async fn run_backup_maintenance(self: Arc<Self>) {
        let mut interval = time::interval(Duration::from_secs(86_400));
        loop {
            interval.tick().await;
            let engine = Arc::clone(&self);
            match tokio::task::spawn_blocking(move || engine.create_daily_backup()).await {
                Ok(Ok(path)) => info!(backup = %path.display(), "daily backup verified"),
                Ok(Err(err)) => error!(error = %err, "daily backup failed; prior backups retained"),
                Err(err) => error!(error = %err, "daily backup task failed"),
            }
        }
    }

    /// Stop the in-memory worker during graceful process shutdown. The persisted desired state
    /// is deliberately left untouched so a service restart can resume the operator's choice.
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
