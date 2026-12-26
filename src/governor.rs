//! Search comes first. The engine takes what search leaves unused: its share
//! falls, or drops to zero, when search or the machine is under pressure, and
//! grows back by itself afterwards.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

const SAMPLE_EVERY: Duration = Duration::from_millis(500);
const WINDOW: Duration = Duration::from_secs(10);
const MIN_SAMPLES: usize = 3;

/// The share of its full speed the engine may use, in percent.
static LEVEL: AtomicU8 = AtomicU8::new(100);
static REASON: Mutex<&str> = Mutex::new("");
static IN_FLIGHT: AtomicUsize = AtomicUsize::new(0);
static LATENCIES: Mutex<VecDeque<(Instant, u64)>> = Mutex::new(VecDeque::new());

/// Held while a search request is served.
pub struct SearchGuard(Instant);

pub fn search_started() -> SearchGuard {
    IN_FLIGHT.fetch_add(1, Ordering::Relaxed);
    SearchGuard(Instant::now())
}

impl Drop for SearchGuard {
    fn drop(&mut self) {
        IN_FLIGHT.fetch_sub(1, Ordering::Relaxed);
        let millis = u64::try_from(self.0.elapsed().as_millis()).unwrap_or(u64::MAX);
        let mut window = LATENCIES.lock().unwrap_or_else(PoisonError::into_inner);
        window.push_back((Instant::now(), millis));
        while window.len() > 1000 {
            window.pop_front();
        }
    }
}

pub fn level() -> u8 {
    LEVEL.load(Ordering::Relaxed)
}

pub fn reason() -> &'static str {
    *REASON.lock().unwrap_or_else(PoisonError::into_inner)
}

/// How many of `max` parallel tasks may run now. Never zero: pausing happens
/// at the pause points, so that a running round is not ended early.
pub fn allowed(max: usize) -> usize {
    (max * usize::from(level()) / 100).max(1)
}

/// Blocks an engine thread while the engine is paused.
pub fn pause_point() {
    while level() == 0 {
        std::thread::sleep(SAMPLE_EVERY);
    }
}

/// The same, for a task.
pub async fn pause_point_async() {
    while level() == 0 {
        tokio::time::sleep(SAMPLE_EVERY).await;
    }
}

#[derive(Clone, Copy, Debug)]
struct Signals {
    cores: usize,
    searches: usize,
    /// p95 of recent searches, when there were enough of them.
    search_p95_ms: Option<u64>,
    target_ms: u64,
    cpu_percent: f64,
    memory_free_percent: f64,
    /// Share of time some task waited for the disk (Linux PSI).
    io_percent: f64,
}

fn decide(level: u8, s: Signals) -> (u8, &'static str) {
    let slow = s.search_p95_ms.unwrap_or(0);
    if s.memory_free_percent < 8.0 {
        return (0, "حافظه آزاد خیلی کم است");
    }
    if slow > s.target_ms.saturating_mul(2) || s.searches >= s.cores * 2 {
        return (0, "جست‌وجو به منابع نیاز دارد");
    }
    let halved = (level / 2).max(10);
    if slow > s.target_ms || s.searches >= s.cores {
        return (halved, "بار جست‌وجو زیاد است");
    }
    if s.memory_free_percent < 15.0 {
        return (halved, "حافظه آزاد کم است");
    }
    if s.cpu_percent > 90.0 || s.io_percent > 40.0 {
        return (halved, "پردازنده یا دیسک پر است");
    }
    if level == 0 {
        return (10, "ادامه پس از توقف موقت");
    }
    if s.cpu_percent > 75.0 || s.memory_free_percent < 20.0 {
        return (level, "");
    }
    (level.saturating_add(10).min(100), "")
}

fn cpu_times() -> Option<(u64, u64)> {
    let text = std::fs::read_to_string("/proc/stat").ok()?;
    let values: Vec<u64> = text
        .lines()
        .next()?
        .split_whitespace()
        .skip(1)
        .take(8)
        .filter_map(|v| v.parse().ok())
        .collect();
    let idle = values.get(3)? + values.get(4).copied().unwrap_or(0);
    Some((idle, values.iter().sum()))
}

fn memory_free_percent() -> Option<f64> {
    let text = std::fs::read_to_string("/proc/meminfo").ok()?;
    let field = |name: &str| -> Option<f64> {
        text.lines()
            .find_map(|l| l.strip_prefix(name))?
            .split_whitespace()
            .next()?
            .parse()
            .ok()
    };
    Some(field("MemAvailable:")? / field("MemTotal:")? * 100.0)
}

fn io_pressure() -> Option<f64> {
    let text = std::fs::read_to_string("/proc/pressure/io").ok()?;
    text.lines()
        .next()?
        .split_whitespace()
        .find_map(|p| p.strip_prefix("avg10="))?
        .parse()
        .ok()
}

fn recent_p95() -> Option<u64> {
    let mut window = LATENCIES.lock().unwrap_or_else(PoisonError::into_inner);
    while window.front().is_some_and(|(at, _)| at.elapsed() > WINDOW) {
        window.pop_front();
    }
    if window.len() < MIN_SAMPLES {
        return None;
    }
    let mut values: Vec<u64> = window.iter().map(|(_, ms)| *ms).collect();
    values.sort_unstable();
    values.get((values.len() * 95).div_ceil(100) - 1).copied()
}

/// Gives the calling thread a lower CPU priority than the search threads, so
/// the kernel serves search first even between two samples.
pub fn lower_priority() {
    #[cfg(target_os = "linux")]
    // SAFETY: setpriority takes plain integers; 0 means the calling thread.
    unsafe {
        libc::setpriority(libc::PRIO_PROCESS, 0, 10);
    }
}

/// Samples the machine and sets the level until the process ends. While `stop`
/// is set nothing is paused, so that a stopping engine can finish its round.
pub fn start(stop: Arc<AtomicBool>) -> std::io::Result<()> {
    let target_ms = std::env::var("PAIDA_SEARCH_TARGET_MS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(300);
    let cores = std::thread::available_parallelism().map_or(2, std::num::NonZeroUsize::get);
    std::thread::Builder::new()
        .name("paida-governor".into())
        .spawn(move || {
            let mut last = cpu_times();
            loop {
                std::thread::sleep(SAMPLE_EVERY);
                let now = cpu_times();
                let cpu_percent = match (last, now) {
                    (Some((idle0, total0)), Some((idle1, total1))) if total1 > total0 => {
                        let idle = idle1.saturating_sub(idle0) as f64;
                        100.0 - idle / (total1 - total0) as f64 * 100.0
                    }
                    _ => 0.0,
                };
                last = now;
                let signals = Signals {
                    cores,
                    searches: IN_FLIGHT.load(Ordering::Relaxed),
                    search_p95_ms: recent_p95(),
                    target_ms,
                    cpu_percent,
                    memory_free_percent: memory_free_percent().unwrap_or(100.0),
                    io_percent: io_pressure().unwrap_or(0.0),
                };
                let (next, why) = if stop.load(Ordering::Relaxed) {
                    (100, "")
                } else {
                    decide(level(), signals)
                };
                LEVEL.store(next, Ordering::Relaxed);
                *REASON.lock().unwrap_or_else(PoisonError::into_inner) = why;
            }
        })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn idle() -> Signals {
        Signals {
            cores: 4,
            searches: 0,
            search_p95_ms: None,
            target_ms: 300,
            cpu_percent: 20.0,
            memory_free_percent: 60.0,
            io_percent: 0.0,
        }
    }

    #[test]
    fn idle_machine_is_used_fully() {
        let mut level = 10;
        for _ in 0..20 {
            level = decide(level, idle()).0;
        }
        assert_eq!(level, 100);
    }

    #[test]
    fn search_pressure_slows_then_pauses_then_resumes() {
        let slow = Signals {
            search_p95_ms: Some(400),
            ..idle()
        };
        assert_eq!(decide(100, slow).0, 50);
        let very_slow = Signals {
            search_p95_ms: Some(700),
            ..idle()
        };
        assert_eq!(decide(50, very_slow).0, 0);
        assert_eq!(decide(0, idle()).0, 10);
    }

    #[test]
    fn low_memory_pauses() {
        let full = Signals {
            memory_free_percent: 5.0,
            ..idle()
        };
        assert_eq!(decide(100, full).0, 0);
    }
}
