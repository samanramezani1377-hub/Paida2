use std::{
    fs,
    path::{Path, PathBuf},
    process::Command,
    sync::{
        Arc, Mutex as StdMutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::sync::Notify;

const MIB: u64 = 1024 * 1024;

#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct AdaptiveBudget {
    pub cpu_cores: usize,
    pub load_1m: Option<f64>,
    pub memory_available_bytes: Option<u64>,
    pub disk_available_bytes: Option<u64>,
    pub active_searches: usize,
    pub crawl_concurrency: usize,
    pub index_batch_size: usize,
}

pub struct ResourceGovernor {
    active_searches: Arc<AtomicUsize>,
    search_idle: Arc<Notify>,
    background_embedding_active: Arc<std::sync::atomic::AtomicBool>,
    cpu_cores: usize,
    data_dir: PathBuf,
    disk_cache: StdMutex<(Instant, bool, Option<u64>)>,
}

pub struct SearchLoadGuard {
    active_searches: Arc<AtomicUsize>,
    search_idle: Arc<Notify>,
}

/// Owns the single in-flight background embedding request. Dropping it wakes
/// waiting searches and lets the scheduler reconsider the next index batch.
pub struct BackgroundEmbeddingGuard {
    active: Arc<std::sync::atomic::AtomicBool>,
    changed: Arc<Notify>,
}

impl ResourceGovernor {
    pub fn new(data_dir: &Path) -> Self {
        Self {
            active_searches: Arc::new(AtomicUsize::new(0)),
            search_idle: Arc::new(Notify::new()),
            background_embedding_active: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            cpu_cores: std::thread::available_parallelism()
                .map(usize::from)
                .unwrap_or(2)
                .max(1),
            data_dir: data_dir.to_path_buf(),
            disk_cache: StdMutex::new((Instant::now(), false, None)),
        }
    }

    pub fn search_guard(self: &Arc<Self>) -> SearchLoadGuard {
        self.active_searches.fetch_add(1, Ordering::AcqRel);
        SearchLoadGuard {
            active_searches: Arc::clone(&self.active_searches),
            search_idle: Arc::clone(&self.search_idle),
        }
    }

    /// Acquire one background embedding slot. A slot covers exactly one TEI batch,
    /// so a newly arriving search waits for at most the batch already in flight.
    /// The active-search recheck closes the race with a request entering concurrently.
    pub async fn acquire_background_embedding(
        self: &Arc<Self>,
    ) -> BackgroundEmbeddingGuard {
        loop {
            let notified = self.search_idle.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();

            if self.active_searches.load(Ordering::Acquire) == 0
                && self
                    .background_embedding_active
                    .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                    .is_ok()
            {
                if self.active_searches.load(Ordering::Acquire) == 0 {
                    return BackgroundEmbeddingGuard {
                        active: Arc::clone(&self.background_embedding_active),
                        changed: Arc::clone(&self.search_idle),
                    };
                }

                self.background_embedding_active.store(false, Ordering::Release);
                self.search_idle.notify_waiters();
            }

            notified.await;
        }
    }

    /// Interactive embeddings only wait for the one batch already in flight;
    /// they never queue behind subsequent background batches.
    pub async fn wait_for_background_embedding_idle(&self) {
        loop {
            let notified = self.search_idle.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();

            if !self.background_embedding_active.load(Ordering::Acquire) {
                return;
            }

            notified.await;
        }
    }

    pub fn budget(&self) -> AdaptiveBudget {
        let active_searches = self.active_searches.load(Ordering::Relaxed);
        let memory_available_bytes = read_memory_available();
        let disk_available_bytes = self.disk_available();
        let load_1m = read_load_average();
        derive_budget(
            self.cpu_cores,
            load_1m,
            memory_available_bytes,
            disk_available_bytes,
            active_searches,
        )
    }

    fn disk_available(&self) -> Option<u64> {
        let mut cache = self.disk_cache.lock().ok()?;
        if !cache.1 || cache.0.elapsed() >= Duration::from_secs(10) {
            cache.2 = read_disk_available(&self.data_dir);
            cache.0 = Instant::now();
            cache.1 = true;
        }
        cache.2
    }
}

impl Drop for SearchLoadGuard {
    fn drop(&mut self) {
        if self.active_searches.fetch_sub(1, Ordering::AcqRel) == 1 {
            self.search_idle.notify_waiters();
        }
    }
}

impl Drop for BackgroundEmbeddingGuard {
    fn drop(&mut self) {
        self.active.store(false, Ordering::Release);
        self.changed.notify_waiters();
    }
}

fn read_memory_available() -> Option<u64> {
    let host_available = fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|contents| {
            contents.lines().find_map(|line| {
                let value = line.strip_prefix("MemAvailable:")?;
                value
                    .split_whitespace()
                    .next()?
                    .parse::<u64>()
                    .ok()
                    .map(|kib| kib.saturating_mul(1024))
            })
        });
    let container_available = read_cgroup_memory_available();

    match (host_available, container_available) {
        (Some(host), Some(container)) => Some(host.min(container)),
        (Some(host), None) => Some(host),
        (None, Some(container)) => Some(container),
        (None, None) => None,
    }
}

/// Read the memory budget visible to this process, not just the host's free RAM.
/// Docker/Kubernetes commonly expose cgroup v2; retain the v1 fallback for older hosts.
fn read_cgroup_memory_available() -> Option<u64> {
    if let (Ok(limit), Ok(current)) = (
        fs::read_to_string("/sys/fs/cgroup/memory.max"),
        fs::read_to_string("/sys/fs/cgroup/memory.current"),
    ) && let Some(available) = available_below_cgroup_limit(&limit, &current)
    {
        return Some(available);
    }

    let limit = fs::read_to_string("/sys/fs/cgroup/memory/memory.limit_in_bytes").ok()?;
    let current = fs::read_to_string("/sys/fs/cgroup/memory/memory.usage_in_bytes").ok()?;
    let limit = limit.trim().parse::<u64>().ok()?;
    // cgroup v1 uses a very large sentinel when no memory limit is configured.
    if limit >= (1_u64 << 60) {
        return None;
    }
    let current = current.trim().parse::<u64>().ok()?;
    Some(limit.saturating_sub(current))
}

fn available_below_cgroup_limit(limit: &str, current: &str) -> Option<u64> {
    let limit = limit.trim().parse::<u64>().ok()?;
    let current = current.trim().parse::<u64>().ok()?;
    Some(limit.saturating_sub(current))
}

fn read_load_average() -> Option<f64> {
    fs::read_to_string("/proc/loadavg")
        .ok()?
        .split_whitespace()
        .next()?
        .parse::<f64>()
        .ok()
}

fn read_disk_available(path: &Path) -> Option<u64> {
    let output = Command::new("df")
        .args(["-B1", "--output=avail"])
        .arg(path)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    String::from_utf8(output.stdout)
        .ok()?
        .lines()
        .nth(1)?
        .trim()
        .parse()
        .ok()
}

fn derive_budget(
    cpu_cores: usize,
    load_1m: Option<f64>,
    memory_available_bytes: Option<u64>,
    disk_available_bytes: Option<u64>,
    active_searches: usize,
) -> AdaptiveBudget {
    let cores = cpu_cores.max(1);
    let mut crawl = (cores.saturating_mul(4)).clamp(2, 64);
    let mut index_batch = (cores.saturating_mul(32)).clamp(32, 512);

    if let Some(available) = memory_available_bytes {
        let memory_workers = (available / (192 * MIB)).clamp(1, 64) as usize;
        let memory_batch = (available / (8 * MIB)).clamp(8, 512) as usize;
        crawl = crawl.min(memory_workers);
        index_batch = index_batch.min(memory_batch);
        if available < 384 * MIB {
            crawl = 1;
            index_batch = 8;
        }
    } else {
        crawl = crawl.min(cores.saturating_mul(2).max(1));
        index_batch = index_batch.min(cores.saturating_mul(16).max(16));
    }

    if let Some(load) = load_1m.filter(|value| value.is_finite() && *value >= 0.0) {
        if load >= cores as f64 * 1.5 {
            crawl = (crawl / 3).max(1);
            index_batch = (index_batch / 3).max(8);
        } else if load >= cores as f64 * 0.9 {
            crawl = (crawl / 2).max(1);
            index_batch = (index_batch / 2).max(8);
        }
    }

    if let Some(available) = disk_available_bytes {
        if available < 1024 * MIB {
            crawl = 1;
            index_batch = 8;
        } else if available < 5 * 1024 * MIB {
            crawl = (crawl / 2).max(1);
            index_batch = (index_batch / 2).max(8);
        }
    }

    match active_searches {
        1..=2 => {
            crawl = (crawl * 3 / 4).max(1);
            index_batch = (index_batch * 3 / 4).max(8);
        }
        3..=5 => {
            crawl = (crawl / 2).max(1);
            index_batch = (index_batch / 2).max(8);
        }
        6.. => {
            crawl = (crawl / 4).max(1);
            index_batch = (index_batch / 4).max(8);
        }
        _ => {}
    }

    AdaptiveBudget {
        cpu_cores: cores,
        load_1m,
        memory_available_bytes,
        disk_available_bytes,
        active_searches,
        crawl_concurrency: crawl.clamp(1, 64),
        index_batch_size: index_batch.clamp(8, 512),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn search_guard_tracks_active_requests_and_releases_on_drop() {
        let governor = Arc::new(ResourceGovernor::new(Path::new(".")));
        assert_eq!(governor.budget().active_searches, 0);
        {
            let _guard = governor.search_guard();
            assert_eq!(governor.budget().active_searches, 1);
            let _second_guard = governor.search_guard();
            assert_eq!(governor.budget().active_searches, 2);
        }
        assert_eq!(governor.budget().active_searches, 0);
    }

    #[tokio::test]
    async fn background_embedding_waits_for_search_and_yields_after_one_batch() {
        let governor = Arc::new(ResourceGovernor::new(Path::new(".")));
        let search = governor.search_guard();
        let waiter_governor = Arc::clone(&governor);
        let waiter = tokio::spawn(async move {
            waiter_governor.acquire_background_embedding().await
        });

        tokio::task::yield_now().await;
        assert!(!waiter.is_finished());
        drop(search);
        let background = tokio::time::timeout(Duration::from_millis(100), waiter)
            .await
            .expect("background embedding should start when searches finish")
            .expect("wait task should not panic");

        let search_governor = Arc::clone(&governor);
        let search_waiter = tokio::spawn(async move {
            search_governor.wait_for_background_embedding_idle().await;
        });
        tokio::task::yield_now().await;
        assert!(!search_waiter.is_finished());
        drop(background);
        tokio::time::timeout(Duration::from_millis(100), search_waiter)
            .await
            .expect("interactive embedding should wake after the in-flight batch")
            .expect("search task should not panic");
    }

    #[test]
    fn cgroup_memory_available_is_remaining_container_budget() {
        assert_eq!(
            available_below_cgroup_limit("1073741824", "805306368"),
            Some(268435456)
        );
        assert_eq!(
            available_below_cgroup_limit("1073741824", "2147483648"),
            Some(0)
        );
        assert_eq!(available_below_cgroup_limit("max", "1024"), None);
    }

    #[test]
    fn idle_resources_allow_parallel_background_work() {
        let budget = derive_budget(8, Some(0.5), Some(8 * 1024 * MIB), Some(20 * 1024 * MIB), 0);
        assert!(budget.crawl_concurrency >= 16);
        assert!(budget.index_batch_size >= 128);
    }

    #[test]
    fn search_pressure_reduces_background_work() {
        let idle = derive_budget(8, Some(0.2), Some(8 * 1024 * MIB), Some(20 * 1024 * MIB), 0);
        let busy = derive_budget(8, Some(0.2), Some(8 * 1024 * MIB), Some(20 * 1024 * MIB), 8);
        assert!(busy.crawl_concurrency < idle.crawl_concurrency);
        assert!(busy.index_batch_size < idle.index_batch_size);
        assert!(busy.crawl_concurrency >= 1);
    }

    #[test]
    fn low_memory_forces_a_small_safe_budget() {
        let budget = derive_budget(32, Some(0.1), Some(256 * MIB), Some(20 * 1024 * MIB), 0);
        assert_eq!(budget.crawl_concurrency, 1);
        assert_eq!(budget.index_batch_size, 8);
    }

    #[test]
    fn low_disk_space_reduces_background_work() {
        let roomy = derive_budget(8, Some(0.1), Some(8 * 1024 * MIB), Some(20 * 1024 * MIB), 0);
        let low = derive_budget(8, Some(0.1), Some(8 * 1024 * MIB), Some(512 * MIB), 0);
        assert_eq!(low.crawl_concurrency, 1);
        assert_eq!(low.index_batch_size, 8);
        assert!(low.crawl_concurrency < roomy.crawl_concurrency);
    }

    #[test]
    fn heavy_cpu_load_reduces_background_work() {
        let idle = derive_budget(4, Some(0.1), Some(4 * 1024 * MIB), Some(20 * 1024 * MIB), 0);
        let loaded = derive_budget(4, Some(8.0), Some(4 * 1024 * MIB), Some(20 * 1024 * MIB), 0);
        assert!(loaded.crawl_concurrency < idle.crawl_concurrency);
    }
}
