//! Manual Direct Answer evaluation. E5 is the baseline; the alternate track can use a KaLM reranker adapter.
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::{collections::HashMap, path::Path, sync::Arc, time::Instant};

use crate::{
    answer::{AnswerPage, DirectAnswer, answer_candidate_texts, extract_direct_answer_scored},
    engine::{answer_candidate_diagnostics, answer_from_hits_with_index},
    index::SearchIndex,
    scheduler::ResourceGovernor,
};

#[derive(Clone, Debug, Deserialize)]
pub struct DirectAnswerCase {
    pub id: String,
    pub category: String,
    pub query: String,
    pub answerable: bool,
    #[serde(default)]
    pub accepted_answers: Vec<String>,
    #[serde(default)]
    pub expected_facts: Vec<String>,
    #[serde(default)]
    pub pages: Vec<AnswerPageInput>,
}

#[derive(Clone, Debug, Deserialize)]
pub struct AnswerPageInput {
    pub url: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub body: String,
}

impl From<AnswerPageInput> for AnswerPage {
    fn from(value: AnswerPageInput) -> Self {
        Self {
            url: value.url,
            title: value.title,
            description: value.description,
            body: value.body,
        }
    }
}

#[derive(Serialize)]
struct CaseResult {
    id: String,
    category: String,
    query: String,
    answerable: bool,
    predicted: bool,
    correct: bool,
    answer: Option<String>,
    sources: Vec<String>,
    retrieved_hits: usize,
    selected_pages: usize,
    candidate_sentences: usize,
    latency_ms: u128,
}

#[derive(Serialize)]
struct TrackReport {
    track: &'static str,
    cases: usize,
    answerable_cases: usize,
    answered: usize,
    correct_answers: usize,
    false_answers: usize,
    missed_answers: usize,
    correct_abstentions: usize,
    answer_coverage: f64,
    answer_accuracy: f64,
    abstention_precision: f64,
    false_answer_rate: f64,
    mean_latency_ms: f64,
    retrieved_hits_total: usize,
    selected_pages_total: usize,
    candidate_sentences_total: usize,
    zero_candidate_cases: usize,
    results: Vec<CaseResult>,
}

pub async fn run(
    dataset: &Path,
    mode: &str,
    vespa_url: &str,
    embedding_url: &str,
    data_dir: &Path,
) -> Result<serde_json::Value> {
    let raw = std::fs::read_to_string(dataset)
        .with_context(|| format!("could not read {}", dataset.display()))?;
    let cases = raw
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(serde_json::from_str::<DirectAnswerCase>)
        .collect::<std::result::Result<Vec<_>, _>>()
        .context("invalid Direct Answer JSONL dataset")?;
    anyhow::ensure!(!cases.is_empty(), "Direct Answer dataset is empty");
    for case in &cases {
        anyhow::ensure!(
            !case.id.trim().is_empty() && !case.query.trim().is_empty(),
            "every case needs a non-empty id and query"
        );
        anyhow::ensure!(
            !case.answerable
                || !case.accepted_answers.is_empty()
                || !case.expected_facts.is_empty(),
            "answerable case {} needs accepted_answers or expected_facts",
            case.id
        );
    }

    let mut reports = serde_json::Map::new();
    if mode == "both" || mode == "fixed" {
        reports.insert(
            "fixed_input".into(),
            serde_json::to_value(evaluate_fixed(embedding_url, &cases).await?)?,
        );
    }
    if mode == "both" || mode == "e2e" {
        let governor = Arc::new(ResourceGovernor::new(data_dir));
        let index = SearchIndex::open(vespa_url, embedding_url, governor).await?;
        reports.insert(
            "end_to_end".into(),
            serde_json::to_value(evaluate_e2e(&index, &cases).await?)?,
        );
    }
    Ok(serde_json::Value::Object(reports))
}

async fn evaluate_fixed(embedding_url: &str, cases: &[DirectAnswerCase]) -> Result<TrackReport> {
    let client = reqwest::Client::builder()
        .connect_timeout(std::time::Duration::from_secs(5))
        .timeout(std::time::Duration::from_secs(30))
        .build()?;
    let mut results = Vec::new();
    for case in cases {
        anyhow::ensure!(
            !case.pages.is_empty(),
            "fixed-input case {} has no pages",
            case.id
        );
        let started = Instant::now();
        let pages = case
            .pages
            .clone()
            .into_iter()
            .map(AnswerPage::from)
            .collect::<Vec<_>>();
        let candidates = answer_candidate_texts(&case.query, &pages);
        let candidate_count = candidates.len();
        let scores =
            answer_semantic_scores(&client, embedding_url, &case.query, &candidates).await?;
        let semantic = candidates
            .into_iter()
            .zip(scores)
            .collect::<HashMap<_, _>>();
        let answer = extract_direct_answer_scored(&case.query, &pages, &semantic);
        results.push(make_result(
            case,
            answer,
            pages.len(),
            pages.len(),
            candidate_count,
            started.elapsed().as_millis(),
        ));
    }
    Ok(summarize("fixed_input", results))
}

async fn answer_semantic_scores(
    client: &reqwest::Client,
    embedding_url: &str,
    query: &str,
    candidates: &[String],
) -> Result<Vec<f32>> {
    if candidates.is_empty() {
        return Ok(Vec::new());
    }
    let mut inputs = Vec::with_capacity(candidates.len() + 1);
    inputs.push(format!("query: {}", query.trim()));
    inputs.extend(candidates.iter().map(|text| format!("passage: {text}")));
    let mut vectors = Vec::<Vec<f32>>::with_capacity(inputs.len());
    for batch in inputs.chunks(64) {
        let value: serde_json::Value = client
            .post(format!("{}/embed", embedding_url.trim_end_matches('/')))
            .json(&serde_json::json!({"inputs": batch, "truncate": true}))
            .send()
            .await
            .context("fixed-input embedding request failed")?
            .error_for_status()
            .context("embedding service rejected fixed-input request")?
            .json()
            .await
            .context("embedding service returned invalid JSON")?;
        let rows = value
            .as_array()
            .context("embedding response must be an array")?;
        anyhow::ensure!(
            rows.len() == batch.len(),
            "embedding response batch size mismatch"
        );
        for row in rows {
            let values = row
                .as_array()
                .context("embedding vector must be an array")?;
            anyhow::ensure!(values.len() == 384, "expected 384-dimension embeddings");
            vectors.push(
                values
                    .iter()
                    .map(|v| {
                        v.as_f64()
                            .map(|n| n as f32)
                            .filter(|n| n.is_finite())
                            .context("embedding vector contains a non-finite value")
                    })
                    .collect::<Result<Vec<_>>>()?,
            );
        }
    }
    let query_vector = vectors
        .first()
        .context("embedding service returned no query vector")?;
    let qnorm = query_vector.iter().map(|v| v * v).sum::<f32>().sqrt();
    let mut scores = Vec::with_capacity(candidates.len());
    for passage in vectors.iter().skip(1) {
        let pnorm = passage.iter().map(|v| v * v).sum::<f32>().sqrt();
        let dot = query_vector
            .iter()
            .zip(passage)
            .map(|(a, b)| a * b)
            .sum::<f32>();
        scores.push(if qnorm > 0.0 && pnorm > 0.0 {
            (dot / (qnorm * pnorm)).clamp(-1.0, 1.0)
        } else {
            0.0
        });
    }
    Ok(scores)
}
async fn evaluate_e2e(index: &SearchIndex, cases: &[DirectAnswerCase]) -> Result<TrackReport> {
    let mut results = Vec::new();
    for case in cases {
        let started = Instant::now();
        let hits = index
            .search(&case.query, 0, 20)
            .await
            .with_context(|| format!("Vespa search failed for case {}", case.id))?;
        let (selected_pages, candidate_sentences) =
            answer_candidate_diagnostics(&case.query, &hits);
        let retrieved_hits = hits.len();
        let answer = answer_from_hits_with_index(index, &case.query, &hits).await;
        results.push(make_result(
            case,
            answer,
            retrieved_hits,
            selected_pages,
            candidate_sentences,
            started.elapsed().as_millis(),
        ));
    }
    Ok(summarize("end_to_end", results))
}

fn make_result(
    case: &DirectAnswerCase,
    answer: Option<DirectAnswer>,
    retrieved_hits: usize,
    selected_pages: usize,
    candidate_sentences: usize,
    latency_ms: u128,
) -> CaseResult {
    let predicted = answer.is_some();
    let answer_text = answer.as_ref().map(|value| value.text.clone());
    let accepted = case
        .accepted_answers
        .iter()
        .chain(case.expected_facts.iter())
        .any(|expected| {
            answer_text
                .as_ref()
                .is_some_and(|text| contains_normalized(text, expected))
        });
    let correct = if case.answerable {
        predicted && accepted
    } else {
        !predicted
    };
    CaseResult {
        id: case.id.clone(),
        category: case.category.clone(),
        query: case.query.clone(),
        answerable: case.answerable,
        predicted,
        correct,
        answer: answer_text,
        sources: answer
            .map(|value| value.sources.into_iter().map(|source| source.url).collect())
            .unwrap_or_default(),
        retrieved_hits,
        selected_pages,
        candidate_sentences,
        latency_ms,
    }
}

fn contains_normalized(haystack: &str, needle: &str) -> bool {
    fn normalize(value: &str) -> String {
        let mut out = String::with_capacity(value.len());
        for ch in value.chars() {
            let mapped = match ch {
                '۰' | '٠' => '0',
                '۱' | '١' => '1',
                '۲' | '٢' => '2',
                '۳' | '٣' => '3',
                '۴' | '٤' => '4',
                '۵' | '٥' => '5',
                '۶' | '٦' => '6',
                '۷' | '٧' => '7',
                '۸' | '٨' => '8',
                '۹' | '٩' => '9',
                'ي' => 'ی',
                'ك' => 'ک',
                _ => ch,
            };
            if mapped.is_alphanumeric() {
                out.push(mapped.to_lowercase().next().unwrap_or(mapped));
            } else if !out.ends_with(' ') {
                out.push(' ');
            }
        }
        out.split_whitespace().collect::<Vec<_>>().join(" ")
    }

    let haystack = normalize(haystack);
    let needle = normalize(needle);
    !needle.is_empty() && format!(" {haystack} ").contains(&format!(" {needle} "))
}

fn summarize(track: &'static str, results: Vec<CaseResult>) -> TrackReport {
    let cases = results.len();
    let answerable_cases = results.iter().filter(|row| row.answerable).count();
    let answered = results.iter().filter(|row| row.predicted).count();
    let correct_answers = results
        .iter()
        .filter(|row| row.answerable && row.correct)
        .count();
    let false_answers = results
        .iter()
        .filter(|row| !row.answerable && row.predicted)
        .count();
    let missed_answers = results
        .iter()
        .filter(|row| row.answerable && !row.predicted)
        .count();
    let correct_abstentions = results
        .iter()
        .filter(|row| !row.answerable && !row.predicted)
        .count();
    let mean_latency_ms = if cases == 0 {
        0.0
    } else {
        results.iter().map(|row| row.latency_ms as f64).sum::<f64>() / cases as f64
    };
    TrackReport {
        track,
        cases,
        answerable_cases,
        answered,
        correct_answers,
        false_answers,
        missed_answers,
        correct_abstentions,
        answer_coverage: ratio(
            answerable_cases.saturating_sub(missed_answers),
            answerable_cases,
        ),
        answer_accuracy: ratio(correct_answers, answered),
        abstention_precision: ratio(correct_abstentions, correct_abstentions + false_answers),
        false_answer_rate: ratio(false_answers, cases.saturating_sub(answerable_cases)),
        mean_latency_ms,
        retrieved_hits_total: results.iter().map(|row| row.retrieved_hits).sum(),
        selected_pages_total: results.iter().map(|row| row.selected_pages).sum(),
        candidate_sentences_total: results.iter().map(|row| row.candidate_sentences).sum(),
        zero_candidate_cases: results
            .iter()
            .filter(|row| row.candidate_sentences == 0)
            .count(),
        results,
    }
}

fn ratio(numerator: usize, denominator: usize) -> f64 {
    if denominator == 0 {
        0.0
    } else {
        numerator as f64 / denominator as f64
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn answer_matching_normalizes_persian_digits_and_requires_token_boundaries() {
        assert!(contains_normalized(
            "مجموع زاویه‌ها 180 درجه است",
            "۱۸۰ درجه"
        ));
        assert!(contains_normalized("جذر اصلی عدد ۸۱ برابر با ۹ است", "۹"));
        assert!(!contains_normalized("مقاومت 46.15 درصد و سقف 5 ساله", "۹"));
        assert!(!contains_normalized("عدد ۱۹۹۰ ثبت شد", "۹"));
    }

    #[test]
    fn answer_matching_normalizes_arabic_persian_letter_variants() {
        assert!(contains_normalized(
            "کنترل نسخه توزیع‌شده",
            "کنترل نسخه توزیع شده"
        ));
        assert!(contains_normalized("مسئوليت و كاربرد", "مسئولیت و کاربرد"));
    }
}
