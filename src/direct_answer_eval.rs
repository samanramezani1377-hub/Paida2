//! Manual Direct Answer evaluation. Both tracks call the production extractor and E5 scorer.
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::{collections::HashMap, path::Path, sync::Arc, time::Instant};

use crate::{
    answer::{AnswerPage, DirectAnswer, answer_candidate_texts, extract_direct_answer_scored},
    engine::answer_from_hits_with_index,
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
        let governor = Arc::new(ResourceGovernor::new(data_dir));
        let index = SearchIndex::open(vespa_url, embedding_url, governor).await?;
        reports.insert(
            "fixed_input".into(),
            serde_json::to_value(evaluate_fixed(&index, &cases).await?)?,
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

async fn evaluate_fixed(index: &SearchIndex, cases: &[DirectAnswerCase]) -> Result<TrackReport> {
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
        let candidates = answer_candidate_texts(&pages);
        let scores = index
            .answer_semantic_scores(&case.query, &candidates)
            .await?;
        let semantic = candidates
            .into_iter()
            .zip(scores)
            .collect::<HashMap<_, _>>();
        let answer = extract_direct_answer_scored(&case.query, &pages, &semantic);
        results.push(make_result(case, answer, started.elapsed().as_millis()));
    }
    Ok(summarize("fixed_input", results))
}

async fn evaluate_e2e(index: &SearchIndex, cases: &[DirectAnswerCase]) -> Result<TrackReport> {
    let mut results = Vec::new();
    for case in cases {
        let started = Instant::now();
        let hits = index
            .search(&case.query, 0, 20)
            .await
            .with_context(|| format!("Vespa search failed for case {}", case.id))?;
        let answer = answer_from_hits_with_index(index, &case.query, &hits).await;
        results.push(make_result(case, answer, started.elapsed().as_millis()));
    }
    Ok(summarize("end_to_end", results))
}

fn make_result(
    case: &DirectAnswerCase,
    answer: Option<DirectAnswer>,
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
        latency_ms,
    }
}

fn contains_normalized(haystack: &str, needle: &str) -> bool {
    let normalize = |value: &str| value.split_whitespace().collect::<String>().to_lowercase();
    let needle = normalize(needle);
    !needle.is_empty() && normalize(haystack).contains(&needle)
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
