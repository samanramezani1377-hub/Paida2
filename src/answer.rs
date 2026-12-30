//! Evidence-backed, extractive answers from original Paida2 page text.
//! Vespa keeps the primary page ranking; E5 only scores answer-sized evidence.

use crate::process::persian::query_terms;
use serde::Serialize;
use std::collections::{HashMap, HashSet};
use url::Url;

#[derive(Clone, Debug)]
pub struct AnswerPage {
    pub url: String,
    pub title: String,
    pub description: String,
    pub body: String,
}

const MAX_QUERY_TERMS: usize = 10;
const MAX_PAGES: usize = 20;
const MAX_SENTENCE_CHARS: usize = 360;
const MIN_SENTENCE_CHARS: usize = 18;
const MIN_SENTENCE_WORDS: usize = 4;
const MIN_COVERAGE: f32 = 0.40;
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

pub fn should_try_answer(query: &str) -> bool {
    let normalized = query.trim().to_lowercase();
    let explicit = normalized.contains('?')
        || normalized.contains('؟')
        || QUESTION_MARKERS.iter().any(|m| normalized.contains(m));
    let fact = query_terms(query)
        .iter()
        .any(|t| FACT_QUERY_TERMS.contains(&t.as_str()));
    let count = meaningful_query_terms(query).len();
    (explicit || fact) && (2..=MAX_QUERY_TERMS).contains(&count)
}

/// Return unique answer-sized fragments for one batched E5 request.
pub fn answer_candidate_texts(query: &str, pages: &[AnswerPage]) -> Vec<String> {
    let q = meaningful_query_terms(query);
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for page in pages.iter().take(MAX_PAGES) {
        if !is_http_url(&page.url) {
            continue;
        }
        let text = format!("{}\n{}", page.description, page.body);
        for fragment in sentences(&text) {
            let sentence = normalize_space(fragment);
            let n = sentence.chars().count();
            if !(MIN_SENTENCE_CHARS..=MAX_SENTENCE_CHARS).contains(&n) {
                continue;
            }
            let terms = text_terms(&sentence);
            if terms.len() < MIN_SENTENCE_WORDS || is_navigation_text(&sentence) {
                continue;
            }
            // Scoring drops sentences that share no query term, so never embed them.
            if !q.iter().any(|t| terms.contains(t)) {
                continue;
            }
            let key = terms.join(" ");
            if seen.insert(key) {
                out.push(sentence);
            }
        }
    }
    out
}

/// Compatibility entry point for deterministic lexical unit tests.
pub fn extract_direct_answer(query: &str, pages: &[AnswerPage]) -> Option<DirectAnswer> {
    extract_direct_answer_scored(query, pages, &HashMap::new())
}

/// Extract only source text. Semantic scores are cosine similarities returned by
/// the existing multilingual-e5-small service, keyed by the exact candidate text.
pub fn extract_direct_answer_scored(
    query: &str,
    pages: &[AnswerPage],
    semantic: &HashMap<String, f32>,
) -> Option<DirectAnswer> {
    let q = meaningful_query_terms(query);
    if !(2..=MAX_QUERY_TERMS).contains(&q.len()) {
        return None;
    }
    // Method B exposes its calibrated probability through the cosine-compatible
    // embedding adapter. When configured, use that probability threshold directly;
    // keep the legacy E5 score gates unchanged when the variable is absent.
    let method_b_threshold = std::env::var("PAIDA_METHOD_B_THRESHOLD")
        .ok()
        .and_then(|value| value.parse::<f32>().ok())
        .filter(|value| value.is_finite() && (0.0..=1.0).contains(value));
    let mut candidates = Vec::new();
    for (rank, page) in pages.iter().take(MAX_PAGES).enumerate() {
        if !is_http_url(&page.url) {
            continue;
        }
        let text = format!("{}\n{}", page.description, page.body);
        for fragment in sentences(&text) {
            let sentence = normalize_space(fragment);
            let n = sentence.chars().count();
            if !(MIN_SENTENCE_CHARS..=MAX_SENTENCE_CHARS).contains(&n) {
                continue;
            }
            let terms = text_terms(&sentence);
            if terms.len() < MIN_SENTENCE_WORDS || is_navigation_text(&sentence) {
                continue;
            }
            let set = terms.iter().cloned().collect::<HashSet<_>>();
            let matched = q.iter().filter(|t| set.contains(*t)).count();
            let coverage = matched as f32 / q.len() as f32;
            let sem = semantic.get(&sentence).copied();
            let method_b_probability = sem
                .map(|cos| ((cos - 0.45) / 0.45).clamp(0.0, 1.0));
            // A strong semantic match may recover a paraphrase with only one
            // shared query term, but semantic similarity alone never qualifies evidence.
            if matched == 0 {
                continue;
            }
            if let Some(threshold) = method_b_threshold {
                if method_b_probability.unwrap_or(0.0) < threshold || matched < 2 {
                    continue;
                }
            } else {
                if matched < 2 && sem.unwrap_or(0.0) < 0.78 {
                    continue;
                }
                if coverage < MIN_COVERAGE && sem.unwrap_or(0.0) < 0.78 {
                    continue;
                }
            }
            // Method B ranks by its calibrated probability. E5 retains its
            // established lexical/semantic blend and rank tie-breaker.
            let score = if method_b_threshold.is_some() {
                method_b_probability.unwrap_or(0.0)
            } else if let Some(cos) = sem {
                0.45 * coverage + 0.55 * ((cos - 0.45) / 0.45).clamp(0.0, 1.0)
                    + 0.015 / (rank as f32 + 1.0)
            } else {
                coverage + 0.015 / (rank as f32 + 1.0)
            };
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
    if method_b_threshold.is_none() && best.score < MIN_SCORE {
        return None;
    }
    if candidates
        .iter()
        .skip(1)
        .any(|c| c.key != best.key && best.score - c.score <= AMBIGUITY_MARGIN)
    {
        return None;
    }
    let mut sources = Vec::new();
    let mut seen = HashSet::new();
    for c in candidates
        .iter()
        .filter(|c| c.key == best.key && best.score - c.score <= 0.12)
    {
        if seen.insert(c.source.url.clone()) {
            sources.push(c.source.clone());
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

fn meaningful_query_terms(q: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    query_terms(q)
        .into_iter()
        .filter(|t| !t.is_empty() && !STOP_WORDS.contains(&t.as_str()))
        .filter(|t| seen.insert(t.clone()))
        .collect()
}
fn text_terms(t: &str) -> Vec<String> {
    query_terms(t)
        .into_iter()
        .filter(|v| !v.is_empty())
        .collect()
}
/// Split into sentences, keeping a '.' between two digits (decimals, versions).
fn sentences(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut previous: Option<char> = None;
    let mut chars = text.char_indices().peekable();
    while let Some((index, c)) = chars.next() {
        let decimal = c == '.'
            && previous.is_some_and(char::is_numeric)
            && chars.peek().is_some_and(|&(_, next)| next.is_numeric());
        if matches!(c, '.' | '!' | '?' | '؟' | '؛' | '\n' | '\r') && !decimal {
            out.push(&text[start..index]);
            start = index + c.len_utf8();
        }
        previous = Some(c);
    }
    out.push(&text[start..]);
    out
}
fn normalize_space(t: &str) -> String {
    t.split_whitespace().collect::<Vec<_>>().join(" ")
}
fn is_navigation_text(s: &str) -> bool {
    let v = s.trim().to_lowercase();
    [
        "در این مقاله",
        "در ادامه",
        "برای اطلاعات بیشتر",
        "روی لینک",
        "کلیک کنید",
        "این صفحه",
    ]
    .iter()
    .any(|p| v.starts_with(p))
}
fn is_http_url(v: &str) -> bool {
    Url::parse(v).ok().is_some_and(|u| {
        matches!(u.scheme(), "http" | "https")
            && u.host_str().is_some()
            && u.username().is_empty()
            && u.password().is_none()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn page(url: &str, body: &str) -> AnswerPage {
        AnswerPage {
            url: url.into(),
            title: "اطلاعات ژاپن".into(),
            description: String::new(),
            body: body.into(),
        }
    }
    #[test]
    fn extracts_persian_answer() {
        let p = [page(
            "https://example.test/japan",
            "ژاپن کشوری در شرق آسیا است. پایتخت ژاپن توکیو است.",
        )];
        let a = extract_direct_answer("پایتخت ژاپن چیست؟", &p).unwrap();
        assert_eq!(a.text, "پایتخت ژاپن توکیو است");
    }
    #[test]
    fn rejects_partial_matches() {
        let p = [page(
            "https://example.test/japan",
            "ژاپن کشوری در شرق آسیا است و در اقیانوس آرام قرار دارد.",
        )];
        assert!(extract_direct_answer("پایتخت ژاپن چیست؟", &p).is_none());
    }
    #[test]
    fn suppresses_conflicting_claims() {
        let p = [
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
            page("https://example.test/b", "پایتخت ژاپن اوساکا است."),
        ];
        assert!(extract_direct_answer("پایتخت ژاپن چیست؟", &p).is_none());
    }
    #[test]
    fn skips_broad_queries() {
        assert!(!should_try_answer("ژاپن"));
        assert!(should_try_answer("پایتخت ژاپن چیست؟"));
    }
    #[test]
    fn candidate_texts_are_deduplicated() {
        let p = [
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
            page("https://example.test/a", "پایتخت ژاپن توکیو است."),
        ];
        assert_eq!(answer_candidate_texts("پایتخت ژاپن چیست؟", &p).len(), 1);
    }
    #[test]
    fn candidate_texts_include_more_than_256_unique_sentences() {
        let body = (0..300)
            .map(|i| format!("این متن آزمایشی درباره موضوع شماره {i} شامل اطلاعات کامل و معتبر است"))
            .collect::<Vec<_>>()
            .join(". ");
        let candidates = answer_candidate_texts(
            "اطلاعات معتبر ژاپن",
            &[page("https://example.test/many", &body)],
        );
        assert!(
            candidates.len() > 256,
            "only {} candidates returned",
            candidates.len()
        );
    }

    #[test]
    fn keeps_decimal_numbers_in_one_sentence() {
        assert_eq!(
            sentences("نرخ ۳.۵ درصد است. پایان"),
            ["نرخ ۳.۵ درصد است", " پایان"]
        );
    }

    #[test]
    fn sentences_without_query_terms_are_not_embedded() {
        let p = [page(
            "https://example.test/a",
            "پایتخت ژاپن توکیو است. هوای امروز بسیار خوب و دلپذیر است.",
        )];
        assert_eq!(answer_candidate_texts("پایتخت ژاپن چیست؟", &p).len(), 1);
    }

    #[test]
    fn strong_semantic_match_can_recover_a_paraphrase() {
        let p = [page(
            "https://example.test/a",
            "توکیو بزرگ‌ترین شهر و مرکز سیاسی کشور ژاپن به شمار می‌رود.",
        )];
        let sentence = "توکیو بزرگ‌ترین شهر و مرکز سیاسی کشور ژاپن به شمار می‌رود".to_owned();
        let scores = HashMap::from([(sentence, 0.86)]);
        let a = extract_direct_answer_scored("پایتخت ژاپن چیست؟", &p, &scores).unwrap();
        assert!(a.text.contains("توکیو"));
    }
}
