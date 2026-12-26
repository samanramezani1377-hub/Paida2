//! The one continuous operation: seeding, discovery, crawling, indexing, spam
//! scoring and the daily backup. It runs on its own thread and runtime, so it
//! does not share worker threads with search.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant, SystemTime};

use anyhow::{Context, Result};
use serde::Serialize;

use crate::fetch::Fetcher;
use crate::index::SearchIndex;
use crate::store::Store;
use crate::{backup, crawl, governor, media_index};

const SEEDS: &str = include_str!("../seeds/seeds.txt");
const SWITCH_FILE: &str = "engine.on";
const BACKUP_EVERY: Duration = Duration::from_secs(24 * 3600);
const BACKUP_RETRY: Duration = Duration::from_secs(3600);
const SITE_REFRESH_EVERY: Duration = Duration::from_secs(6 * 3600);
const SPAM_BUDGET: Duration = Duration::from_secs(60);

static STOP: LazyLock<Arc<AtomicBool>> = LazyLock::new(Arc::default);
static STATUS: LazyLock<Mutex<Status>> = LazyLock::new(Mutex::default);

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Status {
    pub enabled: bool,
    pub phase: &'static str,
    pub cycles: u64,
    pub urls_attempted: u64,
    pub urls_last_cycle: u64,
    pub last_cycle_secs: u64,
    pub index_changes: u64,
    pub known_urls: i64,
    pub pages: i64,
    pub spam_pending: i64,
    pub last_error: Option<String>,
    /// Unix time of the last complete backup.
    pub last_backup: Option<u64>,
    pub backup_error: Option<String>,
    /// Share of full speed the engine may use now; 0 means paused for search.
    pub speed_percent: u8,
    pub speed_reason: &'static str,
}

fn state() -> MutexGuard<'static, Status> {
    STATUS.lock().unwrap_or_else(PoisonError::into_inner)
}

fn phase(name: &'static str) {
    state().phase = name;
}

pub fn enabled(data: &Path) -> bool {
    data.join(SWITCH_FILE).exists()
}

/// The single switch. It is kept on disk, so a restart carries on by itself.
pub fn set_enabled(data: &Path, on: bool) -> Result<()> {
    let file = data.join(SWITCH_FILE);
    if on {
        std::fs::create_dir_all(data)?;
        std::fs::write(file, b"on\n")?;
        STOP.store(false, Ordering::Relaxed);
    } else {
        STOP.store(true, Ordering::Relaxed);
        if file.exists() {
            std::fs::remove_file(file)?;
        }
    }
    Ok(())
}

pub fn status(data: &Path) -> Status {
    let mut status = state().clone();
    status.enabled = enabled(data);
    status.speed_percent = governor::level();
    status.speed_reason = governor::reason();
    status.last_backup = backup::last_backup(&backup::default_dir(data))
        .and_then(|time| time.duration_since(SystemTime::UNIX_EPOCH).ok())
        .map(|age| age.as_secs());
    status
}

fn setting(name: &str, default: u64, min: u64, max: u64) -> u64 {
    std::env::var(name)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
        .clamp(min, max)
}

fn cores() -> usize {
    std::thread::available_parallelism().map_or(2, std::num::NonZeroUsize::get)
}

/// Starts the engine thread.
pub fn spawn(data: PathBuf, admin_db: PathBuf) -> Result<()> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads((cores() / 2).max(1))
        .thread_name("paida-engine")
        .enable_all()
        .on_thread_start(governor::lower_priority)
        .build()
        .context("engine runtime")?;
    governor::start(STOP.clone()).context("resource governor")?;
    std::thread::Builder::new()
        .name("paida-engine-main".into())
        .spawn(move || run(&runtime, &data, &admin_db))
        .context("engine thread")?;
    Ok(())
}

/// Memory of the loop between cycles.
#[derive(Default)]
struct Memory {
    seeded: bool,
    sites_refreshed: Option<Instant>,
    backup_failed: Option<Instant>,
}

fn run(runtime: &tokio::runtime::Runtime, data: &Path, admin_db: &Path) {
    governor::lower_priority();
    let mut memory = Memory::default();
    loop {
        backup_if_due(data, admin_db, &mut memory);
        if !enabled(data) {
            phase("stopped");
            std::thread::sleep(Duration::from_secs(2));
            continue;
        }
        let started = Instant::now();
        // A panic in one cycle must not end the engine.
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            cycle(runtime, data, &mut memory)
        }));
        let pause = match result {
            Ok(Ok(attempted)) => {
                let mut status = state();
                status.cycles += 1;
                status.urls_last_cycle = attempted;
                status.urls_attempted += attempted;
                status.last_cycle_secs = started.elapsed().as_secs();
                status.last_error = None;
                if attempted == 0 { 30 } else { 0 }
            }
            Ok(Err(error)) => {
                eprintln!("engine cycle failed: {error:#}");
                state().last_error = Some(format!("{error:#}"));
                30
            }
            Err(_) => {
                state().last_error = Some("engine cycle panicked".into());
                30
            }
        };
        wait(Duration::from_secs(pause));
    }
}

fn wait(time: Duration) {
    let end = Instant::now() + time;
    while Instant::now() < end && !STOP.load(Ordering::Relaxed) {
        std::thread::sleep(Duration::from_millis(500));
    }
}

fn backup_if_due(data: &Path, admin_db: &Path, memory: &mut Memory) {
    let dir = backup::default_dir(data);
    let fresh = backup::last_backup(&dir)
        .is_some_and(|time| time.elapsed().is_ok_and(|age| age < BACKUP_EVERY));
    let just_failed = memory
        .backup_failed
        .is_some_and(|time| time.elapsed() < BACKUP_RETRY);
    if fresh || just_failed || !data.join("paida.db").exists() {
        return;
    }
    phase("backup");
    governor::pause_point();
    match backup::backup(data, admin_db, &dir) {
        Ok(()) => {
            memory.backup_failed = None;
            state().backup_error = None;
        }
        Err(error) => {
            eprintln!("daily backup failed: {error:#}");
            memory.backup_failed = Some(Instant::now());
            state().backup_error = Some(format!("{error:#}"));
        }
    }
}

/// One round of the whole pipeline. Returns the number of URLs attempted.
fn cycle(runtime: &tokio::runtime::Runtime, data: &Path, memory: &mut Memory) -> Result<u64> {
    governor::pause_point();
    let store = Store::open(data)?;
    if !memory.seeded {
        phase("seeding");
        for line in SEEDS.lines() {
            if let Err(error) = crawl::add_trusted_seed(&store, line) {
                eprintln!("skipped seed {line}: {error}");
            }
        }
        memory.seeded = true;
    }
    phase("discovery");
    crawl::expand(&store, 100)?;

    phase("crawl");
    let concurrency = setting(
        "PAIDA_CRAWL_CONCURRENCY",
        (cores() as u64 * 48).min(384),
        1,
        1024,
    );
    let requests = setting("PAIDA_CRAWL_REQUESTS", (concurrency / 2).max(8), 1, 1024);
    let minutes = setting("PAIDA_CRAWL_MINUTES", 5, 1, 60);
    let options = crawl::Options {
        max_pages: 1_000_000,
        max_depth: setting("PAIDA_CRAWL_DEPTH", 2, 1, 4) as u32,
        concurrency: concurrency as usize,
        delay: Duration::from_millis(setting("PAIDA_CRAWL_DELAY_MS", 1000, 250, 30_000)),
        deadline: Some(Duration::from_secs(minutes * 60)),
        max_disk_bytes: Some(
            setting("PAIDA_MAX_DISK_GB", 100, 1, 100_000).saturating_mul(1_000_000_000),
        ),
        stop: Some(STOP.clone()),
    };
    let fetcher = Fetcher::new(false)?.limit_requests(requests as usize);
    let attempted = runtime.block_on(crawl::crawl(&store, &fetcher, &options))?;

    phase("index");
    let changed = SearchIndex::open_current(data, &store)?.update(&store)?;
    state().index_changes += changed as u64;

    phase("media");
    loop {
        governor::pause_point();
        let (images, videos) = media_index::process_pending(data)?;
        if (images == 0 && videos == 0) || STOP.load(Ordering::Relaxed) {
            break;
        }
    }

    phase("spam");
    let end = Instant::now() + SPAM_BUDGET;
    while Instant::now() < end && !STOP.load(Ordering::Relaxed) {
        governor::pause_point();
        if store.scan_spam(2_000)? == 0 {
            break;
        }
    }
    let (_, pending) = store.spam_scan_status()?;
    let refresh_due = memory
        .sites_refreshed
        .is_none_or(|time| time.elapsed() >= SITE_REFRESH_EVERY);
    if pending == 0 && refresh_due {
        phase("site ratings");
        store.refresh_spam_sites()?;
        memory.sites_refreshed = Some(Instant::now());
    }

    let stats = store.stats()?;
    let mut status = state();
    status.spam_pending = pending;
    status.known_urls = stats.known_urls;
    status.pages = stats.pages;
    Ok(attempted as u64)
}
