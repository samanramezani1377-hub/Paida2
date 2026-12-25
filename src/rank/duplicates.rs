use crate::process::tokens;

use super::{hamming_distance, simhash};

/// Calculate a 64-bit SimHash over three-token shingles.
/// Short pages are intentionally excluded: they are too collision-prone.
pub fn fingerprint(text: &str) -> Option<u64> {
    let words = tokens(text);
    if words.len() < 50 {
        return None;
    }
    let shingles = words
        .windows(3)
        .map(|window| format!("{}\u{1f}{}\u{1f}{}", window[0], window[1], window[2]))
        .collect::<Vec<_>>();
    Some(simhash(&shingles))
}

/// The default duplicate radius is three differing SimHash bits.
pub fn is_near_duplicate(left: &str, right: &str) -> bool {
    match (fingerprint(left), fingerprint(right)) {
        (Some(left), Some(right)) => hamming_distance(left, right) <= 3,
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn long_text(prefix: &str) -> String {
        (0..60)
            .map(|index| format!("{prefix} واژه{index} درباره جستجوی فارسی و کتاب"))
            .collect::<Vec<_>>()
            .join(" ")
    }

    #[test]
    fn short_documents_are_not_fingerprinted() {
        assert_eq!(fingerprint("این فقط یک متن کوتاه است"), None);
    }

    #[test]
    fn matching_long_documents_are_near_duplicates() {
        let text = long_text("متن");
        assert!(is_near_duplicate(&text, &text));
    }

    #[test]
    fn substantially_different_documents_are_not_near_duplicates() {
        let first = long_text("کتاب");
        let second = long_text("سفر");
        assert!(!is_near_duplicate(&first, &second));
    }
}
