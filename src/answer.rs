//! Evidence-backed, extractive answers from original Paida2 page text.
//!
//! Vespa selects relevant pages. This module returns an exact sentence from one
//! of those pages; it does not generate, paraphrase, or invent facts.

use std::collections::HashSet;

use serde::Serialize;
use url::Url;

use crate::process::persian::query_terms;

/// Search evidence already returned by Vespa. The body is bounded by the
/// index's body_preview field and does not require a PostgreSQL round trip.
#[derive(Clone, Debug)]
pub struct AnswerPage {
    pub url: String,
    pub title: String,
    pub description: String,
    pub body: String,
}

const MAX_QUERY_TERMS: usize = 10;
const MAX_PAGES: usize = 5;
const MAX_SENTENCE_CHARS: usize = 360;
const MIN_SENTENCE_CHARS: usize = 18;
const MIN_SENTENCE_WORDS: usize = 4;
const MIN_COVERAGE: f32 = 0.66;
const MIN_SCORE: f32 = 0.68;
const AMBIGUITY_MARGIN: f32 = 0.045;
const MAX_SOURCES: usize = 3;

const QUESTION_MARKERS: &[&str] = &[
    "چیست",
    "چیه",
    "کیست",
    "کجاست",
    "چند",
    "کدام",
    "چرا",
    "چگونه",
    "چطور",
    "چقدر",
    "چه کسی",
    "چه زمانی",
];

const FACT_QUERY_TERMS: &[&str] = &[
    "پایتخت",
    "جمعیت",
    "مساحت",
    "قیمت",
    "تاریخ",
    "سال",
    "ارتفاع",
    "عمق",
    "فاصله",
    "وزن",
    "سرعت",
    "مدیرعامل",
    "بنیانگذار",
    "مخترع",
    "نویسنده",
    "تولد",
    "وفات",
    "درصد",
    "نرخ",
    "طول",
    "عرض",
    "معنی",
    "تعریف",
];

const STOP_WORDS: &[&str] = &[
    "چی",
    "چیست",
    "چیه",
    "چه",
    "کجا",
    "کجاست",
    "کی",
    "چند",
    "چگونه",
    "چطور",
    "کیست",
    "کدام",
    "چقدر",
    "چرا",
    "آیا",
    "کسی",
    "زمانی",
    "چهکسی",
    "چهزمانی",
    "نام",
    "اسم",
    "لطفا",
    "را",
    "از",
    "به",
    "در",
    "و",
    "یا",
    "با",
    "برای",
    "این",
    "آن",
    "یک",
    "های",
    "ها",
    "ترین",
    "تر",
    "است",
    "هست",
    "بود",
    "شد",
    "شود",
    "میباشد",
    "درباره",
    "معرفی",
];

#[derive(Clone, Debug, Serialize)]
pub struct DirectAnswer {
    pub text: String,
    pub sources: Vec<DirectAnswerSource>,
}

#[derive(Clone, Debug, Serialize)]
pub struct DirectAnswerSource {
    pub title: String,
    pub url: String,
}

#[derive(Clone, Debug)]
struct Candidate {
    text: String,
    key: String,
    score: f32,
    source: DirectAnswerSource,
}

/// Avoid the extra context lookup for broad or one-word searches.
pub fn should_try_answer(query: &str) -> bool {
    let normalized = query.trim().to_lowercase();
    let explicit_question = normalized.contains('?')
        || normalized.contains('؟')
        || QUESTION_MARKERS
            .iter()
            .any(|marker| normalized.contains(marker));
    let fact_lookup = query_terms(query)
        .iter()
        .any(|term| FACT_QUERY_TERMS.contains(&term.as_str()));
    let count = meaningful_query_terms(query).len();

    (explicit_question || fact_lookup) && (2..=MAX_QUERY_TERMS).contains(&count)
}

/// Select a short sentence with strong query coverage and no equally strong conflict.
pub fn extract_direct_answer(query: &str, pages: &[AnswerPage]) -> Option<DirectAnswer> {
    let query_terms = meaningful_query_terms(query);
    if !(2..=MAX_QUERY_TERMS).contains(&query_terms.len()) {
        return None;
    }

    let mut candidates = Vec::new();
    for (rank, page) in pages.iter().take(MAX_PAGES).enumerate() {
        if !is_http_url(&page.url) {
            continue;
        }
        let content = format!("{}\n{}", page.description, page.body);
        for fragment in content.split(['.', '!', '?', '؟', '؛', '\n', '\r']) {
            let sentence = normalize_space(fragment);
            let length = sentence.chars().count();
            if !(MIN_SENTENCE_CHARS..=MAX_SENTENCE_CHARS).contains(&length) {
                continue;
            }

            let terms = text_terms(&sentence);
            if terms.len() < MIN_SENTENCE_WORDS || is_navigation_text(&sentence) {
                continue;
            }
            let term_set = terms.iter().cloned().collect::<HashSet<_>>();
            let matched = query_terms
                .iter()
                .filter(|term| term_set.contains(*term))
                .count();
            let coverage = matched as f32 / query_terms.len() as f32;
            if matched < 2 || coverage < MIN_COVERAGE {
                continue;
            }

            // Vespa already orders pages; use the page rank only as a tiny tie-break.
            let score = coverage + 0.015 / (rank as f32 + 1.0);
            candidates.push(Candidate {
                key: terms.join(" "),
                text: sentence,
                score,
                source: DirectAnswerSource {
                    title: if page.title.trim().is_empty() {
                        page.url.clone()
                    } else {
                        page.title.trim().to_owned()
                    },
                    url: page.url.clone(),
                },
            });
        }
    }

    candidates.sort_by(|a, b| b.score.total_cmp(&a.score));
    let best = candidates.first()?.clone();
    if best.score < MIN_SCORE {
        return None;
    }

    // Similar-scoring different claims are treated as contradictory evidence.
    if candidates.iter().skip(1).any(|candidate| {
        candidate.key != best.key && best.score - candidate.score <= AMBIGUITY_MARGIN
    }) {
        return None;
    }

    let mut sources = Vec::new();
    let mut seen = HashSet::new();
    for candidate in candidates
        .iter()
        .filter(|candidate| candidate.key == best.key && best.score - candidate.score <= 0.12)
    {
        if seen.insert(candidate.source.url.clone()) {
            sources.push(candidate.source.clone());
            if sources.len() == MAX_SOURCES {
                break;
            }
        }
    }

    (!sources.is_empty()).then_some(DirectAnswer {
        text: best.text,
        sources,
    })
}

fn meaningful_query_terms(query: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    query_terms(query)
        .into_iter()
        .filter(|term| !term.is_empty() && !STOP_WORDS.contains(&term.as_str()))
        .filter(|term| seen.insert(term.clone()))
        .collect()
}

fn text_terms(text: &str) -> Vec<String> {
    query_terms(text)
        .into_iter()
        .filter(|term| !term.is_empty())
        .collect()
}

fn normalize_space(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn is_navigation_text(sentence: &str) -> bool {
    let value = sentence.trim().to_lowercase();
    [
        "در این مقاله",
        "در ادامه",
        "برای اطلاعات بیشتر",
        "روی لینک",
        "کلیک کنید",
        "این صفحه",
    ]
    .iter()
    .any(|prefix| value.starts_with(prefix))
}

fn is_http_url(value: &str) -> bool {
    Url::parse(value).ok().is_some_and(|url| {
        matches!(url.scheme(), "http" | "https")
            && url.host_str().is_some()
            && url.username().is_empty()
            && url.password().is_none()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn page(url: &str, body: &str) -> AnswerPage {
        AnswerPage {
            url: url.to_owned(),
            title: "اطلاعات ژاپن".to_owned(),
            description: String::new(),
            body: body.to_owned(),
        }
    }

    #[test]
    fn extracts_a_persian_answer_with_a_source() {
        let pages = [page(
            "https://example.test/japan",
            "ژاپن کشوری در شرق آسیا است. پایتخت ژاپن توکیو است.",
        )];
        let answer = extract_direct_answer("پایتخت ژاپن چیست؟", &pages).unwrap();
        assert_eq!(answer.text, "پایتخت ژاپن توکیو است");
        assert_eq!(answer.sources[0].url, "https://example.test/japan");
    }

    #[test]
    fn rejects_partial_query_matches() {
        let pages = [page(
            "https://example.test/japan",
            "ژاپن کشوری در شرق آسیا است و در اقیانوس آرام قرار دارد.",
        )];
        assert!(extract_direct_answer("پایتخت ژاپن چیست؟", &pages).is_none());
    }

    #[test]
    fn suppresses_conflicting_claims() {
        let pages = [
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
            page("https://example.test/b", "پایتخت ژاپن اوساکا است."),
        ];
        assert!(extract_direct_answer("پایتخت ژاپن چیست؟", &pages).is_none());
    }

    #[test]
    fn skips_single_word_queries() {
        assert!(!should_try_answer("ژاپن"));
        assert!(should_try_answer("پایتخت ژاپن چیست؟"));
    }

    #[test]
    fn only_question_like_or_fact_queries_trigger_answer_lookup() {
        assert!(should_try_answer("پایتخت ژاپن"));
        assert!(should_try_answer("قیمت خودرو چیست؟"));
        assert!(!should_try_answer("ژاپن ترکیه"));
        assert!(!should_try_answer("تاریخچه ژاپن"));
    }

    #[test]
    fn deduplicates_supporting_sources_by_url() {
        let pages = [
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
        ];
        let answer = extract_direct_answer("پایتخت ژاپن چیست؟", &pages).unwrap();
        assert_eq!(answer.sources.len(), 1);
    }
}
