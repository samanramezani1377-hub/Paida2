use std::time::Instant;
use serde::Serialize;
use crate::process::persian::index_text;

#[derive(Debug, Serialize)]
pub struct BenchmarkReport {
    pub scope: &'static str,
    pub rows: usize,
    pub elapsed_ms: u128,
    pub documents_per_second: f64,
    pub output_bytes: usize,
}

pub fn run_synthetic_benchmark(rows: usize) -> BenchmarkReport {
    let rows = rows.clamp(1, 1_000_000);
    let fixtures = [
        "راهنمای خرید کتاب‌های فارسی و محصولات دیجیتال",
        "می‌روم تا بهترین روش‌های جست‌وجوی اطلاعات را بررسی کنم",
        "هوش مصنوعی و پردازش زبان طبیعی برای کاربران ایرانی",
        "تاریخچه فناوری، آموزش، سلامت و اخبار روز",
    ];
    let started = Instant::now();
    let mut output_bytes = 0usize;
    for index in 0..rows {
        let text = format!("{} شماره {index}", fixtures[index % fixtures.len()]);
        output_bytes = output_bytes.saturating_add(index_text(&text).len());
    }
    let elapsed = started.elapsed();
    BenchmarkReport {
        scope: "synthetic Persian normalization/tokenization CPU smoke; not a Vespa/PostgreSQL benchmark",
        rows,
        elapsed_ms: elapsed.as_millis(),
        documents_per_second: rows as f64 / elapsed.as_secs_f64().max(f64::MIN_POSITIVE),
        output_bytes,
    }
}
