use std::{path::Path, sync::Mutex};

use anyhow::{Context, Result};
use tantivy::{
    Index, IndexReader, IndexWriter, TantivyDocument, Term,
    collector::TopDocs,
    doc,
    query::QueryParser,
    schema::{Field, STORED, STRING, Schema, TEXT},
};

use crate::{
    process::normalize,
    storage::{PendingPage, Storage},
};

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

#[derive(Clone, Debug, serde::Serialize)]
pub struct SearchHit {
    pub url: String,
    pub host: String,
    pub title: String,
    pub description: String,
    pub score: f32,
}

#[derive(Clone, Copy)]
struct Fields {
    doc_id: Field,
    url: Field,
    host: Field,
    title: Field,
    description: Field,
    body: Field,
    kind: Field,
    page_url: Field,
    media_type: Field,
    width: Field,
    height: Field,
}

pub struct SearchIndex {
    index: Index,
    reader: IndexReader,
    writer: Mutex<IndexWriter>,
    fields: Fields,
}

impl SearchIndex {
    pub fn open(path: &Path, writer_memory_bytes: usize) -> Result<Self> {
        std::fs::create_dir_all(path)
            .with_context(|| format!("could not create index directory {}", path.display()))?;
        let (schema, fields) = schema();
        let index = if path.join("meta.json").exists() {
            Index::open_in_dir(path).context("could not open Paida2 search index")?
        } else {
            Index::create_in_dir(path, schema).context("could not create Paida2 search index")?
        };
        let reader = index.reader().context("could not open index reader")?;
        let writer = index
            .writer(writer_memory_bytes)
            .context("could not create index writer")?;
        Ok(Self {
            index,
            reader,
            writer: Mutex::new(writer),
            fields,
        })
    }

    pub fn index_pending(&self, storage: &Storage, limit: usize, now: i64) -> Result<usize> {
        let pages = storage.pending_pages(limit)?;
        if pages.is_empty() {
            return Ok(0);
        }
        let mut writer = self
            .writer
            .lock()
            .map_err(|_| anyhow::anyhow!("index writer mutex poisoned"))?;
        let mut urls = Vec::with_capacity(pages.len());
        for page in &pages {
            add_page(&mut writer, self.fields, page)?;
            urls.push(page.url.clone());
        }
        writer.commit().context("could not commit index batch")?;
        self.reader
            .reload()
            .context("could not refresh index reader")?;
        storage.mark_indexed(&urls, now)?;
        Ok(urls.len())
    }

    pub fn search(&self, raw_query: &str, offset: usize, limit: usize) -> Result<Vec<SearchHit>> {
        let query = normalize(raw_query);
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
            (Occur::Must, Box::new(parsed) as Box<dyn Query>),
            (Occur::Must, Box::new(page_kind) as Box<dyn Query>),
        ]);
        let top_docs = searcher.search(
            &combined,
            &TopDocs::with_limit(limit.clamp(1, 100)).and_offset(offset.min(10_000)),
        )?;
        let mut hits = Vec::with_capacity(top_docs.len());
        for (score, address) in top_docs {
            let doc: TantivyDocument = searcher.doc(address)?;
            let url = stored_text(&doc, self.fields.url).unwrap_or_default();
            if url.is_empty() {
                continue;
            }
            hits.push(SearchHit {
                host: stored_text(&doc, self.fields.host).unwrap_or_default(),
                title: stored_text(&doc, self.fields.title).unwrap_or_default(),
                description: stored_text(&doc, self.fields.description).unwrap_or_default(),
                url,
                score,
            });
        }
        Ok(hits)
    }
}

fn schema() -> (Schema, Fields) {
    let mut builder = Schema::builder();
    let url = builder.add_text_field("url", STRING | STORED);
    let host = builder.add_text_field("host", STRING | STORED);
    let title = builder.add_text_field("title", TEXT | STORED);
    let description = builder.add_text_field("description", TEXT | STORED);
    let body = builder.add_text_field("body", TEXT);
    (
        builder.build(),
        Fields {
            url,
            host,
            title,
            description,
            body,
        },
    )
}

fn add_page(writer: &mut IndexWriter, fields: Fields, page: &PendingPage) -> Result<()> {
    writer.delete_term(Term::from_field_text(fields.url, &page.url));
    writer.add_document(doc!(
        fields.url => page.url.clone(),
        fields.host => page.host.clone(),
        fields.title => normalize(&page.title),
        fields.description => normalize(&page.description),
        fields.body => normalize(&page.body),
    ))?;
    Ok(())
}

fn stored_text(doc: &TantivyDocument, field: Field) -> Option<String> {
    doc.get_first(field)
        .and_then(|value| value.as_str())
        .map(str::to_owned)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::storage::{PageRecord, Storage};

    #[test]
    fn indexes_and_searches_synthetic_persian_pages() {
        let dir = tempfile::tempdir().unwrap();
        let storage = Storage::open(dir.path()).unwrap();
        storage
            .save_page(&PageRecord {
                url: "https://example.test/fa".into(),
                host: "example.test".into(),
                canonical_url: None,
                title: "فروشگاه کتاب".into(),
                description: "کتاب فارسی".into(),
                body: "این صفحه درباره کتاب و داستان فارسی است.".into(),
                language: "fa".into(),
                content_hash: "synthetic-1".into(),
                published_at: None,
                fetched_at: 1,
                http_status: 200,
            })
            .unwrap();
        let index = SearchIndex::open(&dir.path().join("index"), 16 * 1024 * 1024).unwrap();
        assert_eq!(index.index_pending(&storage, 10, 2).unwrap(), 1);
        let hits = index.search("کتاب فارسی", 10).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].url, "https://example.test/fa");
        assert!(index.search("کتاب فارسی", 1, 10).unwrap().is_empty());
    }
}
