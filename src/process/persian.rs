//! Conservative Persian text analysis for both indexing and query time.
//!
//! The analyzer preserves the surface spelling, adds only high-confidence
//! singular/compound variants to the index, and applies the same stems to queries.

const ZWNJ: char = '\u{200c}';
const PREFIXES: [&str; 2] = ["می", "نمی"];
const SUFFIXES: [&str; 5] = ["ها", "های", "هایی", "تر", "ترین"];
const EXCEPTIONS: [&str; 8] = [
    "تنها",
    "انتها",
    "اشتها",
    "منها",
    "گرانبها",
    "پربها",
    "برای",
    "شدید",
];
const PAST_ROOTS: [&str; 12] = [
    "رفت",
    "کرد",
    "گفت",
    "شد",
    "آمد",
    "دید",
    "داشت",
    "بود",
    "برد",
    "نوشت",
    "گذاشت",
    "خواست",
];
const PRESENT_ROOTS: [&str; 10] = [
    "خوان", "توان", "دان", "دار", "گیر", "کن", "گو", "رو", "آور", "ساز",
];
const PRESENT_ENDINGS: [&str; 9] = ["اند", "ند", "یم", "ید", "ام", "ای", "م", "ی", "د"];
const PAST_ENDINGS: [&str; 5] = ["ند", "یم", "ید", "م", "د"];
const COMPARATIVE_BASES: [&str; 24] = [
    "بزرگ",
    "کوچک",
    "ارزان",
    "گران",
    "سریع",
    "قوی",
    "ضعیف",
    "ساده",
    "جدید",
    "قدیمی",
    "راحت",
    "سخت",
    "آسان",
    "بالا",
    "پایین",
    "سبک",
    "سنگین",
    "بلند",
    "کوتاه",
    "مناسب",
    "مهم",
    "زیبا",
    "دقیق",
    "محبوب",
];
const KNOWN_PLURALS: [(&str, &str); 24] = [
    ("کاربران", "کاربر"),
    ("مشتریان", "مشتری"),
    ("دانشجویان", "دانشجو"),
    ("پزشکان", "پزشک"),
    ("کودکان", "کودک"),
    ("نوزادان", "نوزاد"),
    ("بیماران", "بیمار"),
    ("زنان", "زن"),
    ("مردان", "مرد"),
    ("معلمان", "معلم"),
    ("کارمندان", "کارمند"),
    ("کارگران", "کارگر"),
    ("مدیران", "مدیر"),
    ("مهندسان", "مهندس"),
    ("نویسندگان", "نویسنده"),
    ("بازیگران", "بازیگر"),
    ("بازیکنان", "بازیکن"),
    ("رانندگان", "راننده"),
    ("فروشندگان", "فروشنده"),
    ("درختان", "درخت"),
    ("گیاهان", "گیاه"),
    ("حیوانات", "حیوان"),
    ("محصولات", "محصول"),
    ("خدمات", "خدمت"),
];

fn map_char(ch: char) -> Option<char> {
    Some(match ch {
        'ي' | 'ى' => 'ی',
        'ك' => 'ک',
        'ة' | 'ۀ' => 'ه',
        'أ' | 'إ' | 'ٱ' | 'آ' => 'ا',
        'ؤ' => 'و',
        '۰'..='۹' => char::from(b'0' + (ch as u32 - '۰' as u32) as u8),
        '٠'..='٩' => char::from(b'0' + (ch as u32 - '٠' as u32) as u8),
        '\u{064b}'..='\u{065f}'
        | '\u{0670}'
        | 'ـ'
        | '\u{200e}'
        | '\u{200f}'
        | '\u{00ad}'
        | '\u{feff}' => return None,
        ZWNJ => ZWNJ,
        c if c.is_alphanumeric() => c,
        _ => ' ',
    })
}

fn words(input: &str) -> Vec<String> {
    let cleaned: String = input
        .chars()
        .filter_map(map_char)
        .flat_map(char::to_lowercase)
        .collect();
    let mut result: Vec<String> = Vec::new();
    let mut glue_next = false;
    for raw in cleaned.split_whitespace() {
        let word = raw.trim_matches(ZWNJ);
        if word.is_empty() {
            continue;
        }
        match result.last_mut() {
            Some(last) if glue_next || SUFFIXES.contains(&word) => {
                last.push(ZWNJ);
                last.push_str(word);
            }
            _ => result.push(word.to_owned()),
        }
        glue_next = PREFIXES.contains(&word);
    }
    result
}

fn verb_stem(word: &str) -> Option<String> {
    let (prefix, rest) = if let Some(rest) = word.strip_prefix("نمی") {
        ("نمی", rest)
    } else if let Some(rest) = word.strip_prefix("می") {
        ("می", rest)
    } else {
        ("", word)
    };

    let endings: &[&str] = if prefix.is_empty() {
        &PAST_ENDINGS
    } else {
        &PRESENT_ENDINGS
    };
    endings.iter().find_map(|ending| {
        let root = rest.strip_suffix(ending)?;
        let known = if prefix.is_empty() {
            PAST_ROOTS.contains(&root)
        } else {
            PAST_ROOTS.contains(&root) || PRESENT_ROOTS.contains(&root)
        };
        known.then(|| format!("{prefix}{root}"))
    })
}

fn stem_word(word: &str) -> String {
    let joined = word.replace(ZWNJ, "");
    if EXCEPTIONS.contains(&joined.as_str()) {
        return joined;
    }
    if let Some((_, singular)) = KNOWN_PLURALS.iter().find(|(plural, _)| *plural == joined) {
        return (*singular).to_owned();
    }

    if let Some(stem) = verb_stem(&joined) {
        return stem;
    }

    // Only detach a plural/comparative when the remaining word is long enough
    // and the suffix cannot plausibly be part of a common lexical exception.
    for suffix in ["هایی", "های", "ها", "ترین"] {
        if let Some(base) = joined.strip_suffix(suffix)
            && base.chars().count() >= 3
        {
            return base.to_owned();
        }
    }
    if let Some(base) = joined.strip_suffix("تر")
        && COMPARATIVE_BASES.contains(&base)
    {
        return base.to_owned();
    }
    // Linking yeh in compounds such as راهنمای or هوای; avoid گوشی/ایرانی.
    if let Some(base) = joined.strip_suffix('ی')
        && base.ends_with('ا')
        && base.chars().count() >= 3
    {
        return base.to_owned();
    }
    joined
}

/// Terms for query parsing. The same canonical stem is used for joined and
/// separated prefix/suffix spellings; display text remains untouched.
pub fn query_terms(input: &str) -> Vec<String> {
    words(input)
        .iter()
        .map(|word| stem_word(word))
        .filter(|word| !word.is_empty())
        .collect()
}

/// Canonical stems and compound parts. Preserve each source occurrence for BM25.
pub fn index_stem_text(input: &str) -> String {
    let mut output = Vec::new();
    for word in words(input) {
        let stem = stem_word(&word);
        if !stem.is_empty() {
            output.push(stem.clone());
        }
        if word.contains(ZWNJ) {
            for part in word.split(ZWNJ) {
                if part.is_empty()
                    || PREFIXES.contains(&part)
                    || SUFFIXES.contains(&part)
                    || part == stem.as_str()
                {
                    continue;
                }
                output.push(part.to_owned());
            }
        }
    }
    output.join(" ")
}

/// Surface forms that differ from their canonical stem; preserve term frequency.
pub fn surface_text(input: &str) -> String {
    let mut output = Vec::new();
    for word in words(input) {
        let joined = word.replace(ZWNJ, "");
        if !joined.is_empty() && joined != stem_word(&word) {
            output.push(joined);
        }
    }
    output.join(" ")
}

/// Separate compound parts for the same phrase boosts used by Paida 1.
pub fn compound_parts(input: &str) -> Vec<(String, Vec<String>)> {
    let mut output = Vec::new();
    for word in words(input) {
        let parts: Vec<String> = word
            .split(ZWNJ)
            .filter(|part| !part.is_empty() && !PREFIXES.contains(part) && !SUFFIXES.contains(part))
            .map(str::to_owned)
            .collect();
        if parts.len() > 1 {
            output.push((stem_word(&word), parts));
        }
    }
    output
}

/// Expanded index stream. Deduplicate generated variants within a token only.
pub fn index_text(input: &str) -> String {
    let mut output = Vec::new();
    for word in words(input) {
        let joined = word.replace(ZWNJ, "");
        let stem = stem_word(&word);
        if !joined.is_empty() {
            output.push(joined.clone());
        }
        if !stem.is_empty() && stem != joined {
            output.push(stem.clone());
        }
        if word.contains(ZWNJ) {
            for part in word.split(ZWNJ) {
                if part.is_empty()
                    || PREFIXES.contains(&part)
                    || SUFFIXES.contains(&part)
                    || part == joined.as_str()
                    || part == stem.as_str()
                {
                    continue;
                }
                output.push(part.to_owned());
            }
        }
    }
    output.join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_arabic_letters_and_eastern_digits() {
        assert_eq!(query_terms("كِتاب‌ها ۱۲۳ ٤٥"), ["کتاب", "123", "45"]);
    }

    #[test]
    fn prefix_verbs_match_joined_and_separated_forms() {
        for input in ["می‌روم", "می روم", "میروم"] {
            assert_eq!(query_terms(input), ["میرو"], "{input}");
        }
        assert_eq!(query_terms("می‌خوانند"), ["میخوان"]);
        assert_eq!(query_terms("رفتند"), ["رفت"]);
    }

    #[test]
    fn common_plural_and_comparative_forms_are_stemmed() {
        for input in ["کتاب‌ها", "کتاب ها", "کتابهایی", "کتابهای"] {
            assert_eq!(query_terms(input), ["کتاب"], "{input}");
        }
        assert_eq!(query_terms("محصولات"), ["محصول"]);
        assert_eq!(query_terms("بزرگترین"), ["بزرگ"]);
        assert_eq!(query_terms("کاربران"), ["کاربر"]);
    }

    #[test]
    fn keeps_lexical_exceptions_and_ambiguous_endings() {
        for input in [
            "تنها",
            "برای",
            "گوشی",
            "تهران",
            "ساختمان",
            "کامپیوتر",
            "شدید",
        ] {
            assert_eq!(query_terms(input), [input], "{input}");
        }
    }

    #[test]
    fn surface_and_stem_streams_are_separate_and_compounds_remain_indexed() {
        assert_eq!(surface_text("کاربران کتاب‌ها"), "کاربران کتابها");
        let stems = index_stem_text("کاربران دست‌دوم");
        for term in ["کاربر", "دستدوم", "دست", "دوم"] {
            assert!(stems.split_whitespace().any(|item| item == term));
        }
        assert_eq!(
            compound_parts("دست‌دوم"),
            [(
                "دستدوم".to_owned(),
                vec!["دست".to_owned(), "دوم".to_owned()]
            )]
        );
    }

    #[test]
    fn index_contains_surface_stem_and_compound_parts() {
        let indexed = index_text("کاربران دست‌دوم");
        for term in ["کاربران", "کاربر", "دستدوم", "دست", "دوم"] {
            assert!(indexed.split_whitespace().any(|w| w == term));
        }
    }

    #[test]
    fn repeated_terms_preserve_bm25_frequency() {
        assert_eq!(index_stem_text("کتاب کتاب کتاب"), "کتاب کتاب کتاب");
        assert_eq!(surface_text("کتاب‌ها کتاب‌ها کتاب‌ها"), "کتابها کتابها کتابها");
        assert_eq!(index_text("کتاب‌ها کتاب‌ها"), "کتابها کتاب کتابها کتاب");
        assert_eq!(
            index_stem_text("دست‌دوم دست‌دوم"),
            "دستدوم دست دوم دستدوم دست دوم"
        );
    }
}
