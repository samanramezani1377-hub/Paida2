use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use anyhow::Result;
use tokio::time;
use tracing::{error, info};

use crate::{
    admin::{EngineControl, token_digest, verify_token},
    answer::{
        AnswerPage, DirectAnswer, answer_candidate_texts, extract_direct_answer_scored,
        should_try_answer,
    },
    crawl::{self, FetchLimits, Fetcher},
    index::{SearchHit, SearchIndex},
    scheduler::{AdaptiveBudget, ResourceGovernor, SearchLoadGuard},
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
    governor: Arc<ResourceGovernor>,
    shutdown_requested: AtomicBool,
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
        let governor = Arc::new(ResourceGovernor::new(data_dir));
        let index =
            Arc::new(SearchIndex::open(vespa_url, embedding_url, Arc::clone(&governor)).await?);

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
            governor,
            shutdown_requested: AtomicBool::new(false),
        })
    }

    pub fn search_load_guard(&self) -> SearchLoadGuard {
        self.governor.search_guard()
    }

    pub fn adaptive_budget(&self) -> AdaptiveBudget {
        self.governor.budget()
    }

    pub async fn search(&self, query: &str, offset: usize, limit: usize) -> Result<Vec<SearchHit>> {
        self.index.search(query, offset, limit).await
    }

    /// Search ranking remains Vespa-owned. Fetch up to 20 candidates only on page one
    /// so Direct Answer can expand evidence without changing the visible result page.
    pub async fn search_with_answer(
        &self,
        query: &str,
        offset: usize,
        limit: usize,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let fetch_limit = if offset == 0 { limit.max(20) } else { limit };
        let mut hits = self.index.search(query, offset, fetch_limit).await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        hits.truncate(limit);
        Ok((hits, answer))
    }

    pub async fn search_with_answer_on_site(
        &self,
        query: &str,
        site: &str,
        offset: usize,
        limit: usize,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let fetch_limit = if offset == 0 { limit.max(20) } else { limit };
        let mut hits = self
            .index
            .search_on_site(query, site, offset, fetch_limit)
            .await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        hits.truncate(limit);
        Ok((hits, answer))
    }

    pub async fn search_news_with_answer_on_site(
        &self,
        query: &str,
        site: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let fetch_limit = if offset == 0 { limit.max(20) } else { limit };
        let mut hits = self
            .index
            .search_news_on_site(query, site, offset, fetch_limit, now)
            .await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        hits.truncate(limit);
        Ok((hits, answer))
    }

    pub async fn search_news_with_answer(
        &self,
        query: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<(Vec<SearchHit>, Option<DirectAnswer>)> {
        let fetch_limit = if offset == 0 { limit.max(20) } else { limit };
        let mut hits = self
            .index
            .search_news(query, offset, fetch_limit, now)
            .await?;
        let answer = if offset == 0 {
            self.answer_from_hits(query, &hits).await
        } else {
            None
        };
        hits.truncate(limit);
        Ok((hits, answer))
    }

    async fn answer_from_hits(&self, query: &str, hits: &[SearchHit]) -> Option<DirectAnswer> {
        answer_from_hits_with_index(&self.index, query, hits).await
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

    /// Linux host/process resource snapshot for the operational dashboard.
    /// Unsupported fields are null on non-Linux hosts rather than fabricated.
    pub fn resource_metrics(&self) -> serde_json::Value {
        let mut total_kib = None;
        let mut available_kib = None;
        if let Ok(contents) = std::fs::read_to_string("/proc/meminfo") {
            for line in contents.lines() {
                if let Some(value) = line.strip_prefix("MemTotal:") {
                    total_kib = value
                        .split_whitespace()
                        .next()
                        .and_then(|v| v.parse::<u64>().ok());
                } else if let Some(value) = line.strip_prefix("MemAvailable:") {
                    available_kib = value
                        .split_whitespace()
                        .next()
                        .and_then(|v| v.parse::<u64>().ok());
                }
            }
        }
        let process_rss_kib = std::fs::read_to_string("/proc/self/status")
            .ok()
            .and_then(|contents| {
                contents
                    .lines()
                    .find(|line| line.starts_with("VmRSS:"))
                    .map(str::to_owned)
            })
            .and_then(|line| {
                line.split_whitespace()
                    .nth(1)
                    .and_then(|v| v.parse::<u64>().ok())
            });
        let disk_usage = std::process::Command::new("df")
            .args(["-B1", "--output=size,used,avail"])
            .arg(&self.data_dir)
            .output()
            .ok()
            .filter(|output| output.status.success())
            .and_then(|output| String::from_utf8(output.stdout).ok())
            .and_then(|contents| contents.lines().nth(1).map(str::to_owned))
            .and_then(|line| {
                let values = line
                    .split_whitespace()
                    .take(3)
                    .map(str::parse::<u64>)
                    .collect::<std::result::Result<Vec<_>, _>>()
                    .ok()?;
                (values.len() == 3).then_some(values)
            });
        let load_average = std::fs::read_to_string("/proc/loadavg")
            .ok()
            .and_then(|contents| {
                let values = contents
                    .split_whitespace()
                    .take(3)
                    .map(str::parse::<f64>)
                    .collect::<std::result::Result<Vec<_>, _>>()
                    .ok()?;
                (values.len() == 3).then_some(values)
            });
        serde_json::json!({
            "memory_total_bytes": total_kib.map(|v| v.saturating_mul(1024)),
            "memory_available_bytes": available_kib.map(|v| v.saturating_mul(1024)),
            "process_rss_bytes": process_rss_kib.map(|v| v.saturating_mul(1024)),
            "disk_total_bytes": disk_usage.as_ref().map(|v| v[0]),
            "disk_used_bytes": disk_usage.as_ref().map(|v| v[1]),
            "disk_available_bytes": disk_usage.as_ref().map(|v| v[2]),
            "load_average_1_5_15": load_average,
            "platform": if cfg!(target_os = "linux") { "linux" } else { std::env::consts::OS }
        })
    }

    pub fn list_backups(&self) -> Vec<serde_json::Value> {
        let directory = self.data_dir.join("backup");
        let Ok(entries) = std::fs::read_dir(directory) else {
            return Vec::new();
        };
        let mut files = entries
            .filter_map(std::result::Result::ok)
            .filter_map(|entry| {
                let metadata = entry.metadata().ok()?;
                if !metadata.is_file() {
                    return None;
                }
                let name = entry.file_name().to_string_lossy().into_owned();
                if !name.starts_with("paida-")
                    || !name.ends_with(".dump")
                    || name.contains('/')
                    || name.contains("..")
                {
                    return None;
                }
                let modified_at = metadata
                    .modified()
                    .ok()
                    .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
                    .map(|duration| duration.as_secs())
                    .unwrap_or_default();
                Some((
                    modified_at,
                    serde_json::json!({
                        "name": name, "bytes": metadata.len(), "modified_at": modified_at
                    }),
                ))
            })
            .collect::<Vec<_>>();
        files.sort_by_key(|item| std::cmp::Reverse(item.0));
        files.into_iter().map(|(_, item)| item).collect()
    }

    fn backup_file_path(&self, name: &str) -> Result<PathBuf> {
        anyhow::ensure!(
            name.starts_with("paida-")
                && name.ends_with(".dump")
                && !name.contains('/')
                && !name.contains('\\')
                && !name.contains(".."),
            "invalid backup file name"
        );
        let path = self.data_dir.join("backup").join(name);
        anyhow::ensure!(path.is_file(), "backup file does not exist");
        Ok(path)
    }

    pub async fn open_backup(&self, name: &str) -> Result<tokio::fs::File> {
        let path = self.backup_file_path(name)?;
        Ok(tokio::fs::File::open(path).await?)
    }

    pub fn delete_backup(&self, name: &str) -> Result<()> {
        let backups = self.list_backups();
        anyhow::ensure!(
            backups.len() > 1,
            "refusing to delete the last available backup"
        );
        let path = self.backup_file_path(name)?;
        std::fs::remove_file(path)?;
        Ok(())
    }

    pub async fn create_backup(&self) -> Result<serde_json::Value> {
        let directory = self.data_dir.join("backup");
        std::fs::create_dir_all(&directory)?;
        let now = unix_now();
        let destination = directory.join(format!("paida-{now}.dump"));
        let storage = Arc::clone(&self.storage);
        let path = destination.clone();
        tokio::task::spawn_blocking(move || storage.backup_to(&path)).await??;
        let metadata = std::fs::metadata(&destination)?;
        let modified_at = metadata
            .modified()
            .ok()
            .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
            .map(|duration| duration.as_secs())
            .unwrap_or_default();
        Ok(serde_json::json!({
            "name": destination.file_name().and_then(|v| v.to_str()).unwrap_or_default(),
            "bytes": metadata.len(), "modified_at": modified_at
        }))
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

    pub async fn admin_actor(&self, token: &str) -> Result<String> {
        if verify_token(&self.data_dir, token) {
            return Ok("owner".to_owned());
        }
        let principal = self
            .storage
            .authenticate_admin_session(&token_digest(token), unix_now())
            .await?;
        Ok(principal
            .and_then(|value| {
                value
                    .get("username")
                    .and_then(serde_json::Value::as_str)
                    .map(str::to_owned)
            })
            .unwrap_or_else(|| "unknown".to_owned()))
    }

    pub async fn admin_role(&self, token: &str) -> Result<Option<String>> {
        if verify_token(&self.data_dir, token) {
            return Ok(Some("owner".to_owned()));
        }
        if token.len() < 32 || token.len() > 256 {
            return Ok(None);
        }
        let principal = self
            .storage
            .authenticate_admin_session(&token_digest(token), unix_now())
            .await?;
        Ok(principal.and_then(|value| {
            value
                .get("role")
                .and_then(serde_json::Value::as_str)
                .map(str::to_owned)
        }))
    }

    /// Continuously drain the PostgreSQL outbox. Batch size follows live resource pressure.
    pub async fn run_index_maintenance(self: Arc<Self>, _configured_batch_size: usize) {
        loop {
            if !self.control.is_running() {
                time::sleep(Duration::from_secs(1)).await;
                continue;
            }
            let budget = self.governor.budget();
            match self.sync_index(budget.index_batch_size).await {
                Ok(count) if count > 0 => {
                    info!(
                        indexed = count,
                        batch_size = budget.index_batch_size,
                        active_searches = budget.active_searches,
                        "adaptive index maintenance completed"
                    );
                    tokio::task::yield_now().await;
                }
                Ok(_) => time::sleep(Duration::from_millis(350)).await,
                Err(err) => {
                    error!(error = %err, "index maintenance failed; PostgreSQL outbox retained for retry");
                    let _ = self
                        .storage
                        .record_service_event("error", "indexer", &err.to_string(), unix_now())
                        .await;
                    time::sleep(Duration::from_secs(2)).await;
                }
            }
        }
    }

    /// Keep a dynamic worker pool inside the always-on service. Workers claim one
    /// queue item at a time; the shared host gate preserves robots crawl-delay across
    /// workers while the resource governor scales the pool up/down around search load.
    pub async fn run_crawler(self: Arc<Self>, _configured_batch_size: usize) {
        let throttle = Arc::new(tokio::sync::Mutex::new(HashMap::<String, Instant>::new()));
        let host_locks = Arc::new(tokio::sync::Mutex::new(HashMap::<
            String,
            Arc<tokio::sync::Mutex<()>>,
        >::new()));
        let mut workers = tokio::task::JoinSet::new();

        loop {
            if !self.control.is_running() || self.shutdown_requested.load(Ordering::Acquire) {
                if workers.is_empty() {
                    if self.shutdown_requested.load(Ordering::Acquire) {
                        break;
                    }
                    time::sleep(Duration::from_secs(1)).await;
                } else if let Ok(Some(joined)) =
                    time::timeout(Duration::from_millis(200), workers.join_next()).await
                {
                    match joined {
                        Ok(Ok(count)) if count > 0 => {
                            info!(completed = count, "crawl worker drained after stop request");
                        }
                        Ok(Err(err)) => {
                            error!(error = %err, "crawler worker failed while draining");
                        }
                        Err(err) => {
                            error!(error = %err, "crawler worker task failed while draining")
                        }
                        _ => {}
                    }
                }
                continue;
            }

            let budget = self.governor.budget();
            while workers.len() < budget.crawl_concurrency {
                let engine = Arc::clone(&self);
                let host_throttle = Arc::clone(&throttle);
                let worker_host_locks = Arc::clone(&host_locks);
                workers.spawn(async move {
                    crawl::crawl_batch(
                        &engine.storage,
                        &engine.fetcher,
                        1,
                        &host_throttle,
                        &worker_host_locks,
                    )
                    .await
                });
            }

            tokio::select! {
                joined = workers.join_next(), if !workers.is_empty() => {
                    match joined {
                        Some(Ok(Ok(count))) if count > 0 => {
                            info!(completed = count, active_workers = workers.len(), "adaptive crawl worker completed");
                        }
                        Some(Ok(Ok(_))) => time::sleep(Duration::from_millis(300)).await,
                        Some(Ok(Err(err))) => {
                            error!(error = %err, "crawler worker failed");
                            let _ = self.storage.record_service_event("error", "crawler", &err.to_string(), unix_now()).await;
                            time::sleep(Duration::from_secs(1)).await;
                        }
                        Some(Err(err)) => error!(error = %err, "crawler worker task failed"),
                        None => {}
                    }
                }
                _ = time::sleep(Duration::from_millis(200)) => {}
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
        self.shutdown_requested.store(true, Ordering::Release);
    }
}

/// Preserve Vespa order while preferring distinct domains. Exact URL and
/// normalized-body duplicates are removed before any passage embedding work.
/// Shared production Direct Answer path used by HTTP serving and offline evaluation.
/// Count the retrieved and answer-eligible material before semantic scoring.
pub fn answer_candidate_diagnostics(query: &str, hits: &[SearchHit]) -> (usize, usize) {
    let selected = select_answer_pages(hits);
    let pages = selected
        .iter()
        .map(|hit| AnswerPage {
            url: hit.url.clone(),
            title: hit.title.clone(),
            description: hit.description.clone(),
            body: hit.answer_body.clone(),
        })
        .collect::<Vec<_>>();
    let candidates = answer_candidate_texts(query, &pages);
    (selected.len(), candidates.len())
}

pub async fn answer_from_hits_with_index(
    index: &SearchIndex,
    query: &str,
    hits: &[SearchHit],
) -> Option<DirectAnswer> {
    if hits.is_empty() || !should_try_answer(query) {
        return None;
    }
    let selected = select_answer_pages(hits);
    let mut semantic = HashMap::<String, f32>::new();
    for count in [10usize, 20usize] {
        let pages = selected
            .iter()
            .take(count)
            .map(|h| AnswerPage {
                url: h.url.clone(),
                title: h.title.clone(),
                description: h.description.clone(),
                body: h.answer_body.clone(),
            })
            .collect::<Vec<_>>();
        if pages.is_empty() {
            return None;
        }
        let candidates = answer_candidate_texts(query, &pages);
        let fresh = candidates
            .iter()
            .filter(|text| !semantic.contains_key(*text))
            .cloned()
            .collect::<Vec<_>>();
        if !fresh.is_empty() {
            let scores = index.answer_semantic_scores(query, &fresh).await.ok()?;
            semantic.extend(fresh.into_iter().zip(scores));
        }
        if let Some(answer) = extract_direct_answer_scored(query, &pages, &semantic) {
            return Some(answer);
        }
    }
    None
}

fn select_answer_pages(hits: &[SearchHit]) -> Vec<SearchHit> {
    let mut seen_urls = HashSet::new();
    let mut seen_bodies = HashSet::new();
    let mut preferred = Vec::new();
    let mut deferred = Vec::new();
    let mut domain_counts = HashMap::<String, usize>::new();
    for hit in hits.iter().take(20) {
        let url = hit.url.trim().to_ascii_lowercase();
        if !seen_urls.insert(url) {
            continue;
        }
        let body_key = hit
            .answer_body
            .split_whitespace()
            .collect::<String>()
            .to_lowercase();
        if !body_key.is_empty() && !seen_bodies.insert(body_key) {
            continue;
        }
        let domain = hit
            .host
            .trim()
            .trim_start_matches("www.")
            .to_ascii_lowercase();
        let count = domain_counts.entry(domain).or_default();
        if *count < 2 {
            *count += 1;
            preferred.push(hit.clone());
        } else {
            deferred.push(hit.clone());
        }
    }
    preferred.extend(deferred);
    preferred.truncate(20);
    preferred
}

pub fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}
