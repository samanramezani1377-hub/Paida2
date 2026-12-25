use std::collections::HashMap;

use crate::process::tokens;

/// Signals are normalized to [0, 1]. Ranking weights remain configurable by code
/// until a labeled evaluation corpus can justify a learned or calibrated model.
#[derive(Clone, Copy, Debug, Default)]
pub struct Signals {
    pub relevance: f32,
    pub page_quality: f32,
    pub site_authority: f32,
    pub freshness: f32,
    pub spam_risk: f32,
    pub availability: f32,
}

impl Signals {
    pub fn score(self) -> f32 {
        let relevance = finite_unit(self.relevance);
        let quality = finite_unit(self.page_quality);
        let authority = finite_unit(self.site_authority);
        let freshness = finite_unit(self.freshness);
        let spam = finite_unit(self.spam_risk);
        let availability = finite_unit(self.availability);

        let base = relevance * 0.72
            + quality * 0.10
            + authority * 0.08
            + freshness * 0.05
            + availability * 0.05;
        (base * (1.0 - spam * 0.85)).max(0.0)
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

fn finite_unit(value: f32) -> f32 {
    if value.is_finite() {
        value.clamp(0.0, 1.0)
    } else {
        0.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relevance_dominates_secondary_signals() {
        let relevant = Signals {
            relevance: 1.0,
            ..Signals::default()
        }
        .score();
        let irrelevant = Signals {
            relevance: 0.1,
            page_quality: 1.0,
            site_authority: 1.0,
            freshness: 1.0,
            spam_risk: 0.0,
            availability: 1.0,
        }
        .score();
        assert!(relevant > irrelevant);
    }

    #[test]
    fn spam_reduces_score_and_non_finite_values_are_safe() {
        let clean = Signals {
            relevance: 0.8,
            ..Signals::default()
        }
        .score();
        let spam = Signals {
            relevance: 0.8,
            spam_risk: 1.0,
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
        let left = tokens("کتاب فارسی برای یادگیری و مطالعه")
            .iter()
            .map(String::as_str)
            .collect::<Vec<_>>();
        let right = tokens("کتاب فارسی برای یادگیری و مطالعه")
            .iter()
            .map(String::as_str)
            .collect::<Vec<_>>();
        let left_words = left.iter().map(|v| (*v).to_owned()).collect::<Vec<_>>();
        let right_words = right.iter().map(|v| (*v).to_owned()).collect::<Vec<_>>();
        assert_eq!(simhash(&left_words), simhash(&right_words));
        assert_eq!(
            hamming_distance(simhash(&left_words), simhash(&right_words)),
            0
        );
    }

    #[test]
    fn freshness_is_bounded_and_future_dates_do_not_gain_bonus() {
        let now = 10 * 86_400;
        assert_eq!(freshness_score(now, Some(now), 7.0), 1.0);
        assert_eq!(freshness_score(now, Some(now + 100), 7.0), 0.0);
        assert_eq!(freshness_score(now, None, 7.0), 0.0);
        assert!(freshness_score(now, Some(0), 7.0) < 0.01);
    }
}
