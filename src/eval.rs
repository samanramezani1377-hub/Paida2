use crate::process::persian::{index_text, query_terms};
use serde::Serialize;

#[derive(Debug, Serialize)]
pub struct EvaluationReport {
    pub scope: &'static str,
    pub cases: usize,
    pub passed: usize,
    pub pass_rate: f64,
}

pub fn run_synthetic_eval() -> EvaluationReport {
    let cases = [
        ("كتاب فارسی", "کتاب فارسی", "کتاب فارسی"),
        ("كاربران", "کاربران", "کاربر"),
        ("می روم", "می‌روم", "میرو"),
        ("محصولات", "محصولات", "محصول"),
        ("کتابها", "کتاب‌ها", "کتاب"),
    ];
    let passed = cases
        .iter()
        .filter(|(raw, normalized, expected)| {
            let terms = query_terms(raw);
            let indexed = index_text(normalized);
            terms.iter().any(|term| term == expected)
                && indexed.split_whitespace().any(|term| term == *expected)
        })
        .count();
    EvaluationReport {
        scope: "synthetic Persian normalization/analyzer smoke; not retrieval relevance or live Vespa quality",
        cases: cases.len(),
        passed,
        pass_rate: passed as f64 / cases.len() as f64,
    }
}
