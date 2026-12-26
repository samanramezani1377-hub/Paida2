//! Image and video metadata, extracted from pages the one crawler reads.
//! Image binaries are never downloaded or stored; only source URLs and metadata are kept.

use std::net::IpAddr;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use scraper::{Html, Selector};
use serde::{Deserialize, Serialize};
use url::Url;

use crate::extract::normalize_url;

const SCHEMA: &str = "
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pages(
 url TEXT PRIMARY KEY, host TEXT NOT NULL, depth INTEGER NOT NULL,
 state INTEGER NOT NULL DEFAULT 0, last_seen INTEGER NOT NULL DEFAULT 0,
 retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS pages_queue ON pages(state,depth);
CREATE TABLE IF NOT EXISTS images(
 image_url TEXT NOT NULL, page_url TEXT NOT NULL,
 alt TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
 width INTEGER, height INTEGER, last_seen INTEGER NOT NULL,
 index_dirty INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(image_url,page_url)
);
CREATE TABLE IF NOT EXISTS videos(
 video_url TEXT NOT NULL, page_url TEXT NOT NULL,
 title TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
 thumbnail_url TEXT NOT NULL DEFAULT '', duration TEXT NOT NULL DEFAULT '',
 last_seen INTEGER NOT NULL, index_dirty INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(video_url,page_url)
);
CREATE INDEX IF NOT EXISTS videos_page ON videos(page_url);
CREATE TABLE IF NOT EXISTS video_changes(
 id INTEGER PRIMARY KEY AUTOINCREMENT, producer TEXT NOT NULL, record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS images_url ON images(image_url);
CREATE INDEX IF NOT EXISTS images_page ON images(page_url);
CREATE TABLE IF NOT EXISTS changes(
 id INTEGER PRIMARY KEY AUTOINCREMENT, producer TEXT NOT NULL,
 record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS imports(
 producer TEXT NOT NULL, version INTEGER NOT NULL,
 checksum TEXT NOT NULL, imported_at INTEGER NOT NULL,
 records INTEGER NOT NULL,
 PRIMARY KEY(producer,version)
);
CREATE TABLE IF NOT EXISTS producer_state(
 producer TEXT PRIMARY KEY, last_version INTEGER NOT NULL DEFAULT 0
);
";

/// Media data lives in the same data directory as everything else.
pub fn default_data_root(search_data: &Path) -> PathBuf {
    search_data.to_path_buf()
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct ImageRecord {
    pub image_url: String,
    pub page_url: String,
    pub alt: String,
    pub title: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub last_seen: i64,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct VideoRecord {
    pub video_url: String,
    pub page_url: String,
    pub title: String,
    pub description: String,
    pub thumbnail_url: String,
    pub duration: String,
    pub last_seen: i64,
}

pub fn db_path(data: &Path) -> PathBuf {
    data.join("images").join("images.db")
}

pub(crate) fn open(data: &Path) -> Result<Connection> {
    let dir = data.join("images");
    std::fs::create_dir_all(&dir)
        .with_context(|| format!("creating image data directory {}", dir.display()))?;
    let db_path = dir.join("images.db");
    let c = Connection::open(&db_path)
        .with_context(|| format!("opening image metadata database {}", db_path.display()))?;
    c.busy_timeout(Duration::from_secs(10))?;
    c.execute_batch(SCHEMA)?;
    let has_retry_at: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('pages') WHERE name='retry_at')",
        [],
        |r| r.get(0),
    )?;
    if !has_retry_at {
        c.execute(
            "ALTER TABLE pages ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0",
            [],
        )?;
    }
    let has_index_dirty: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('images') WHERE name='index_dirty')",
        [],
        |r| r.get(0),
    )?;
    if !has_index_dirty {
        c.execute(
            "ALTER TABLE images ADD COLUMN index_dirty INTEGER NOT NULL DEFAULT 1",
            [],
        )?;
    }
    let videos_have_index_dirty: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('videos') WHERE name='index_dirty')",
        [],
        |r| r.get(0),
    )?;
    if !videos_have_index_dirty {
        c.execute(
            "ALTER TABLE videos ADD COLUMN index_dirty INTEGER NOT NULL DEFAULT 1",
            [],
        )?;
    }
    // The media worker checks for pending rows frequently. Partial indexes
    // keep the no-op path proportional to queued work instead of scanning the
    // complete media tables on every poll.
    c.execute_batch(
        "CREATE INDEX IF NOT EXISTS images_dirty_queue
             ON images(last_seen) WHERE index_dirty=1;
         CREATE INDEX IF NOT EXISTS videos_dirty_queue
             ON videos(last_seen) WHERE index_dirty=1;
         CREATE INDEX IF NOT EXISTS pages_due
             ON pages(state,retry_at,depth);",
    )?;
    Ok(c)
}

fn selector(s: &str) -> Selector {
    Selector::parse(s).expect("static selector")
}

fn dimension(v: Option<&str>) -> Option<u32> {
    v.and_then(|s| s.trim().trim_end_matches("px").parse::<u32>().ok())
        .filter(|n| *n > 0 && *n <= 100_000)
}

fn public_web_url(url: &Url) -> bool {
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
        || !matches!(url.port_or_known_default(), Some(80 | 443))
    {
        return false;
    }
    let Some(host) = url.host_str() else {
        return false;
    };
    let host = host.to_ascii_lowercase();
    if host == "localhost"
        || host.ends_with(".localhost")
        || host.ends_with(".local")
        || host.ends_with(".internal")
        || host.ends_with(".lan")
    {
        return false;
    }
    if let Ok(ip) = host.parse::<IpAddr>() {
        return crate::fetch::is_public(ip);
    }
    true
}

fn safe_http_url(base: &Url, raw: &str) -> Option<String> {
    let raw = raw.trim();
    // Media URLs are metadata, not payload containers. In particular, some
    // sites expose an entire base64-encoded SVG document as an HTTP path.
    // Keep extraction bounded and reject these pathological URLs early.
    if raw.is_empty()
        || raw.len() > 4096
        || raw.starts_with("data:")
        || raw.starts_with("javascript:")
    {
        return None;
    }
    let mut u = base.join(raw).ok()?;
    if !public_web_url(&u) {
        return None;
    }
    u = normalize_url(u);
    let normalized = u.to_string();
    (normalized.len() <= 4096).then_some(normalized)
}

fn parse_srcset(value: &str) -> Vec<&str> {
    value
        .split(',')
        .filter_map(|part| part.split_whitespace().next())
        .filter(|s| !s.is_empty())
        .collect()
}

fn extract_records(page_url: &Url, html: &str, seen: i64) -> Vec<ImageRecord> {
    let doc = Html::parse_document(html);
    let page_title = doc
        .select(&selector("title"))
        .next()
        .map(|n| {
            n.text()
                .collect::<String>()
                .trim()
                .chars()
                .take(500)
                .collect::<String>()
        })
        .unwrap_or_default();
    let mut out = Vec::new();
    let mut unique = std::collections::BTreeSet::new();
    let mut add =
        |raw: &str, alt: String, title: String, width: Option<u32>, height: Option<u32>| {
            if let Some(image_url) = safe_http_url(page_url, raw)
                && !is_decorative_image_url(&image_url, width, height)
                && unique.insert(image_url.clone())
            {
                out.push(ImageRecord {
                    image_url,
                    page_url: page_url.to_string(),
                    alt,
                    title,
                    width,
                    height,
                    last_seen: seen,
                });
            }
        };
    for img in doc.select(&selector(
        "img[src], img[data-src], img[data-original], img[srcset]",
    )) {
        let v = img.value();
        let alt: String = v
            .attr("alt")
            .unwrap_or("")
            .trim()
            .chars()
            .take(500)
            .collect();
        let title: String = v
            .attr("title")
            .unwrap_or(&page_title)
            .trim()
            .chars()
            .take(500)
            .collect();
        let width = dimension(v.attr("width"));
        let height = dimension(v.attr("height"));
        if let Some(src) = v
            .attr("src")
            .or_else(|| v.attr("data-src"))
            .or_else(|| v.attr("data-original"))
        {
            add(src, alt.clone(), title.clone(), width, height);
        }
        if let Some(srcset) = v.attr("srcset")
            && let Some(src) = parse_srcset(srcset).last()
        {
            add(src, alt, title, width, height);
        }
    }
    for meta in doc.select(&selector(
        "meta[property='og:image'][content], meta[name='twitter:image'][content]",
    )) {
        if let Some(src) = meta.value().attr("content") {
            add(src, String::new(), page_title.clone(), None, None);
        }
    }
    out
}

pub(crate) fn is_video_media_url(raw: &str) -> bool {
    let parsed = Url::parse(raw).ok();
    let path = parsed
        .as_ref()
        .map(|url| url.path().to_ascii_lowercase())
        .unwrap_or_else(|| {
            raw.split(['?', '#'])
                .next()
                .unwrap_or(raw)
                .to_ascii_lowercase()
        });
    let filename = path.rsplit('/').next().unwrap_or("");
    let extension = filename.rsplit_once('.').map(|(_, ext)| ext).unwrap_or("");
    match extension {
        "mp4" | "webm" | "m4v" | "mov" | "ogv" | "m3u8" | "mpd" | "flv" => true,
        "mp3" | "m4a" | "aac" | "wav" | "opus" | "flac" | "ogg" | "html" | "htm" | "webp" => false,
        _ => {
            let Some(url) = parsed else { return false };
            let host = url.host_str().unwrap_or("").to_ascii_lowercase();
            let provider = [
                "youtube.com",
                "youtu.be",
                "aparat.com",
                "vimeo.com",
                "dailymotion.com",
                "namasha.com",
                "telewebion.com",
            ]
            .iter()
            .any(|domain| host == *domain || host.ends_with(&format!(".{domain}")));
            provider && path.len() > 1
        }
    }
}

fn is_decorative_image_url(raw: &str, width: Option<u32>, height: Option<u32>) -> bool {
    let path = Url::parse(raw)
        .map(|url| url.path().to_ascii_lowercase())
        .unwrap_or_default();
    let decorative = [
        "logo",
        "favicon",
        "avatar",
        "badge",
        "trustseal",
        "enamad",
        "pixel",
        "spacer",
        "placeholder",
        "loading",
        "sprite",
    ];
    decorative.iter().any(|token| path.contains(token))
        || matches!((width, height), (Some(w), Some(h)) if w < 96 || h < 72 || w.saturating_mul(h) < 10_000)
}

fn extract_video_records(page_url: &Url, html: &str, seen: i64) -> Vec<VideoRecord> {
    let doc = Html::parse_document(html);
    let mut out = Vec::new();
    let mut unique = std::collections::BTreeSet::new();
    let page_title = doc
        .select(&selector("title"))
        .next()
        .map(|n| n.text().collect::<String>().trim().to_string())
        .unwrap_or_default();
    let page_desc = doc
        .select(&selector(
            "meta[name='description'][content],meta[property='og:description'][content]",
        ))
        .next()
        .and_then(|n| n.value().attr("content"))
        .unwrap_or("")
        .trim()
        .to_string();
    let page_thumb = doc
        .select(&selector(
            "meta[property='og:image'][content],meta[name='twitter:image'][content]",
        ))
        .next()
        .and_then(|n| n.value().attr("content"))
        .unwrap_or("")
        .to_string();
    let mut add =
        |raw: &str, title: String, description: String, thumb: String, duration: String| {
            if !is_video_media_url(raw) {
                return;
            }
            if page_url.path() == "/"
                && title.trim() == page_title.trim()
                && description.trim() == page_desc.trim()
            {
                return;
            }
            if let Some(video_url) = safe_http_url(page_url, raw) {
                let thumbnail_source = if thumb.is_empty() {
                    page_thumb.as_str()
                } else {
                    thumb.as_str()
                };
                let thumbnail_url = if thumbnail_source.is_empty() {
                    String::new()
                } else {
                    safe_http_url(page_url, thumbnail_source).unwrap_or_default()
                };
                if unique.insert(video_url.clone()) {
                    out.push(VideoRecord {
                        video_url,
                        page_url: page_url.to_string(),
                        title: title.chars().take(500).collect(),
                        description: description.chars().take(2000).collect(),
                        thumbnail_url,
                        duration: duration.chars().take(64).collect(),
                        last_seen: seen,
                    });
                }
            }
        };
    for node in doc.select(&selector("video[src],video source[src]")) {
        if let Some(raw) = node.value().attr("src") {
            add(
                raw,
                node.value()
                    .attr("title")
                    .or_else(|| node.value().attr("aria-label"))
                    .unwrap_or(&page_title)
                    .to_string(),
                page_desc.clone(),
                String::new(),
                String::new(),
            );
        }
    }
    for node in doc.select(&selector("iframe[src]")) {
        if let Some(raw) = node.value().attr("src") {
            let host = page_url
                .join(raw)
                .ok()
                .and_then(|u| u.host_str().map(str::to_ascii_lowercase))
                .unwrap_or_default();
            if [
                "youtube.com",
                "youtu.be",
                "aparat.com",
                "vimeo.com",
                "dailymotion.com",
                "namasha.com",
                "telewebion.com",
            ]
            .iter()
            .any(|d| host == *d || host.ends_with(&format!(".{d}")))
            {
                add(
                    raw,
                    node.value()
                        .attr("title")
                        .unwrap_or(&page_title)
                        .to_string(),
                    page_desc.clone(),
                    String::new(),
                    String::new(),
                );
            }
        }
    }
    for node in doc.select(&selector("meta[property='og:video'][content],meta[property='og:video:url'][content],meta[name='twitter:player:stream'][content]")){if let Some(raw)=node.value().attr("content"){add(raw,page_title.clone(),page_desc.clone(),String::new(),String::new());}}
    for script in doc.select(&selector("script[type='application/ld+json']")) {
        let raw = script.text().collect::<String>();
        let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
            continue;
        };
        fn collect(v: &serde_json::Value, out: &mut Vec<(String, String, String, String, String)>) {
            match v {
                serde_json::Value::Array(a) => {
                    for x in a {
                        collect(x, out)
                    }
                }
                serde_json::Value::Object(m) => {
                    let yes = m.get("@type").is_some_and(|t| {
                        t.as_str()
                            .is_some_and(|s| s.eq_ignore_ascii_case("VideoObject"))
                            || t.as_array().is_some_and(|a| {
                                a.iter().any(|x| {
                                    x.as_str()
                                        .is_some_and(|s| s.eq_ignore_ascii_case("VideoObject"))
                                })
                            })
                    });
                    if yes {
                        let get =
                            |k: &str| m.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string();
                        let thumb = m
                            .get("thumbnailUrl")
                            .and_then(|x| {
                                x.as_str()
                                    .or_else(|| x.as_array().and_then(|a| a.first()?.as_str()))
                            })
                            .unwrap_or("")
                            .to_string();
                        let url = if get("contentUrl").is_empty() {
                            get("embedUrl")
                        } else {
                            get("contentUrl")
                        };
                        if !url.is_empty() {
                            out.push((
                                url,
                                get("name"),
                                get("description"),
                                thumb,
                                get("duration"),
                            ));
                        }
                    }
                    if let Some(g) = m.get("@graph") {
                        collect(g, out);
                    }
                }
                _ => {}
            }
        }
        let mut found = Vec::new();
        collect(&value, &mut found);
        for (url, title, desc, thumb, duration) in found {
            add(
                &url,
                if title.is_empty() {
                    page_title.clone()
                } else {
                    title
                },
                if desc.is_empty() {
                    page_desc.clone()
                } else {
                    desc
                },
                thumb,
                duration,
            );
        }
    }
    out
}

fn save_video_record(c: &Connection, r: &VideoRecord) -> Result<()> {
    c.execute("INSERT INTO videos(video_url,page_url,title,description,thumbnail_url,duration,last_seen) VALUES(?1,?2,?3,?4,?5,?6,?7) ON CONFLICT(video_url,page_url) DO UPDATE SET title=excluded.title,description=excluded.description,thumbnail_url=excluded.thumbnail_url,duration=excluded.duration,last_seen=excluded.last_seen,index_dirty=1",params![r.video_url,r.page_url,r.title,r.description,r.thumbnail_url,r.duration,r.last_seen])?;
    Ok(())
}

fn save_record(c: &Connection, record: &ImageRecord) -> Result<()> {
    c.execute(
        "INSERT INTO images(image_url,page_url,alt,title,width,height,last_seen) VALUES(?1,?2,?3,?4,?5,?6,?7)
         ON CONFLICT(image_url,page_url) DO UPDATE SET alt=excluded.alt,title=excluded.title,width=excluded.width,height=excluded.height,last_seen=excluded.last_seen,index_dirty=1",
        params![record.image_url, record.page_url, record.alt, record.title, record.width, record.height, record.last_seen])?;
    Ok(())
}

/// Media found on one page.
#[derive(Default)]
pub struct PageMedia {
    images: Vec<ImageRecord>,
    videos: Vec<VideoRecord>,
}

pub fn extract_media(page_url: &Url, html: &str, seen: i64) -> PageMedia {
    PageMedia {
        images: extract_records(page_url, html, seen),
        videos: extract_video_records(page_url, html, seen),
    }
}

/// Writes a batch in one transaction. An unchanged record only gets a new
/// `last_seen`, so it is not indexed again.
pub fn save_media(c: &Connection, batch: &[PageMedia]) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    for media in batch {
        for r in &media.images {
            let same = tx.execute(
                "UPDATE images SET last_seen=?7 WHERE image_url=?1 AND page_url=?2
                 AND alt=?3 AND title=?4 AND width IS ?5 AND height IS ?6",
                params![
                    r.image_url,
                    r.page_url,
                    r.alt,
                    r.title,
                    r.width,
                    r.height,
                    r.last_seen
                ],
            )?;
            if same == 0 {
                save_record(&tx, r)?;
            }
        }
        for r in &media.videos {
            let same = tx.execute(
                "UPDATE videos SET last_seen=?7 WHERE video_url=?1 AND page_url=?2
                 AND title=?3 AND description=?4 AND thumbnail_url=?5 AND duration=?6",
                params![
                    r.video_url,
                    r.page_url,
                    r.title,
                    r.description,
                    r.thumbnail_url,
                    r.duration,
                    r.last_seen
                ],
            )?;
            if same == 0 {
                save_video_record(&tx, r)?;
            }
        }
    }
    tx.commit()?;
    Ok(())
}

#[derive(Clone, Debug, Serialize)]
pub struct ImageHit {
    pub image_url: String,
    pub page_url: String,
    pub alt: String,
    pub title: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub last_seen: i64,
}

pub fn search(data: &Path, search_data: &Path, query: &str, page: usize) -> Result<Vec<ImageHit>> {
    crate::media_index::search_images(data, search_data, query, page)
}

#[derive(Clone, Debug, Serialize)]
pub struct VideoHit {
    pub video_url: String,
    pub page_url: String,
    pub title: String,
    pub description: String,
    pub thumbnail_url: String,
    pub duration: String,
    pub last_seen: i64,
}

pub fn search_videos(
    data: &Path,
    search_data: &Path,
    query: &str,
    page: usize,
) -> Result<Vec<VideoHit>> {
    crate::media_index::search_videos(data, search_data, query, page)
}

pub fn ensure_initialized(data: &Path) -> Result<()> {
    drop(open(data)?);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saved_media_is_searchable_and_unchanged_media_is_not_reindexed() {
        let base = std::env::temp_dir().join(format!("paida-media-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        let c = open(&base).unwrap();
        let page = Url::parse("https://example.ir/news/1").unwrap();
        let html =
            r#"<title>گزارش سفر</title><img src="/a.jpg" alt="عکس سفر" width="640" height="480">"#;
        save_media(&c, &[extract_media(&page, html, 100)]).unwrap();
        crate::media_index::initialize(&base).unwrap();
        crate::media_index::process_pending(&base).unwrap();
        let _store = crate::store::Store::open(&base).unwrap();
        assert_eq!(search(&base, &base, "سفر", 0).unwrap().len(), 1);
        save_media(&c, &[extract_media(&page, html, 200)]).unwrap();
        let dirty: i64 = c
            .query_row("SELECT COUNT(*) FROM images WHERE index_dirty=1", [], |r| {
                r.get(0)
            })
            .unwrap();
        assert_eq!(dirty, 0);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn extracts_image_metadata_without_fetching_assets() {
        let base = Url::parse("https://example.ir/news/1").unwrap();
        let html = r#"<img src="/a.jpg" alt="عکس خبر" width="640" height="480"><img src="data:image/png;base64,xx"><meta property="og:image" content="https://cdn.example.ir/b.jpg">"#;
        let found = extract_records(&base, html, 10);
        assert_eq!(found.len(), 2);
        assert!(
            found
                .iter()
                .any(|r| r.alt == "عکس خبر" && r.width == Some(640))
        );
    }
    #[test]
    fn srcset_selects_largest_candidate_and_rejects_unsafe_urls() {
        assert_eq!(
            parse_srcset("/a.jpg 320w, /b.jpg 640w"),
            vec!["/a.jpg", "/b.jpg"]
        );
        let base = Url::parse("https://example.ir/").unwrap();
        assert!(safe_http_url(&base, "javascript:alert(1)").is_none());
        assert!(safe_http_url(&base, "data:image/png,abc").is_none());
        assert!(
            safe_http_url(&base, &format!("https://example.ir/{}", "a".repeat(5000))).is_none()
        );
    }
}

#[cfg(test)]
mod video_tests {
    use super::*;

    #[test]
    fn media_extraction_uses_page_context_and_rejects_decorative_assets() {
        let page = Url::parse("https://example.ir/book/guide").unwrap();
        let html = r#"<title>راهنمای خرید کتاب</title>
            <img src="/book-cover.jpg" alt="جلد کتاب" width="640" height="480">
            <img src="/assets/logo.svg" width="600" height="200">
            <img src="/assets/tiny.gif" width="16" height="16">"#;
        let records = extract_records(&page, html, 123);
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].title, "راهنمای خرید کتاب");
        assert_eq!(records[0].alt, "جلد کتاب");
    }

    #[test]
    fn video_extraction_rejects_audio_and_generic_homepage_media() {
        let page = Url::parse("https://example.ir/").unwrap();
        let html = r#"<title>صفحه اصلی</title>
            <meta name="description" content="معرفی عمومی سایت">
            <meta property="og:image" content="https://cdn.example.ir/home-preview.jpg">
            <video src="/podcast.mp3"></video>
            <video src="/generic-home-video.mp4"></video>
            <video src="/course-intro.mp4" title="معرفی دوره آموزشی"></video>"#;
        let records = extract_video_records(&page, html, 123);
        assert_eq!(records.len(), 1);
        assert!(records[0].video_url.ends_with("/course-intro.mp4"));
        assert_eq!(records[0].title, "معرفی دوره آموزشی");
        assert_eq!(
            records[0].thumbnail_url,
            "https://cdn.example.ir/home-preview.jpg"
        );
    }

    #[test]
    fn video_url_validation_accepts_streams_and_rejects_audio_or_documents() {
        assert!(is_video_media_url("https://cdn.example.ir/video.mp4"));
        assert!(is_video_media_url("/media/stream.m3u8"));
        assert!(is_video_media_url("https://www.youtube.com/embed/abc123"));
        assert!(!is_video_media_url("https://cdn.example.ir/audio.mp3"));
        assert!(!is_video_media_url("https://cdn.example.ir/page.html"));
        assert!(!is_video_media_url("https://cdn.example.ir/thumb.webp"));
    }
    #[test]
    fn extracts_native_and_schema_video_metadata_without_downloading_media() {
        let page = Url::parse("https://media.example.ir/watch/1").unwrap();
        let html = r#"<title>آموزش کتاب</title><meta name="description" content="توضیحات ویدیو"><video><source src="/media/lesson.mp4"></video><script type="application/ld+json">{"@type":"VideoObject","name":"آموزش کتاب","description":"شرح ویدیو","contentUrl":"https://cdn.example.ir/lesson.mp4","thumbnailUrl":"https://cdn.example.ir/thumb.jpg","duration":"PT5M"}</script>"#;
        let records = extract_video_records(&page, html, 123);
        assert_eq!(records.len(), 2);
        assert!(
            records
                .iter()
                .any(|r| r.video_url.ends_with("/lesson.mp4") && r.duration == "PT5M")
        );
        assert!(records.iter().all(|r| r.page_url == page.as_str()));
    }
}
