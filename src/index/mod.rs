use std::{
    path::Path,
    sync::Mutex,
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result, bail};
use tantivy::{
    Index, IndexReader, IndexWriter, TantivyDocument, Term,
    collector::TopDocs,
    doc,
    query::{BooleanQuery, Occur, Query, QueryParser, TermQuery},
    schema::{FAST, Field, IndexRecordOption, STORED, STRING, Schema, TEXT, Value},
};

use crate::{
    process::{persian::index_text, query_text},
    rank::{
        Signals, analyze_content, duplicates::fingerprint as duplicate_fingerprint,
        freshness_score, hamming_distance,
    },
    storage::{PendingMedia, PendingPage, Storage},
};

#[derive(Clone, Debug, serde::Serialize)]
pub struct SearchHit {
    pub url: String,
    pub host: String,
    pub title: String,
    pub description: String,
    pub published_at: Option<i64>,
    pub score: f32,
}

#[derive(Clone, Debug, serde::Serialize)]
pub struct MediaHit {
    pub media_url: String,
    pub page_url: String,
    pub media_type: String,
    pub host: String,
    pub title: String,
    pub description: String,
    pub width: Option<u64>,
    pub height: Option<u64>,
    pub score: f32,
}

#[derive(Clone, Copy)]
struct Fields {
    doc_id: Field,
    url: Field,
    host: Field,
    title: Field,
    title_display: Field,
    description: Field,
    description_display: Field,
    body: Field,
    kind: Field,
    page_url: Field,
    media_type: Field,
    width: Field,
    height: Field,
    quality: Field,
    spam_risk: Field,
    duplicate_fingerprint: Field,
    published_at: Field,
    news_flag: Field,
}

pub struct SearchIndex {
    index: Index,
    reader: IndexReader,
    writer: Mutex<IndexWriter>,
    fields: Fields,
    rebuild_required: bool,
}

impl SearchIndex {
    pub fn open(path: &Path, writer_memory_bytes: usize) -> Result<Self> {
        std::fs::create_dir_all(path)
            .with_context(|| format!("could not create index directory {}", path.display()))?;
        let (schema, fields) = schema();
        let required_fields = [
            "doc_id",
            "url",
            "host",
            "title",
            "description",
            "body",
            "kind",
            "page_url",
            "media_type",
            "width",
            "height",
            "published_at",
            "news_flag",
        ];

        let mut rebuild_required = true;
        let index = if path.join("meta.json").exists() {
            match Index::open_in_dir(path) {
                Ok(opened)
                    if required_fields
                        .iter()
                        .all(|name| opened.schema().get_field(name).is_ok()) =>
                {
                    rebuild_required = false;
                    opened
                }
                _ => {
                    // Index files are a local projection of Paida2's own DB.
                    // Preserve the stale directory for inspection, then rebuild in a clean path.
                    let suffix = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or_default()
                        .as_secs();
                    let stale = path.with_file_name(format!(
                        "{}.obsolete-{suffix}",
                        path.file_name()
                            .and_then(|name| name.to_str())
                            .unwrap_or("index")
                    ));
                    std::fs::rename(path, &stale).with_context(|| {
                        format!("could not isolate incompatible index at {}", path.display())
                    })?;
                    std::fs::create_dir_all(path)?;
                    let replacement = Index::create_in_dir(path, schema)
                        .context("could not create replacement Paida2 index")?;
                    if let Err(error) = std::fs::remove_dir_all(&stale) {
                        tracing::warn!(path = %stale.display(), %error, "could not remove obsolete derived index");
                    }
                    replacement
                }
            }
        } else {
            // A partial index directory can be left by a process killed during creation.
            if path.exists() {
                let mut entries = std::fs::read_dir(path)?;
                if entries.next().is_some() {
                    let suffix = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or_default()
                        .as_secs();
                    let stale = path.with_file_name(format!(
                        "{}.partial-{suffix}",
                        path.file_name()
                            .and_then(|name| name.to_str())
                            .unwrap_or("index")
                    ));
                    std::fs::rename(path, &stale)?;
                    std::fs::create_dir_all(path)?;
                    if let Err(error) = std::fs::remove_dir_all(&stale) {
                        tracing::warn!(path = %stale.display(), %error, "could not remove partial derived index");
                    }
                }
            } else {
                std::fs::create_dir_all(path)?;
            }
            Index::create_in_dir(path, schema).context("could not create Paida2 search index")?
        };
        let reader = index.reader().context("could not open index reader")?;
        let writer = index
            .writer_with_num_threads(1, writer_memory_bytes)
            .context("could not create bounded single-thread index writer")?;
        Ok(Self {
            index,
            reader,
            writer: Mutex::new(writer),
            fields,
            rebuild_required,
        })
    }

    pub fn rebuild_required(&self) -> bool {
        self.rebuild_required
    }

    /// Index pages and media from one storage batch and one Tantivy commit.
    /// Source records are marked indexed only after the commit is visible to readers.
    pub fn index_pending(&self, storage: &Storage, limit: usize, now: i64) -> Result<usize> {
        let pages = storage.pending_pages(limit)?;
        let media = storage.pending_media(limit)?;
        if pages.is_empty() && media.is_empty() {
            return Ok(0);
        }

        let mut writer = self
            .writer
            .lock()
            .map_err(|_| anyhow::anyhow!("index writer mutex poisoned"))?;
        let mut page_urls = Vec::with_capacity(pages.len());
        for page in &pages {
            add_page(&mut writer, self.fields, page)?;
            page_urls.push(page.url.clone());
        }

        let mut media_ids = Vec::with_capacity(media.len());
        for item in &media {
            add_media(&mut writer, self.fields, item)?;
            media_ids.push(item.id);
        }

        writer.commit().context("could not commit index batch")?;
        self.reader
            .reload()
            .context("could not refresh index reader")?;

        storage.mark_indexed(&page_urls, now)?;
        storage.mark_media_indexed(&media_ids, now)?;
        Ok(page_urls.len() + media_ids.len())
    }

    pub fn search(&self, raw_query: &str, offset: usize, limit: usize) -> Result<Vec<SearchHit>> {
        let query = query_text(raw_query);
        if query.is_empty() {
            return Ok(Vec::new());
        }

        let searcher = self.reader.searcher();
        let parser = QueryParser::for_index(
            &self.index,
            vec![self.fields.title, self.fields.description, self.fields.body],
        );
        let parsed = parser.parse_query(&query).context("invalid search query")?;
        let page_kind = TermQuery::new(
            Term::from_field_text(self.fields.kind, "page"),
            IndexRecordOption::Basic,
        );
        let combined = BooleanQuery::new(vec![
            (Occur::Must, parsed),
            (Occur::Must, Box::new(page_kind) as Box<dyn Query>),
        ]);
        let candidate_limit = offset
            .saturating_add(limit.clamp(1, 100).saturating_mul(5))
            .clamp(1, 5_000);
        let candidates = searcher.search(
            &combined,
            &TopDocs::with_limit(candidate_limit).order_by_score(),
        )?;
        let max_score = candidates
            .first()
            .map(|(score, _)| *score)
            .unwrap_or(1.0)
            .max(0.0001);
        let mut seen_fingerprints = Vec::<u64>::new();
        let mut ranked = Vec::<(f32, SearchHit)>::with_capacity(candidates.len());

        for (relevance, address) in candidates {
            let document: TantivyDocument = searcher.doc(address)?;
            if let Some(fingerprint) = document
                .get_first(self.fields.duplicate_fingerprint)
                .and_then(|value| value.as_u64())
            {
                if seen_fingerprints
                    .iter()
                    .any(|seen| hamming_distance(*seen, fingerprint) <= 3)
                {
                    continue;
                }
                seen_fingerprints.push(fingerprint);
            }
            let quality = document
                .get_first(self.fields.quality)
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0) as f32;
            let spam = document
                .get_first(self.fields.spam_risk)
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0) as f32;
            let score = Signals {
                relevance: (relevance / max_score).clamp(0.0, 1.0),
                page_quality: quality,
                site_authority: 0.0,
                freshness: 0.0,
                spam_risk: spam,
                availability: 1.0,
            }
            .score();
            let url = stored_text(&document, self.fields.url).unwrap_or_default();
            if url.is_empty() {
                continue;
            }
            ranked.push((
                score,
                SearchHit {
                    url,
                    host: stored_text(&document, self.fields.host).unwrap_or_default(),
                    title: stored_text(&document, self.fields.title_display).unwrap_or_default(),
                    description: stored_text(&document, self.fields.description_display)
                        .unwrap_or_default(),
                    published_at: document
                        .get_first(self.fields.published_at)
                        .and_then(|value| value.as_i64()),
                    score,
                },
            ));
        }

        ranked.sort_by(|left, right| {
            right
                .0
                .total_cmp(&left.0)
                .then_with(|| left.1.url.cmp(&right.1.url))
        });
        Ok(ranked
            .into_iter()
            .skip(offset.min(5_000))
            .take(limit.clamp(1, 100))
            .map(|(_, hit)| hit)
            .collect())
    }

    pub fn search_news(
        &self,
        raw_query: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<Vec<SearchHit>> {
        let query = query_text(raw_query);
        if query.is_empty() {
            return Ok(Vec::new());
        }
        let searcher = self.reader.searcher();
        let parser = QueryParser::for_index(
            &self.index,
            vec![self.fields.title, self.fields.description, self.fields.body],
        );
        let parsed = parser.parse_query(&query).context("invalid news query")?;
        let page_kind = TermQuery::new(
            Term::from_field_text(self.fields.kind, "page"),
            IndexRecordOption::Basic,
        );
        let news_flag = TermQuery::new(
            Term::from_field_text(self.fields.news_flag, "yes"),
            IndexRecordOption::Basic,
        );
        let combined = BooleanQuery::new(vec![
            (Occur::Must, parsed),
            (Occur::Must, Box::new(page_kind) as Box<dyn Query>),
            (Occur::Must, Box::new(news_flag) as Box<dyn Query>),
        ]);
        let candidate_limit = offset
            .saturating_add(limit.clamp(1, 100).saturating_mul(5))
            .clamp(1, 5_000);
        let candidates = searcher.search(
            &combined,
            &TopDocs::with_limit(candidate_limit).order_by_score(),
        )?;
        let max_score = candidates
            .first()
            .map(|(score, _)| *score)
            .unwrap_or(1.0)
            .max(0.0001);
        let mut seen_fingerprints = Vec::<u64>::new();
        let mut ranked = Vec::<(f32, SearchHit)>::with_capacity(candidates.len());

        for (relevance, address) in candidates {
            let document: TantivyDocument = searcher.doc(address)?;
            let Some(published_at) = document
                .get_first(self.fields.published_at)
                .and_then(|value| value.as_i64())
            else {
                continue;
            };
            if let Some(fingerprint) = document
                .get_first(self.fields.duplicate_fingerprint)
                .and_then(|value| value.as_u64())
            {
                if seen_fingerprints
                    .iter()
                    .any(|seen| hamming_distance(*seen, fingerprint) <= 3)
                {
                    continue;
                }
                seen_fingerprints.push(fingerprint);
            }
            let quality = document
                .get_first(self.fields.quality)
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0) as f32;
            let spam = document
                .get_first(self.fields.spam_risk)
                .and_then(|value| value.as_f64())
                .unwrap_or(0.0) as f32;
            let score = Signals {
                relevance: (relevance / max_score).clamp(0.0, 1.0),
                page_quality: quality,
                site_authority: 0.0,
                freshness: freshness_score(now, Some(published_at), 14.0),
                spam_risk: spam,
                availability: 1.0,
            }
            .score();
            let url = stored_text(&document, self.fields.url).unwrap_or_default();
            if url.is_empty() {
                continue;
            }
            ranked.push((
                score,
                SearchHit {
                    url,
                    host: stored_text(&document, self.fields.host).unwrap_or_default(),
                    title: stored_text(&document, self.fields.title_display).unwrap_or_default(),
                    description: stored_text(&document, self.fields.description_display)
                        .unwrap_or_default(),
                    published_at: Some(published_at),
                    score,
                },
            ));
        }

        ranked.sort_by(|left, right| {
            right
                .0
                .total_cmp(&left.0)
                .then_with(|| left.1.url.cmp(&right.1.url))
        });
        Ok(ranked
            .into_iter()
            .skip(offset.min(5_000))
            .take(limit.clamp(1, 100))
            .map(|(_, hit)| hit)
            .collect())
    }

    pub fn search_media(
        &self,
        raw_query: &str,
        media_type: &str,
        offset: usize,
        limit: usize,
    ) -> Result<Vec<MediaHit>> {
        if media_type != "image" && media_type != "video" {
            bail!("unsupported media type");
        }
        let query = query_text(raw_query);
        if query.is_empty() {
            return Ok(Vec::new());
        }

        let searcher = self.reader.searcher();
        let parser = QueryParser::for_index(
            &self.index,
            vec![self.fields.title, self.fields.description],
        );
        let parsed = parser
            .parse_query(&query)
            .context("invalid media search query")?;
        let kind_query = TermQuery::new(
            Term::from_field_text(self.fields.kind, "media"),
            IndexRecordOption::Basic,
        );
        let type_query = TermQuery::new(
            Term::from_field_text(self.fields.media_type, media_type),
            IndexRecordOption::Basic,
        );
        let combined = BooleanQuery::new(vec![
            (Occur::Must, parsed),
            (Occur::Must, Box::new(kind_query) as Box<dyn Query>),
            (Occur::Must, Box::new(type_query) as Box<dyn Query>),
        ]);
        let top_docs = searcher.search(
            &combined,
            &TopDocs::with_limit(limit.clamp(1, 100))
                .and_offset(offset.min(10_000))
                .order_by_score(),
        )?;

        let mut hits = Vec::with_capacity(top_docs.len());
        for (score, address) in top_docs {
            let document: TantivyDocument = searcher.doc(address)?;
            hits.push(MediaHit {
                media_url: stored_text(&document, self.fields.url).unwrap_or_default(),
                page_url: stored_text(&document, self.fields.page_url).unwrap_or_default(),
                media_type: stored_text(&document, self.fields.media_type).unwrap_or_default(),
                host: stored_text(&document, self.fields.host).unwrap_or_default(),
                title: stored_text(&document, self.fields.title).unwrap_or_default(),
                description: stored_text(&document, self.fields.description).unwrap_or_default(),
                width: document
                    .get_first(self.fields.width)
                    .and_then(|value| value.as_u64()),
                height: document
                    .get_first(self.fields.height)
                    .and_then(|value| value.as_u64()),
                score,
            });
        }
        Ok(hits)
    }
}

fn schema() -> (Schema, Fields) {
    let mut builder = Schema::builder();
    let doc_id = builder.add_text_field("doc_id", STRING | STORED);
    let url = builder.add_text_field("url", STRING | STORED);
    let host = builder.add_text_field("host", STRING | STORED);
    let title = builder.add_text_field("title", TEXT);
    let title_display = builder.add_text_field("title_display", STRING | STORED);
    let description = builder.add_text_field("description", TEXT);
    let description_display = builder.add_text_field("description_display", STRING | STORED);
    let body = builder.add_text_field("body", TEXT);
    let kind = builder.add_text_field("kind", STRING | STORED);
    let page_url = builder.add_text_field("page_url", STRING | STORED);
    let media_type = builder.add_text_field("media_type", STRING | STORED);
    let width = builder.add_u64_field("width", STORED);
    let height = builder.add_u64_field("height", STORED);
    let quality = builder.add_f64_field("quality", FAST | STORED);
    let spam_risk = builder.add_f64_field("spam_risk", FAST | STORED);
    let duplicate_fingerprint = builder.add_u64_field("duplicate_fingerprint", FAST | STORED);
    let published_at = builder.add_i64_field("published_at", FAST | STORED);
    let news_flag = builder.add_text_field("news_flag", STRING | STORED);
    (
        builder.build(),
        Fields {
            doc_id,
            url,
            host,
            title,
            title_display,
            description,
            description_display,
            body,
            kind,
            page_url,
            media_type,
            width,
            height,
            quality,
            spam_risk,
            duplicate_fingerprint,
            published_at,
            news_flag,
        },
    )
}

fn add_page(writer: &mut IndexWriter, fields: Fields, page: &PendingPage) -> Result<()> {
    let doc_id = format!("page:{}", page.url);
    writer.delete_term(Term::from_field_text(fields.doc_id, &doc_id));
    let analysis = analyze_content(&page.title, &page.body, 0);
    let fingerprint = duplicate_fingerprint(&page.body);
    let mut document = doc!(
        fields.doc_id => doc_id,
        fields.url => page.url.clone(),
        fields.host => page.host.clone(),
        fields.title => index_text(&page.title),
        fields.title_display => page.title.clone(),
        fields.description => index_text(&page.description),
        fields.description_display => page.description.clone(),
        fields.body => index_text(&page.body),
        fields.kind => "page",
        fields.page_url => page.url.clone(),
        fields.media_type => "",
        fields.news_flag => if page.published_at.is_some() { "yes" } else { "no" },
        fields.quality => f64::from(analysis.quality),
        fields.spam_risk => f64::from(analysis.spam_risk),
    );
    if let Some(fingerprint) = fingerprint {
        document.add_u64(fields.duplicate_fingerprint, fingerprint);
    }
    if let Some(published_at) = page.published_at {
        document.add_i64(fields.published_at, published_at);
    }
    writer.add_document(document)?;
    Ok(())
}

fn add_media(writer: &mut IndexWriter, fields: Fields, item: &PendingMedia) -> Result<()> {
    let doc_id = format!(
        "media:{}:{}:{}",
        item.media_type, item.page_url, item.media_url
    );
    writer.delete_term(Term::from_field_text(fields.doc_id, &doc_id));
    if !item.active {
        return Ok(());
    }
    let mut document = TantivyDocument::default();
    document.add_text(fields.doc_id, doc_id);
    document.add_text(fields.url, item.media_url.clone());
    document.add_text(fields.host, item.page_host.clone());
    document.add_text(fields.title, index_text(&item.title));
    document.add_text(fields.title_display, item.title.clone());
    document.add_text(fields.description, index_text(&item.description));
    document.add_text(fields.description_display, item.description.clone());
    document.add_text(fields.body, "");
    document.add_text(fields.kind, "media");
    document.add_text(fields.page_url, item.page_url.clone());
    document.add_text(fields.media_type, item.media_type.clone());
    document.add_text(fields.news_flag, "no");
    document.add_f64(fields.quality, 0.0);
    document.add_f64(fields.spam_risk, 0.0);
    if let Some(width) = item.width {
        document.add_u64(fields.width, width as u64);
    }
    if let Some(height) = item.height {
        document.add_u64(fields.height, height as u64);
    }
    writer.add_document(document)?;
    Ok(())
}

fn stored_text(document: &TantivyDocument, field: Field) -> Option<String> {
    document
        .get_first(field)
        .and_then(|value| value.as_str())
        .map(str::to_owned)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::storage::{MediaRecord, PageRecord, Storage};

    #[test]
    fn news_search_filters_undated_pages_and_boosts_recent_publications() {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        let now = 2_000_000_000_i64;
        for (name, published_at) in [
            ("recent", Some(now - 3_600)),
            ("old", Some(now - 90 * 86_400)),
            ("undated", None),
        ] {
            storage
                .save_page(&PageRecord {
                    url: format!("https://example.test/{name}"),
                    host: "example.test".into(),
                    canonical_url: None,
                    title: "خبر کتاب فارسی".into(),
                    description: "خبر آزمایشی".into(),
                    body: "این خبر درباره کتاب فارسی است.".into(),
                    language: "fa".into(),
                    content_hash: name.into(),
                    published_at,
                    fetched_at: now,
                    http_status: 200,
                })
                .unwrap();
        }
        let index = SearchIndex::open(&dir.path().join("index"), 16 * 1024 * 1024).unwrap();
        assert_eq!(index.index_pending(&storage, 10, now).unwrap(), 3);
        let results = index.search_news("کتاب فارسی", 0, 10, now).unwrap();
        assert_eq!(results.len(), 2);
        assert!(results[0].url.ends_with("/recent"));
        assert!(results.iter().all(|hit| hit.published_at.is_some()));
    }

    #[test]
    fn near_duplicate_pages_do_not_fill_multiple_search_slots() {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        let body = (0..12)
            .map(|index| format!("کتاب فارسی درباره آموزش فناوری و یادگیری واژه{index}"))
            .collect::<Vec<_>>()
            .join(" ");
        for name in ["first", "copy"] {
            storage
                .save_page(&PageRecord {
                    url: format!("https://example.test/{name}"),
                    host: format!("{name}.example.test"),
                    canonical_url: None,
                    title: "کتاب فارسی".into(),
                    description: "راهنمای کتاب".into(),
                    body: body.clone(),
                    language: "fa".into(),
                    content_hash: name.into(),
                    published_at: None,
                    fetched_at: 10,
                    http_status: 200,
                })
                .unwrap();
        }
        let index = SearchIndex::open(&dir.path().join("index"), 16 * 1024 * 1024).unwrap();
        index.index_pending(&storage, 10, 11).unwrap();
        let hits = index.search("کتاب فارسی", 0, 10).unwrap();
        assert_eq!(hits.len(), 1);
    }

    #[test]
    fn content_quality_and_spam_signals_affect_ranking() {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        let clean_body = "کتاب فارسی درباره تاریخ علم و فناوری است. این راهنما روش مطالعه و بررسی منابع معتبر را با مثال های متنوع توضیح می دهد. خواننده می تواند موضوع را مرحله به مرحله دنبال کند و اطلاعات دقیق تری به دست آورد.";
        let spam_body = "کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی کتاب فارسی";
        for (name, body) in [("clean", clean_body), ("spam", spam_body)] {
            storage
                .save_page(&PageRecord {
                    url: format!("https://example.test/{name}"),
                    host: "example.test".into(),
                    canonical_url: None,
                    title: "کتاب فارسی".into(),
                    description: "کتاب فارسی".into(),
                    body: body.into(),
                    language: "fa".into(),
                    content_hash: name.into(),
                    published_at: None,
                    fetched_at: 10,
                    http_status: 200,
                })
                .unwrap();
        }
        let index = SearchIndex::open(&dir.path().join("index"), 16 * 1024 * 1024).unwrap();
        index.index_pending(&storage, 10, 11).unwrap();
        let hits = index.search("کتاب فارسی", 0, 10).unwrap();
        assert_eq!(hits.len(), 2);
        assert!(hits[0].url.ends_with("/clean"));
    }

    #[test]
    fn indexes_pages_and_media_and_supports_offset_pagination() {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        for n in 0..3 {
            storage
                .save_page(&PageRecord {
                    url: format!("https://example.test/fa/{n}"),
                    host: "example.test".into(),
                    canonical_url: None,
                    title: format!("فروشگاه کتاب شماره {n}"),
                    description: "کتاب فارسی".into(),
                    body: "این صفحه درباره کتاب و داستان فارسی است.".into(),
                    language: "fa".into(),
                    content_hash: format!("synthetic-{n}"),
                    published_at: None,
                    fetched_at: n,
                    http_status: 200,
                })
                .unwrap();
        }
        storage
            .save_edges(
                "https://example.test/fa/0",
                &[],
                &[MediaRecord {
                    url: "https://cdn.example.test/book-cover.jpg".into(),
                    media_type: "image".into(),
                    title: "جلد کتاب فارسی".into(),
                    description: "تصویر روی جلد کتاب".into(),
                    width: Some(640),
                    height: Some(480),
                }],
                10,
            )
            .unwrap();

        let index = SearchIndex::open(&dir.path().join("index"), 16 * 1024 * 1024).unwrap();
        assert_eq!(index.index_pending(&storage, 10, 11).unwrap(), 4);
        assert_eq!(index.search("کتاب فارسی", 0, 2).unwrap().len(), 2);
        assert_eq!(index.search("کتاب فارسی", 2, 2).unwrap().len(), 1);
        assert!(
            index
                .search_media("جلد کتاب", "image", 0, 10)
                .unwrap()
                .iter()
                .any(|hit| {
                    hit.media_url == "https://cdn.example.test/book-cover.jpg"
                        && hit.width == Some(640)
                })
        );
        assert!(
            index
                .search_media("جلد کتاب", "video", 0, 10)
                .unwrap()
                .is_empty()
        );

        // A recrawl that no longer exposes this image must remove the old search result.
        storage
            .save_edges("https://example.test/fa/0", &[], &[], 12)
            .unwrap();
        assert_eq!(index.index_pending(&storage, 10, 13).unwrap(), 1);
        assert!(
            index
                .search_media("جلد کتاب", "image", 0, 10)
                .unwrap()
                .is_empty()
        );
    }
}
