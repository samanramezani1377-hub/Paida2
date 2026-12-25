use std::{
    path::Path,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use tokio::time;
use tracing::{error, info};

use crate::{
    admin::EngineControl,
    index::{SearchHit, SearchIndex},
    storage::{Storage, StorageStats},
};

pub struct Engine {
    pub storage: Arc<Storage>,
    pub index: Arc<SearchIndex>,
    pub control: Arc<EngineControl>,
}

impl Engine {
    pub fn open(data_dir: &Path, index_memory_bytes: usize) -> Result<Self> {
        let storage = Arc::new(Storage::open(data_dir)?);
        let index = Arc::new(SearchIndex::open(
            &data_dir.join("index"),
            index_memory_bytes,
        )?);
        let control = Arc::new(EngineControl::default());
        Ok(Self {
            storage,
            index,
            control,
        })
    }

    pub fn search(&self, query: &str, limit: usize) -> Result<Vec<SearchHit>> {
        self.index.search(query, limit)
    }

    pub fn stats(&self) -> Result<StorageStats> {
        self.storage.stats()
    }

    pub fn sync_index(&self, limit: usize) -> Result<usize> {
        self.index.index_pending(&self.storage, limit, unix_now())
    }

    pub async fn run_index_maintenance(self: Arc<Self>, batch_size: usize) {
        self.control.set_running(true);
        let mut interval = time::interval(Duration::from_secs(2));
        loop {
            interval.tick().await;
            if !self.control.is_running() {
                break;
            }
            let engine = Arc::clone(&self);
            match tokio::task::spawn_blocking(move || engine.sync_index(batch_size)).await {
                Ok(Ok(count)) if count > 0 => info!(indexed = count, "indexed pending pages"),
                Ok(Ok(_)) => {}
                Ok(Err(err)) => error!(error = %err, "index maintenance failed"),
                Err(err) => error!(error = %err, "index maintenance task failed"),
            }
        }
        self.control.set_running(false);
    }

    pub fn stop(&self) {
        self.control.set_running(false);
    }
}

pub fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}
