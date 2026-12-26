pub mod duplicates;
pub mod freshness;
pub mod graph;

use std::collections::HashMap;

use crate::process::{persian::query_terms, tokens};

/// Paida 1's spam-subject exception: a user searching for spam itself should
/// still be able to find non-hijacked pages about that subject.
pub fn asks_about_spam_subject(raw_query: &str) -> bool {
    let normalized = format!(" {} ", query_terms(raw_query).join(" "));
    [
        "بک لینک",
        "بکلینک",
        "رپورتاژ",
        "سئو",
        "شرط بندی",
        "کازینو",
        "قمار",
        "ویاگرا",
        "سیالیس",
        "viagra",
        "cialis",
    ]
    .iter()
    .any(|phrase| normalized.contains(&format!(" {} ", phrase)))
}

/// Host-name deny markers retained from Paida 1's spam classifier.
pub fn is_known_spam_host(host: &str) -> bool {
    let mut value = host.to_ascii_lowercase();
    for innocent in [
        "specialis",
        "socialis",
        "commercialis",
        "officialis",
        "financialis",
        "artificialis",
        "racialis",
        "provincialis",
    ] {
        value = value.replace(innocent, " ");
    }
    [
        "backlink",
        "1xbet",
        "xborobet",
        "shartbandi",
        "onlinecasino",
        "viagra",
        "cialis",
        "levitra",
        "baclofen",
        "cymbalta",
        "tramadol",
        "canadianpharm",
        "withoutdoctor",
        "withoutprescription",
    ]
    .iter()
    .any(|mark| value.contains(mark))
}

/// Input signals for Paida 1's spam rank factor.
#[derive(Clone, Copy, Debug)]
pub struct LegacySpamSignals<'a> {
    pub host: &'a str,
    pub page_spam: f32,
    pub page_spam_scored: bool,
    pub site_spam: f32,
    pub page_quality: f32,
    pub site_quality: f32,
    pub trusted: bool,
    pub about_subject: bool,
}

/// Paida 1 spam::rank_factor, using normalized [0,1] index attributes.
pub fn legacy_spam_rank_factor(signals: LegacySpamSignals<'_>) -> f32 {
    let mut page_spam = signals.page_spam.clamp(0.0, 1.0);
    if !signals.page_spam_scored && is_known_spam_host(signals.host) {
        page_spam = 0.95;
    }
    if signals.about_subject && !is_known_spam_host(signals.host) {
        page_spam = 0.0;
    }
    let site_spam = if signals.trusted {
        0.0
    } else {
        signals.site_spam.clamp(0.0, 1.0)
    };
    let spam = (1.0 - 0.9 * page_spam.powi(2)) * (1.0 - 0.5 * site_spam);
    let quality = 1.0
        + 0.2 * (signals.page_quality.clamp(0.0, 1.0) - 0.5)
        + 0.2 * (signals.site_quality.clamp(0.0, 1.0) - 0.5);
    (spam * quality).max(0.0)
}

/// Search-time signals. The primary snapshot carries the legacy Paida spam
/// factor and independent-site link-authority multiplier as indexed attributes.
#[derive(Clone, Copy, Debug)]
pub struct Signals {
    pub relevance: f32,
    pub spam_rank_factor: f32,
    pub authority_multiplier: f32,
    pub freshness_multiplier: f32,
}

impl Default for Signals {
    fn default() -> Self {
        Self {
            relevance: 0.0,
            spam_rank_factor: 1.0,
            authority_multiplier: 1.0,
            freshness_multiplier: 1.0,
        }
    }
}

impl Signals {
    pub fn score(self) -> f32 {
        let relevance = finite_unit(self.relevance);
        let spam = finite_multiplier(self.spam_rank_factor, 1.0, 1.5);
        let authority = finite_multiplier(self.authority_multiplier, 1.0, 1.6);
        let freshness = finite_multiplier(self.freshness_multiplier, 1.0, 1.5);
        relevance * spam * authority * freshness
    }
}

fn finite_unit(value: f32) -> f32 {
    if value.is_finite() {
        value.clamp(0.0, 1.0)
    } else {
        0.0
    }
}

fn finite_multiplier(value: f32, default: f32, max: f32) -> f32 {
    if value.is_finite() {
        value.clamp(0.0, max)
    } else {
        default
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct ContentAnalysis {
    pub quality: f32,
    pub spam_risk: f32,
    pub fingerprint: u64,
    pub token_count: usize,
    pub unique_token_ratio: f32,
    pub link_density: f32,
}

/// Lightweight deterministic content features. These are candidate ranking signals,
/// not a final spam classifier; false-positive evaluation is required before aggressive use.
pub fn analyze_content(title: &str, body: &str, outgoing_links: usize) -> ContentAnalysis {
    let words = tokens(body);
    if words.is_empty() {
        return ContentAnalysis {
            spam_risk: 0.5,
            ..ContentAnalysis::default()
        };
    }

    let mut frequencies = HashMap::<&str, usize>::new();
    for word in &words {
        *frequencies.entry(word.as_str()).or_default() += 1;
    }
    let unique = frequencies.len();
    let unique_ratio = unique as f32 / words.len() as f32;
    let repeated_ratio = (1.0 - unique_ratio).clamp(0.0, 1.0);
    let link_density = (outgoing_links as f32 / words.len() as f32).clamp(0.0, 1.0);
    let title_words = tokens(title);
    let title_unique = title_words
        .iter()
        .collect::<std::collections::HashSet<_>>()
        .len();
    let title_repetition = if title_words.is_empty() {
        0.0
    } else {
        1.0 - title_unique as f32 / title_words.len() as f32
    };

    let length_quality = (words.len() as f32 / 220.0).sqrt().clamp(0.0, 1.0);
    let uniqueness_quality = unique_ratio.clamp(0.0, 1.0);
    let quality = (length_quality * 0.35 + uniqueness_quality * 0.65)
        * if words.len() < 12 { 0.45 } else { 1.0 };

    let short_content_risk = if words.len() < 8 {
        0.35
    } else if words.len() < 20 {
        0.15
    } else {
        0.0
    };
    let repetition_risk = ((repeated_ratio - 0.25).max(0.0) / 0.60).clamp(0.0, 1.0);
    let link_risk = ((link_density - 0.04).max(0.0) / 0.20).clamp(0.0, 1.0);
    let title_risk = (title_repetition * 0.8).clamp(0.0, 1.0);
    let spam_risk =
        (short_content_risk * 0.25 + repetition_risk * 0.35 + link_risk * 0.30 + title_risk * 0.10)
            .clamp(0.0, 1.0);

    ContentAnalysis {
        quality,
        spam_risk,
        fingerprint: simhash(&words),
        token_count: words.len(),
        unique_token_ratio: unique_ratio,
        link_density,
    }
}

/// 64-bit weighted SimHash of normalized tokens. Fingerprints are useful for fast
/// candidate grouping; near-duplicate decisions must still be validated on text.
pub fn simhash(words: &[String]) -> u64 {
    let mut weights = [0i32; 64];
    for word in words {
        let hash = stable_hash(word.as_bytes());
        for (bit, weight) in weights.iter_mut().enumerate() {
            if (hash >> bit) & 1 == 1 {
                *weight += 1;
            } else {
                *weight -= 1;
            }
        }
    }
    weights
        .iter()
        .enumerate()
        .fold(0u64, |fingerprint, (bit, weight)| {
            if *weight >= 0 {
                fingerprint | (1u64 << bit)
            } else {
                fingerprint
            }
        })
}

fn stable_hash(bytes: &[u8]) -> u64 {
    let mut hash = 0xcbf29ce484222325u64;
    for byte in bytes {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

pub fn hamming_distance(left: u64, right: u64) -> u32 {
    (left ^ right).count_ones()
}

pub fn freshness_score(now: i64, published_at: Option<i64>, half_life_days: f64) -> f32 {
    let Some(published_at) = published_at else {
        return 0.0;
    };
    if published_at > now || !half_life_days.is_finite() || half_life_days <= 0.0 {
        return 0.0;
    }
    let age_days = (now - published_at) as f64 / 86_400.0;
    (2.0_f64.powf(-age_days / half_life_days)).clamp(0.0, 1.0) as f32
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_spam_rank_factor_respects_trust_and_subject_queries() {
        let penalized = legacy_spam_rank_factor(LegacySpamSignals {
            host: "ordinary.ir",
            page_spam: 1.0,
            page_spam_scored: true,
            site_spam: 1.0,
            page_quality: 0.5,
            site_quality: 0.5,
            trusted: false,
            about_subject: false,
        });
        let trusted = legacy_spam_rank_factor(LegacySpamSignals {
            trusted: true,
            ..LegacySpamSignals {
                host: "ordinary.ir",
                page_spam: 1.0,
                page_spam_scored: true,
                site_spam: 1.0,
                page_quality: 0.5,
                site_quality: 0.5,
                trusted: false,
                about_subject: false,
            }
        });
        let subject = legacy_spam_rank_factor(LegacySpamSignals {
            about_subject: true,
            ..LegacySpamSignals {
                host: "ordinary.ir",
                page_spam: 1.0,
                page_spam_scored: true,
                site_spam: 1.0,
                page_quality: 0.5,
                site_quality: 0.5,
                trusted: false,
                about_subject: false,
            }
        });
        assert!(trusted > penalized);
        assert!(subject > penalized);
        assert!(is_known_spam_host("promo-1xbet.example"));
        assert!(!is_known_spam_host("specialis.example"));
        assert!(asks_about_spam_subject("آموزش بک لینک"));
        assert!(!asks_about_spam_subject("آموزش پایتون"));
    }

    #[test]
    fn relevance_is_primary_and_legacy_multipliers_are_applied() {
        let clean_relevant = Signals {
            relevance: 0.9,
            spam_rank_factor: 1.0,
            authority_multiplier: 1.0,
            freshness_multiplier: 1.0,
        }
        .score();
        let weakly_relevant = Signals {
            relevance: 0.2,
            spam_rank_factor: 1.2,
            authority_multiplier: 1.6,
            freshness_multiplier: 1.5,
        }
        .score();
        assert!(clean_relevant > weakly_relevant);
        let boosted = Signals {
            relevance: 0.5,
            spam_rank_factor: 1.0,
            authority_multiplier: 1.5,
            freshness_multiplier: 1.0,
        }
        .score();
        assert!(boosted > 0.5);
    }

    #[test]
    fn spam_penalty_and_non_finite_values_are_safe() {
        let clean = Signals {
            relevance: 0.8,
            spam_rank_factor: 1.0,
            ..Signals::default()
        }
        .score();
        let spam = Signals {
            relevance: 0.8,
            spam_rank_factor: 0.1,
            ..Signals::default()
        }
        .score();
        assert!(spam < clean);
        let bad = Signals {
            relevance: f32::NAN,
            ..Signals::default()
        }
        .score();
        assert!(bad.is_finite());
    }

    #[test]
    fn repeated_low_quality_and_link_heavy_content_has_higher_spam_risk() {
        let ordinary = analyze_content(
            "راهنمای خرید کتاب",
            "این یک متن آزمایشی درباره انتخاب و خرید کتاب با توضیح‌های متنوع و مفید است.",
            2,
        );
        let spammy = analyze_content(
            "خرید خرید خرید خرید",
            "خرید خرید خرید خرید خرید خرید خرید خرید خرید خرید خرید خرید خرید خرید",
            40,
        );
        assert!(spammy.spam_risk > ordinary.spam_risk);
        assert!(ordinary.quality > spammy.quality);
    }

    #[test]
    fn simhash_is_stable_and_near_duplicate_aware() {
        let left_words = tokens("کتاب فارسی برای یادگیری و مطالعه");
        let right_words = tokens("کتاب فارسی برای یادگیری و مطالعه");
        assert_eq!(simhash(&left_words), simhash(&right_words));
        assert_eq!(
            hamming_distance(simhash(&left_words), simhash(&right_words)),
            0
        );
    }

    #[test]
    fn freshness_is_bounded_and_future_dates_do_not_gain_bonus() {
        let now = 100 * 86_400;
        assert_eq!(freshness_score(now, Some(now), 7.0), 1.0);
        assert_eq!(freshness_score(now, Some(now + 100), 7.0), 0.0);
        assert_eq!(freshness_score(now, None, 7.0), 0.0);
        assert!(freshness_score(now, Some(0), 7.0) < 0.01);
    }
}
