pub mod dates;
pub mod persian;

use std::collections::HashSet;

use scraper::{Html, Selector};
use serde::Serialize;
use url::Url;

#[derive(Clone, Debug, Default, Serialize)]
pub struct ExtractedLink {
    pub url: String,
    pub anchor: String,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct ExtractedMedia {
    pub url: String,
    pub media_type: String,
    pub title: String,
    pub description: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct PageDocument {
    pub title: String,
    pub description: String,
    pub text: String,
    pub canonical_url: Option<String>,
    pub published_at: Option<i64>,
    pub language: String,
    pub links: Vec<ExtractedLink>,
    pub media: Vec<ExtractedMedia>,
}

pub fn decode(body: &[u8], charset: Option<&str>) -> String {
    let encoding = charset
        .and_then(|label| encoding_rs::Encoding::for_label(label.trim().as_bytes()))
        .unwrap_or(encoding_rs::UTF_8);
    encoding.decode_without_bom_handling(body).0.into_owned()
}

pub fn normalize(input: &str) -> String {
    let mut output = String::with_capacity(input.len());
    let mut previous_space = true;
    for ch in input.chars() {
        let mapped = match ch {
            'ي' | 'ى' => 'ی',
            'ك' => 'ک',
            '٠'..='٩' => char::from_u32('0' as u32 + (ch as u32 - '٠' as u32)).unwrap_or(ch),
            '۰'..='۹' => char::from_u32('0' as u32 + (ch as u32 - '۰' as u32)).unwrap_or(ch),
            '\u{200c}' | '\u{200d}' | '\u{feff}' => ' ',
            '\u{064b}'..='\u{065f}' | '\u{0670}' => continue,
            c if c.is_control() => ' ',
            c => c,
        };
        if mapped.is_whitespace() || mapped.is_ascii_punctuation() {
            if !previous_space {
                output.push(' ');
                previous_space = true;
            }
        } else {
            for lower in mapped.to_lowercase() {
                output.push(lower);
            }
            previous_space = false;
        }
    }
    output.trim().to_owned()
}

/// Normalized Persian/Latin query expression shared with the indexing analyzer.
pub fn query_text(input: &str) -> String {
    persian::query_terms(input).join(" ")
}

pub fn tokens(input: &str) -> Vec<String> {
    persian::query_terms(input)
        .into_iter()
        .filter(|token| token.chars().count() <= 64)
        .collect()
}

fn select(selector: &str) -> Selector {
    Selector::parse(selector).expect("static CSS selector must be valid")
}

fn first_attr(document: &Html, selector: &str, attr: &str) -> Option<String> {
    document.select(&select(selector)).find_map(|node| {
        node.value()
            .attr(attr)
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(str::to_owned)
    })
}

fn first_text(document: &Html, selector: &str) -> Option<String> {
    document
        .select(&select(selector))
        .next()
        .map(|node| compact_text(node.text().collect::<Vec<_>>().join(" ").as_str()))
        .filter(|s| !s.is_empty())
}

fn compact_text(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn absolute_http(base: &Url, raw: &str) -> Option<Url> {
    let joined = base.join(raw.trim()).ok()?;
    if !matches!(joined.scheme(), "http" | "https")
        || !joined.username().is_empty()
        || joined.password().is_some()
    {
        return None;
    }
    joined.host_str()?;
    Some(joined)
}

pub fn canonicalize_url(raw: &str) -> Option<String> {
    let mut url = Url::parse(raw).ok()?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return None;
    }
    url.set_fragment(None);
    let retained = url
        .query_pairs()
        .filter(|(key, _)| {
            let k = key.to_ascii_lowercase();
            !k.starts_with("utm_")
                && !matches!(
                    k.as_str(),
                    "fbclid" | "gclid" | "dclid" | "yclid" | "ref_src"
                )
        })
        .map(|(k, v)| (k.into_owned(), v.into_owned()))
        .collect::<Vec<_>>();
    url.set_query(None);
    if !retained.is_empty() {
        url.query_pairs_mut().extend_pairs(retained);
    }
    Some(url.to_string())
}

fn collect_publication_dates(value: &serde_json::Value, output: &mut Vec<String>, depth: usize) {
    if depth > 16 || output.len() >= 64 {
        return;
    }
    match value {
        serde_json::Value::Object(object) => {
            for (key, value) in object {
                let key = key.to_ascii_lowercase();
                if matches!(key.as_str(), "datepublished" | "datecreated" | "uploaddate") {
                    if let Some(date) = value.as_str() {
                        output.push(date.to_owned());
                    }
                }
                if value.is_object() || value.is_array() {
                    collect_publication_dates(value, output, depth + 1);
                }
            }
        }
        serde_json::Value::Array(items) => {
            for item in items.iter().take(100) {
                collect_publication_dates(item, output, depth + 1);
            }
        }
        _ => {}
    }
}

pub fn extract(base: &Url, html: &str) -> PageDocument {
    let document = Html::parse_document(html);
    let title = first_text(&document, "title").unwrap_or_default();
    let description = first_attr(&document, "meta[name='description']", "content")
        .or_else(|| first_attr(&document, "meta[property='og:description']", "content"))
        .unwrap_or_default();
    let canonical_url = first_attr(&document, "link[rel='canonical']", "href")
        .and_then(|raw| absolute_http(base, &raw))
        .and_then(|url| canonicalize_url(url.as_str()));
    let mut date_candidates = Vec::<String>::new();
    for selector in [
        "meta[property='article:published_time'][content]",
        "meta[itemprop='datePublished'][content]",
        "meta[name='date'][content]",
        "meta[name='pubdate'][content]",
        "meta[name='publishdate'][content]",
        "meta[property='og:updated_time'][content]",
        "time[datetime]",
    ] {
        for node in document.select(&select(selector)).take(8) {
            if let Some(value) = node
                .value()
                .attr("content")
                .or_else(|| node.value().attr("datetime"))
            {
                date_candidates.push(value.to_owned());
            }
        }
    }
    for node in document
        .select(&select("script[type='application/ld+json']"))
        .take(12)
    {
        let raw = node.text().collect::<String>();
        if raw.len() > 256 * 1024 {
            continue;
        }
        if let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) {
            collect_publication_dates(&value, &mut date_candidates, 0);
        }
    }
    date_candidates.push(title.clone());
    date_candidates.push(description.clone());
    let published_at = date_candidates
        .iter()
        .find_map(|value| dates::parse_date(value));

    let mut text = first_text(&document, "article")
        .or_else(|| first_text(&document, "main"))
        .or_else(|| first_text(&document, "[role='main']"))
        .unwrap_or_default();
    if text.chars().count() < 160 {
        text = first_text(&document, "body").unwrap_or(text);
    }
    if text.chars().count() > 100_000 {
        text = text.chars().take(100_000).collect();
    }

    let mut links = Vec::new();
    let mut seen_links = HashSet::new();
    for node in document.select(&select("a[href]")).take(500) {
        let Some(raw) = node.value().attr("href") else {
            continue;
        };
        let Some(url) = absolute_http(base, raw) else {
            continue;
        };
        let Some(url) = canonicalize_url(url.as_str()) else {
            continue;
        };
        if seen_links.insert(url.clone()) {
            links.push(ExtractedLink {
                url,
                anchor: compact_text(&node.text().collect::<Vec<_>>().join(" "))
                    .chars()
                    .take(200)
                    .collect(),
            });
        }
    }

    let mut media = Vec::new();
    let mut seen_media = HashSet::new();
    for node in document.select(&select(
        "meta[property='og:image'][content],meta[name='twitter:image'][content]",
    )) {
        if let Some(raw) = node.value().attr("content") {
            if let Some(url) = absolute_http(base, raw).and_then(|u| canonicalize_url(u.as_str())) {
                if seen_media.insert(url.clone()) {
                    media.push(ExtractedMedia {
                        url,
                        media_type: "image".into(),
                        title: title.clone(),
                        description: description.clone(),
                        width: None,
                        height: None,
                    });
                }
            }
        }
    }
    for node in document.select(&select("img[src],img[data-src]")).take(200) {
        let raw = node
            .value()
            .attr("src")
            .or_else(|| node.value().attr("data-src"));
        let Some(raw) = raw else { continue };
        let Some(url) = absolute_http(base, raw).and_then(|u| canonicalize_url(u.as_str())) else {
            continue;
        };
        if seen_media.insert(url.clone()) {
            let width = node.value().attr("width").and_then(|v| v.parse().ok());
            let height = node.value().attr("height").and_then(|v| v.parse().ok());
            if width.is_some_and(|v| v < 32) || height.is_some_and(|v| v < 32) {
                continue;
            }
            media.push(ExtractedMedia {
                url,
                media_type: "image".into(),
                title: node
                    .value()
                    .attr("alt")
                    .unwrap_or(&title)
                    .chars()
                    .take(300)
                    .collect(),
                description: description.clone(),
                width,
                height,
            });
        }
    }

    // Video URLs are metadata only. The crawler never downloads media assets.
    for node in document.select(&select("meta[property='og:video'][content],meta[property='og:video:url'][content],video[src],video source[src]")).take(100) {
        let raw = node.value().attr("content").or_else(|| node.value().attr("src"));
        let Some(raw) = raw else { continue };
        let Some(url) = absolute_http(base, raw).and_then(|u| canonicalize_url(u.as_str())) else { continue };
        if seen_media.insert(url.clone()) {
            media.push(ExtractedMedia {
                url, media_type: "video".into(), title: title.clone(),
                description: description.clone(), width: None, height: None,
            });
        }
    }
    for node in document.select(&select("video[poster]")).take(100) {
        if let Some(raw) = node.value().attr("poster") {
            if let Some(url) = absolute_http(base, raw).and_then(|u| canonicalize_url(u.as_str())) {
                if seen_media.insert(url.clone()) {
                    media.push(ExtractedMedia {
                        url,
                        media_type: "image".into(),
                        title: title.clone(),
                        description: description.clone(),
                        width: None,
                        height: None,
                    });
                }
            }
        }
    }

    let language = document
        .select(&select("html[lang]"))
        .next()
        .and_then(|node| node.value().attr("lang"))
        .unwrap_or("und")
        .to_ascii_lowercase();

    PageDocument {
        title,
        description,
        text,
        canonical_url,
        published_at,
        language,
        links,
        media,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_publication_date_from_meta_and_json_ld_in_the_same_parse() {
        let base = Url::parse("https://example.test/news/1").unwrap();
        let html = r#"<html><head><title>خبر امروز</title>
          <meta property="article:published_time" content="۱۴۰۴-۰۱-۰۲T14:30:00+03:30">
          <script type="application/ld+json">{"@context":"https://schema.org","@type":"NewsArticle","datePublished":"2026-03-20"}</script>
        </head><body><article>متن خبر آزمایشی</article></body></html>"#;
        let page = extract(&base, html);
        assert_eq!(
            page.published_at,
            dates::parse_date("۱۴۰۴-۰۱-۰۲T14:30:00+03:30")
        );
    }

    #[test]
    fn falls_back_to_json_ld_publication_date() {
        let base = Url::parse("https://example.test/news/1").unwrap();
        let html = r#"<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle","datePublished":"2026-03-20"}]}</script>"#;
        assert_eq!(
            extract(&base, html).published_at,
            dates::parse_date("2026-03-20")
        );
    }

    #[test]
    fn normalizes_farsi_arabic_letters_digits_and_half_space() {
        assert_eq!(normalize("كِتاب‌ها ۱۲۳"), "کتاب ها 123");
        assert_eq!(normalize("يک كلمه"), "یک کلمه");
    }

    #[test]
    fn canonical_url_removes_tracking_and_fragment() {
        assert_eq!(
            canonicalize_url("https://example.test/a?utm_source=x&b=2#top").unwrap(),
            "https://example.test/a?b=2"
        );
    }

    #[test]
    fn extracts_page_text_links_and_media_without_fetching_assets() {
        let base = Url::parse("https://example.test/news/1").unwrap();
        let html = r#"<html lang="fa"><head><title>خبر آزمایشی</title><meta name="description" content="توضیح"><meta property="og:image" content="/cover.jpg"></head><body><nav>منو</nav><main><p>این یک متن آزمایشی برای بررسی استخراج محتوا است.</p><a href="/next">صفحه بعد</a><img src="/photo.jpg" alt="عکس خبر" width="640" height="480"></main><script>doNotIndex()</script></body></html>"#;
        let page = extract(&base, html);
        assert_eq!(page.title, "خبر آزمایشی");
        assert!(page.text.contains("متن آزمایشی"));
        assert_eq!(page.links.len(), 1);
        assert_eq!(page.media.len(), 2);
        assert_eq!(page.language, "fa");
        assert_eq!(page.published_at, None);
    }

    #[test]
    fn refuses_unsafe_schemes_in_extracted_links() {
        let base = Url::parse("https://example.test/").unwrap();
        let html =
            r#"<a href="javascript:alert(1)">bad</a><a href="https://example.test/good">good</a>"#;
        assert_eq!(extract(&base, html).links.len(), 1);
    }
}
