use std::collections::{HashMap, HashSet};

use anyhow::{Context, Result, bail};
use futures_util::{StreamExt, TryStreamExt};
use reqwest::{Client, Method, StatusCode};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{
    process::persian::{compound_parts, index_stem_text, index_text, query_terms, surface_text},
    rank::{
        LegacySpamSignals, Signals, analyze_content, asks_about_spam_subject,
        duplicates::fingerprint as duplicate_fingerprint, freshness, hamming_distance,
        is_known_spam_host, legacy_spam_rank_factor,
    },
    scheduler::ResourceGovernor,
    storage::{PendingMedia, PendingPage, Storage},
};

const EMBEDDING_DIMENSION: usize = 384;
const MAX_EMBED_BATCH: usize = 32;
const MAX_ANSWER_EMBED_BATCH: usize = 64;
/// Same body window as tools/build_main_search_index.py.
const EMBEDDING_BODY_CHARS: usize = 1_200;
/// Must equal MODEL_KEY in tools/embedding_cache.py. Change it with the model or runtime.
const EMBEDDING_CACHE_MODEL: &str = "intfloat/multilingual-e5-small|tei-cpu-1.10|384|v1";

#[derive(Clone, Debug, serde::Serialize)]
pub struct SearchHit {
    pub url: String,
    pub host: String,
    pub title: String,
    pub description: String,
    pub snippet: String,
    /// Full evidence excerpt returned by Vespa; kept out of the public search JSON.
    #[serde(skip)]
    pub(crate) answer_body: String,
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

/// Vespa is the sole search/index backend. PostgreSQL remains the source of truth;
/// successful idempotent feed operations are acknowledged back to the PostgreSQL outbox.
pub struct SearchIndex {
    vespa_url: String,
    embedding_url: String,
    client: Client,
    governor: std::sync::Arc<ResourceGovernor>,
}

impl SearchIndex {
    pub async fn open(
        vespa_url: &str,
        embedding_url: &str,
        governor: std::sync::Arc<ResourceGovernor>,
    ) -> Result<Self> {
        let client = Client::builder()
            .connect_timeout(std::time::Duration::from_secs(5))
            .timeout(std::time::Duration::from_secs(30))
            .pool_max_idle_per_host(32)
            .build()?;
        let index = Self {
            vespa_url: vespa_url.trim_end_matches('/').to_owned(),
            embedding_url: embedding_url.trim_end_matches('/').to_owned(),
            client,
            governor,
        };
        index.health_check().await?;
        Ok(index)
    }

    pub async fn health_check(&self) -> Result<()> {
        let (vespa, embeddings) = self.health_components().await;
        vespa?;
        embeddings?;
        Ok(())
    }

    pub async fn health_components(&self) -> (Result<()>, Result<()>) {
        tokio::join!(
            self.check_endpoint(format!("{}/state/v1/health", self.vespa_url), "Vespa"),
            self.check_endpoint(
                format!("{}/health", self.embedding_url),
                "embedding service"
            )
        )
    }

    async fn check_endpoint(&self, url: String, component: &str) -> Result<()> {
        let response = self
            .client
            .get(url)
            .send()
            .await
            .with_context(|| format!("could not reach {component} health endpoint"))?;
        if !response.status().is_success() {
            bail!("{component} is not healthy: HTTP {}", response.status());
        }
        Ok(())
    }

    /// If Vespa has no page documents, PostgreSQL's indexed_at markers must be replayed.
    pub async fn needs_rebuild(&self) -> Result<bool> {
        let response = self
            .client
            .post(format!("{}/search/", self.vespa_url))
            .json(&json!({
                "yql": "select url from paida where doc_type contains \"page\"",
                "hits": 1,
                "ranking": "default"
            }))
            .send()
            .await?
            .error_for_status()
            .context("Vespa rebuild-state query failed")?;
        let value: Value = response.json().await?;
        Ok(value
            .pointer("/root/fields/totalCount")
            .and_then(Value::as_u64)
            .unwrap_or(0)
            == 0)
    }

    pub async fn index_pending(&self, storage: &Storage, limit: usize, now: i64) -> Result<usize> {
        let Some(lock) = storage.try_indexer_lock().await? else {
            return Ok(0);
        };
        let result = self.index_pending_locked(storage, limit, now).await;
        match result {
            Ok(count) => {
                lock.commit().await?;
                Ok(count)
            }
            Err(error) => {
                lock.rollback().await?;
                Err(error)
            }
        }
    }

    async fn index_pending_locked(
        &self,
        storage: &Storage,
        limit: usize,
        now: i64,
    ) -> Result<usize> {
        let pages = storage.pending_pages(limit).await?;
        let media = storage.pending_media(limit).await?;
        if pages.is_empty() && media.is_empty() {
            return Ok(0);
        }

        // E5 requires "passage: " on indexed documents and "query: " on query text.
        let inputs = pages
            .iter()
            .map(page_embedding_text)
            .chain(media.iter().map(media_embedding_text))
            .collect::<Vec<_>>();
        let embeddings = self.embed_documents(storage, &inputs).await?;
        anyhow::ensure!(
            embeddings.len() == inputs.len(),
            "embedding service returned a mismatched batch length"
        );

        let mut operations = Vec::with_capacity(pages.len() + media.len());
        let mut cursor = 0usize;
        for page in &pages {
            operations.push(FeedOperation::Put {
                id: document_id("page", &page.url),
                document: page_document(page, &embeddings[cursor]),
            });
            cursor += 1;
        }
        for item in &media {
            let id = document_id(
                "media",
                &format!("{}\n{}\n{}", item.media_type, item.page_url, item.media_url),
            );
            if item.active {
                operations.push(FeedOperation::Put {
                    id,
                    document: media_document(item, &embeddings[cursor]),
                });
            } else {
                operations.push(FeedOperation::Delete { id });
            }
            cursor += 1;
        }

        self.feed_operations(operations).await?;

        // Mark only after every feed/delete has been accepted by Vespa. If the process
        // stops before this transaction, stable document IDs make the replay harmless.
        storage.mark_indexed(&pages, now).await?;
        storage.mark_media_indexed(&media, now).await?;
        Ok(pages.len() + media.len())
    }

    /// Embed document inputs, reusing the vector of any input seen before.
    async fn embed_documents(&self, storage: &Storage, texts: &[String]) -> Result<Vec<Vec<f32>>> {
        let inputs = texts
            .iter()
            .map(|text| format!("passage: {text}"))
            .collect::<Vec<_>>();
        let hashes = inputs
            .iter()
            .map(|input| embedding_input_hash(input))
            .collect::<Vec<_>>();
        let mut known = storage
            .cached_embeddings(EMBEDDING_CACHE_MODEL, &hashes)
            .await?;

        let mut missing_hashes = Vec::new();
        let mut missing_inputs = Vec::new();
        let mut queued = HashSet::new();
        for (hash, input) in hashes.iter().zip(&inputs) {
            if !known.contains_key(hash) && queued.insert(hash.clone()) {
                missing_hashes.push(hash.clone());
                missing_inputs.push(input.clone());
            }
        }
        // Store batch by batch so a later failure keeps the finished work.
        for (batch_hashes, batch_inputs) in missing_hashes
            .chunks(MAX_EMBED_BATCH)
            .zip(missing_inputs.chunks(MAX_EMBED_BATCH))
        {
            let vectors = self.embed_batch(batch_inputs, "", true).await?;
            let encoded = vectors
                .iter()
                .map(|vector| encode_vector(vector))
                .collect::<Vec<_>>();
            storage
                .store_embeddings(EMBEDDING_CACHE_MODEL, batch_hashes, &encoded)
                .await?;
            known.extend(batch_hashes.iter().cloned().zip(encoded));
        }

        hashes
            .iter()
            .map(|hash| decode_vector(known.get(hash).context("embedding cache lost a vector")?))
            .collect()
    }

    pub async fn search(
        &self,
        raw_query: &str,
        offset: usize,
        limit: usize,
    ) -> Result<Vec<SearchHit>> {
        self.search_pages(raw_query, offset, limit, false, 0, None)
            .await
    }

    pub async fn search_on_site(
        &self,
        raw_query: &str,
        site: &str,
        offset: usize,
        limit: usize,
    ) -> Result<Vec<SearchHit>> {
        self.search_pages(raw_query, offset, limit, false, 0, Some(site))
            .await
    }

    pub async fn search_news_on_site(
        &self,
        raw_query: &str,
        site: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<Vec<SearchHit>> {
        self.search_pages(raw_query, offset, limit, true, now, Some(site))
            .await
    }

    pub async fn search_news(
        &self,
        raw_query: &str,
        offset: usize,
        limit: usize,
        now: i64,
    ) -> Result<Vec<SearchHit>> {
        self.search_pages(raw_query, offset, limit, true, now, None)
            .await
    }

    async fn search_pages(
        &self,
        raw_query: &str,
        offset: usize,
        limit: usize,
        news_only: bool,
        now: i64,
        site_filter: Option<&str>,
    ) -> Result<Vec<SearchHit>> {
        if raw_query.trim().is_empty() {
            return Ok(Vec::new());
        }
        let vector = self
            .embed_batch(&[format!("query: {}", raw_query.trim())], "", false)
            .await?
            .into_iter()
            .next()
            .context("embedding service returned no query vector")?;
        let filter = if news_only {
            "doc_type contains \"page\" AND published_at > 0"
        } else {
            "doc_type contains \"page\""
        };
        let host_filter = if site_filter.is_some() {
            " AND (site_host contains @site OR site_host matches @site_regex)"
        } else {
            ""
        };
        let mut request = json!({
            "yql": format!(
                "select * from paida where ({filter}){host_filter} AND (userInput(@query) OR ({{targetHits: 200}}nearestNeighbor(embedding,q_embedding)))"
            ),
            "query": index_text(raw_query),
            "input.query(q_embedding)": vector,
            "ranking": "hybrid",
            "language": "fa",
            "hits": limit.clamp(1, 100).saturating_mul(5).min(500),
            "offset": offset.min(5000)
        });
        if let Some(site) = site_filter {
            request["site"] = json!(site);
            request["site_regex"] = json!(format!(r".*\.{}$", site.replace('.', r"\.")));
        }
        let value = self.query(request).await?;
        let parsed_terms = query_terms(raw_query);
        let time_sensitive = freshness::is_time_sensitive(&parsed_terms);
        let ranking_now = if now > 0 {
            now
        } else {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs() as i64
        };
        let today = ranking_now / 86_400;
        let about_subject = asks_about_spam_subject(raw_query);
        let query_phrase = if parsed_terms.len() > 1 {
            parsed_terms.join(" ")
        } else {
            String::new()
        };
        let mut compound_phrases: Vec<String> = compound_parts(raw_query)
            .into_iter()
            .map(|(_, parts)| parts.join(" "))
            .collect();
        compound_phrases.sort();
        compound_phrases.dedup();
        let mut seen = Vec::<u64>::new();
        let mut ranked = Vec::<(u8, f32, SearchHit)>::new();
        for child in response_children(&value) {
            let fields = child.get("fields").unwrap_or(&Value::Null);
            let Some(url) = fields
                .get("url")
                .and_then(Value::as_str)
                .filter(|v| !v.is_empty())
            else {
                continue;
            };
            let fingerprint = fields.get("duplicate_fingerprint").and_then(as_u64);
            if let Some(fingerprint) = fingerprint {
                if seen
                    .iter()
                    .any(|value| hamming_distance(*value, fingerprint) <= 3)
                {
                    continue;
                }
                seen.push(fingerprint);
            }
            let published_at = fields
                .get("published_at")
                .and_then(as_i64)
                .filter(|v| *v > 0);
            if news_only && published_at.is_none() {
                continue;
            }
            let mut relevance = child
                .get("relevance")
                .and_then(Value::as_f64)
                .unwrap_or(0.0) as f32;
            // Restore Paida 1's exact-phrase bonuses on title, trusted anchors
            // and body. Text is already normalized identically at index time.
            let body = field_string(fields, "body_preview");
            let title_index = index_text(&field_string(fields, "title_display"));
            let description_index = field_string(fields, "description");
            let anchor_index = field_string(fields, "anchor");
            let body_index = index_text(&body);
            let domain_index = field_string(fields, "domain");
            if !query_phrase.is_empty() {
                if title_index.contains(&query_phrase) {
                    relevance += 4.0;
                }
                if anchor_index.contains(&query_phrase) {
                    relevance += 3.0;
                }
                if body_index.contains(&query_phrase) {
                    relevance += 2.0;
                }
            }
            // Compound-part phrases receive the original field-specific boosts.
            for phrase in &compound_phrases {
                if title_index.contains(phrase) {
                    relevance += 3.0;
                }
                if description_index.contains(phrase) {
                    relevance += 1.5;
                }
                if body_index.contains(phrase) {
                    relevance += 1.0;
                }
                if anchor_index.contains(phrase) {
                    relevance += 2.0;
                }
                if domain_index.contains(phrase) {
                    relevance += 1.5;
                }
            }
            let quality = fields.get("quality").and_then(Value::as_f64).unwrap_or(0.5) as f32;
            let page_spam = fields
                .get("page_spam")
                .and_then(Value::as_f64)
                .unwrap_or(0.0) as f32;
            let page_spam_scored = fields
                .get("page_spam_scored")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let site_spam = fields
                .get("site_spam")
                .and_then(Value::as_f64)
                .unwrap_or(0.0) as f32;
            let site_quality = fields
                .get("site_quality")
                .and_then(Value::as_f64)
                .unwrap_or(0.5) as f32;
            let trusted = fields
                .get("trusted")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let spam_factor = legacy_spam_rank_factor(LegacySpamSignals {
                host: fields
                    .get("site_host")
                    .and_then(Value::as_str)
                    .unwrap_or_default(),
                page_spam,
                page_spam_scored,
                site_spam,
                page_quality: quality,
                site_quality,
                trusted,
                about_subject,
            });
            let authority_multiplier = fields
                .get("authority_multiplier")
                .and_then(Value::as_f64)
                .unwrap_or(1.0) as f32;
            let freshness_multiplier = if news_only || time_sensitive {
                let title = field_string(fields, "title_display");
                // The imported Paida 1 published_at field is Unix seconds; its
                // legacy freshness scorer uses whole days since the epoch.
                freshness::factor(
                    &title,
                    published_at.map(|timestamp| timestamp / 86_400),
                    today,
                )
            } else {
                1.0
            };
            let score = Signals {
                relevance: normalize_relevance(relevance),
                spam_rank_factor: spam_factor,
                authority_multiplier,
                freshness_multiplier,
            }
            .score();
            let host = field_string(fields, "site_host");
            let title = field_string(fields, "title_display");
            let searchable_fields = [
                title_index.as_str(),
                description_index.as_str(),
                body_index.as_str(),
                anchor_index.as_str(),
                domain_index.as_str(),
            ];
            let full_match = !parsed_terms.is_empty()
                && parsed_terms.iter().all(|term| {
                    searchable_fields.iter().any(|field| {
                        field
                            .split_whitespace()
                            .any(|indexed_term| indexed_term == term)
                    })
                });
            let match_tier = if full_match { 0 } else { 1 };
            ranked.push((
                match_tier,
                score,
                SearchHit {
                    url: url.to_owned(),
                    host,
                    title,
                    description: field_string(fields, "description_display"),
                    snippet: make_snippet(&body, raw_query),
                    answer_body: body,
                    published_at,
                    score,
                },
            ));
        }
        ranked.sort_by(|left, right| {
            left.0
                .cmp(&right.0)
                .then_with(|| right.1.total_cmp(&left.1))
                .then_with(|| left.2.url.cmp(&right.2.url))
        });
        // Keep the best-ranked title when one site has duplicate listings.
        let mut seen_titles = HashSet::new();
        let mut deduplicated = Vec::with_capacity(ranked.len());
        for item in ranked {
            let site = item
                .2
                .host
                .strip_prefix("www.")
                .unwrap_or(&item.2.host)
                .to_owned();
            let title = item.2.title.trim().to_owned();
            if !title.is_empty() && !seen_titles.insert((site, title)) {
                continue;
            }
            deduplicated.push(item);
        }
        // Mirror Paida 1's two-results-per-site diversity preference. If
        // other sites cannot fill the requested page, deferred results fill gaps.
        let mut per_site = HashMap::<String, usize>::new();
        let mut preferred = Vec::new();
        let mut deferred = Vec::new();
        for (tier, score, hit) in deduplicated {
            let site = hit
                .host
                .strip_prefix("www.")
                .unwrap_or(&hit.host)
                .to_owned();
            let count = per_site.entry(site).or_default();
            if *count < 2 {
                *count += 1;
                preferred.push((tier, score, hit));
            } else {
                deferred.push((tier, score, hit));
            }
        }
        let needed = limit.clamp(1, 100).saturating_sub(preferred.len());
        preferred.extend(deferred.into_iter().take(needed));
        Ok(preferred
            .into_iter()
            .take(limit.clamp(1, 100))
            .map(|(_, _, hit)| hit)
            .collect())
    }

    pub async fn search_media(
        &self,
        raw_query: &str,
        media_type: &str,
        offset: usize,
        limit: usize,
    ) -> Result<Vec<MediaHit>> {
        if media_type != "image" && media_type != "video" {
            bail!("unsupported media type");
        }
        if raw_query.trim().is_empty() {
            return Ok(Vec::new());
        }
        let vector = self
            .embed_batch(&[format!("query: {}", raw_query.trim())], "", false)
            .await?
            .into_iter()
            .next()
            .context("embedding service returned no query vector")?;
        let request = json!({
            "yql": format!(
                "select * from paida where doc_type contains \"media\" AND media_type contains \"{media_type}\" AND active = true AND (userInput(@query) OR ({{targetHits: 200}}nearestNeighbor(embedding,q_embedding)))"
            ),
            "query": index_text(raw_query),
            "input.query(q_embedding)": vector,
            "ranking": "hybrid",
            "language": "fa",
            "hits": limit.clamp(1, 100).saturating_mul(5).min(500),
            "offset": offset.min(10000)
        });
        let value = self.query(request).await?;
        let about_subject = asks_about_spam_subject(raw_query);
        let mut ranked = Vec::<MediaHit>::new();
        let mut seen_urls = HashSet::new();
        for child in response_children(&value) {
            let fields = child.get("fields").unwrap_or(&Value::Null);
            let Some(media_url) = fields.get("url").and_then(Value::as_str) else {
                continue;
            };
            if !seen_urls.insert(media_url.to_owned()) {
                continue;
            }
            let host = field_string(fields, "site_host");
            let spam_factor = legacy_spam_rank_factor(LegacySpamSignals {
                host: &host,
                page_spam: fields
                    .get("page_spam")
                    .and_then(Value::as_f64)
                    .unwrap_or(0.0) as f32,
                page_spam_scored: fields
                    .get("page_spam_scored")
                    .and_then(Value::as_bool)
                    .unwrap_or(false),
                site_spam: fields
                    .get("site_spam")
                    .and_then(Value::as_f64)
                    .unwrap_or(0.0) as f32,
                page_quality: fields.get("quality").and_then(Value::as_f64).unwrap_or(0.5) as f32,
                site_quality: fields
                    .get("site_quality")
                    .and_then(Value::as_f64)
                    .unwrap_or(0.5) as f32,
                trusted: fields
                    .get("trusted")
                    .and_then(Value::as_bool)
                    .unwrap_or(false),
                about_subject,
            });
            let authority = fields
                .get("authority_multiplier")
                .and_then(Value::as_f64)
                .unwrap_or(1.0) as f32;
            let relevance = child
                .get("relevance")
                .and_then(Value::as_f64)
                .unwrap_or(0.0) as f32;
            ranked.push(MediaHit {
                media_url: media_url.to_owned(),
                page_url: field_string(fields, "page_url"),
                media_type: field_string(fields, "media_type"),
                host,
                title: field_string(fields, "title_display"),
                description: field_string(fields, "description_display"),
                width: fields.get("width").and_then(Value::as_u64),
                height: fields.get("height").and_then(Value::as_u64),
                score: normalize_relevance(relevance) * spam_factor * authority.clamp(1.0, 1.6),
            });
        }
        ranked.sort_by(|left, right| {
            right
                .score
                .total_cmp(&left.score)
                .then_with(|| left.media_url.cmp(&right.media_url))
        });
        let mut per_site = HashMap::<String, usize>::new();
        let mut preferred = Vec::new();
        let mut deferred = Vec::new();
        for hit in ranked {
            let site = hit
                .host
                .strip_prefix("www.")
                .unwrap_or(&hit.host)
                .to_owned();
            let count = per_site.entry(site).or_default();
            if *count < 2 {
                *count += 1;
                preferred.push(hit);
            } else {
                deferred.push(hit);
            }
        }
        let needed = limit.clamp(1, 100).saturating_sub(preferred.len());
        preferred.extend(deferred.into_iter().take(needed));
        Ok(preferred.into_iter().take(limit.clamp(1, 100)).collect())
    }

    /// Score answer-sized passages with the existing multilingual-e5-small service.
    /// The main Vespa retrieval/ranking path is not changed.
    pub async fn answer_semantic_scores(
        &self,
        query: &str,
        candidates: &[String],
    ) -> Result<Vec<f32>> {
        if candidates.is_empty() {
            return Ok(Vec::new());
        }
        let mut inputs = Vec::with_capacity(candidates.len() + 1);
        inputs.push(format!("query: {}", query.trim()));
        inputs.extend(candidates.iter().map(|text| format!("passage: {text}")));
        let vectors = self
            .embed_batch_with_limit(&inputs, "", false, MAX_ANSWER_EMBED_BATCH)
            .await?;
        let query_vector = vectors
            .first()
            .context("embedding service returned no query vector")?;
        let mut scores = Vec::with_capacity(candidates.len());
        for passage in vectors.iter().skip(1) {
            anyhow::ensure!(
                passage.len() == query_vector.len(),
                "embedding dimensions differ"
            );
            let dot = query_vector
                .iter()
                .zip(passage)
                .map(|(a, b)| a * b)
                .sum::<f32>();
            let qnorm = query_vector.iter().map(|v| v * v).sum::<f32>().sqrt();
            let pnorm = passage.iter().map(|v| v * v).sum::<f32>().sqrt();
            scores.push(if qnorm > 0.0 && pnorm > 0.0 {
                (dot / (qnorm * pnorm)).clamp(-1.0, 1.0)
            } else {
                0.0
            });
        }
        Ok(scores)
    }

    async fn query(&self, body: Value) -> Result<Value> {
        let response = self
            .client
            .post(format!("{}/search/", self.vespa_url))
            .json(&body)
            .send()
            .await
            .context("Vespa search request failed")?
            .error_for_status()
            .context("Vespa rejected the search request")?;
        response
            .json()
            .await
            .context("Vespa returned invalid search JSON")
    }

    async fn embed_batch(
        &self,
        inputs: &[String],
        prefix: &str,
        background_work: bool,
    ) -> Result<Vec<Vec<f32>>> {
        self.embed_batch_with_limit(inputs, prefix, background_work, MAX_EMBED_BATCH)
            .await
    }

    async fn embed_batch_with_limit(
        &self,
        inputs: &[String],
        prefix: &str,
        background_work: bool,
        batch_limit: usize,
    ) -> Result<Vec<Vec<f32>>> {
        if inputs.is_empty() {
            return Ok(Vec::new());
        }
        let normalized = inputs
            .iter()
            .map(|input| {
                if prefix.is_empty() {
                    input.clone()
                } else {
                    format!("{prefix}{input}")
                }
            })
            .collect::<Vec<_>>();
        let mut vectors = Vec::with_capacity(normalized.len());
        for batch in normalized.chunks(batch_limit) {
            // Background work owns the TEI admission slot for one batch only.
            // Interactive work waits only for that in-flight batch, never for queued
            // or future index batches; search requests can still run concurrently.
            let value: Value = if background_work {
                let _permit = self.governor.acquire_background_embedding().await;
                self.client
                    .post(format!("{}/embed", self.embedding_url))
                    .json(&json!({"inputs": batch, "truncate": true}))
                    .send()
                    .await
                    .context("embedding request failed")?
                    .error_for_status()
                    .context("embedding service rejected the request")?
                    .json()
                    .await?
            } else {
                self.governor.wait_for_background_embedding_idle().await;
                self.client
                    .post(format!("{}/embed", self.embedding_url))
                    .json(&json!({"inputs": batch, "truncate": true}))
                    .send()
                    .await
                    .context("embedding request failed")?
                    .error_for_status()
                    .context("embedding service rejected the request")?
                    .json()
                    .await?
            };
            let batch_vectors = value
                .as_array()
                .context("embedding response must be an array")?;
            anyhow::ensure!(
                batch_vectors.len() == batch.len(),
                "embedding response batch size mismatch"
            );
            for vector in batch_vectors {
                let values = vector
                    .as_array()
                    .context("embedding vector must be an array")?;
                anyhow::ensure!(
                    values.len() == EMBEDDING_DIMENSION,
                    "expected {EMBEDDING_DIMENSION}-dimension embeddings"
                );
                let vector = values
                    .iter()
                    .map(|value| {
                        value
                            .as_f64()
                            .map(|number| number as f32)
                            .filter(|number| number.is_finite())
                            .context("embedding contains a non-finite or non-numeric value")
                    })
                    .collect::<Result<Vec<_>>>()?;
                vectors.push(vector);
            }
        }
        Ok(vectors)
    }

    async fn feed_operations(&self, operations: Vec<FeedOperation>) -> Result<()> {
        let vespa_url = self.vespa_url.clone();
        let client = self.client.clone();
        futures_util::stream::iter(operations)
            .map(|operation| {
                let client = client.clone();
                let vespa_url = vespa_url.clone();
                async move {
                    let (id, method, document) = match operation {
                        FeedOperation::Put { id, document } => (id, Method::POST, Some(document)),
                        FeedOperation::Delete { id } => (id, Method::DELETE, None),
                    };
                    let url = format!("{vespa_url}/document/v1/paida/paida/docid/{id}");
                    let mut request = client.request(method.clone(), url);
                    if let Some(document) = document {
                        request = request.json(&document);
                    }
                    let response = request.send().await.context("Vespa document feed failed")?;
                    if method == Method::DELETE && response.status() == StatusCode::NOT_FOUND {
                        return Ok(());
                    }
                    response
                        .error_for_status()
                        .context("Vespa rejected a document feed")?;
                    Ok::<(), anyhow::Error>(())
                }
            })
            .buffer_unordered(16)
            .try_collect::<Vec<_>>()
            .await?;
        Ok(())
    }
}

enum FeedOperation {
    Put { id: String, document: Value },
    Delete { id: String },
}

fn embedding_input_hash(input: &str) -> Vec<u8> {
    Sha256::digest(input.as_bytes()).to_vec()
}

fn encode_vector(vector: &[f32]) -> Vec<u8> {
    vector
        .iter()
        .flat_map(|value| value.to_le_bytes())
        .collect()
}

fn decode_vector(bytes: &[u8]) -> Result<Vec<f32>> {
    anyhow::ensure!(
        bytes.len() == EMBEDDING_DIMENSION * 4,
        "cached embedding has the wrong size"
    );
    let (chunks, _) = bytes.as_chunks::<4>();
    Ok(chunks
        .iter()
        .map(|chunk| f32::from_le_bytes(*chunk))
        .collect())
}

fn page_embedding_text(page: &PendingPage) -> String {
    format!(
        "{}\n{}\n{}",
        page.title,
        page.description,
        page.body
            .chars()
            .take(EMBEDDING_BODY_CHARS)
            .collect::<String>()
    )
}

fn media_embedding_text(item: &PendingMedia) -> String {
    format!("{}\n{}\n{}", item.title, item.description, item.page_url)
}

fn page_document(page: &PendingPage, embedding: &[f32]) -> Value {
    let analysis = analyze_content(&page.title, &page.body, page.outgoing_links);
    let host = page.host.as_str();
    let known_spam_host = is_known_spam_host(host);
    let page_spam = if known_spam_host {
        analysis.spam_risk.max(0.98)
    } else {
        analysis.spam_risk
    };
    let mut spam_signals = analysis.signals.clone();
    if known_spam_host {
        spam_signals.push(5);
    }
    let authority_multiplier = (1.0 + 0.15 * (page.inbound_sites as f32).ln_1p()).min(1.6);
    let spam_factor = legacy_spam_rank_factor(LegacySpamSignals {
        host,
        page_spam,
        page_spam_scored: true,
        site_spam: 0.0,
        page_quality: analysis.quality,
        site_quality: page.site_quality.clamp(0.0, 1.0),
        trusted: page.site_trusted,
        about_subject: false,
    });
    let mut fields = json!({
        "doc_type": "page",
        "url": page.url.as_str(),
        "site_host": host,
        "domain": index_stem_text(&host.replace('.', " ")),
        "domain_surface": surface_text(&host.replace('.', " ")),
        "domain_exact": host.strip_prefix("www.").unwrap_or(host).to_ascii_lowercase(),
        "title": index_stem_text(&page.title),
        "title_surface": surface_text(&page.title),
        "title_display": page.title.as_str(),
        "description": index_stem_text(&page.description),
        "description_surface": surface_text(&page.description),
        "description_display": page.description.as_str(),
        "body": index_stem_text(&page.body),
        "body_surface": surface_text(&page.body),
        "body_preview": page.body.chars().take(5_000).collect::<String>(),
        "anchor": "",
        "anchor_surface": "",
        "language": page.language.as_str(),
        "fetched_at": page.fetched_at,
        "quality": analysis.quality,
        "spam_risk": page_spam,
        "page_spam": page_spam,
        "page_spam_scored": true,
        "site_spam": 0.0,
        "site_quality": page.site_quality.clamp(0.0, 1.0),
        "site_trust": if page.site_trusted { 1.0 } else { 0.0 },
        "site_distrust": 0.0,
        "site_copied": 0.0,
        "site_pages": 0,
        "trusted": page.site_trusted,
        "availability": "unchecked",
        "availability_checked_at": 0,
        "inbound_sites": page.inbound_sites as i64,
        "pagerank": 0.0,
        "authority": ((authority_multiplier - 1.0) / 0.6).clamp(0.0, 1.0),
        "authority_multiplier": authority_multiplier,
        "spam_rank_factor": spam_factor,
        "spam_signals": spam_signals,
        "spam_score_version": 1,
        "spam_signals_version": 1,
        "active": true,
        "embedding": {"values": embedding}
    });
    if let Some(published_at) = page.published_at {
        fields["published_at"] = json!(published_at);
    }
    if let Some(fingerprint) = duplicate_fingerprint(&page.body) {
        fields["duplicate_fingerprint"] = json!(fingerprint as i64);
    }
    json!({"fields": fields})
}

fn media_document(item: &PendingMedia, embedding: &[f32]) -> Value {
    let host = item.page_host.as_str();
    let analysis = analyze_content(&item.page_title, &item.page_body, item.page_outgoing_links);
    let known_spam_host = is_known_spam_host(host);
    let page_spam = if known_spam_host {
        analysis.spam_risk.max(0.98)
    } else {
        analysis.spam_risk
    };
    let mut spam_signals = analysis.signals.clone();
    if known_spam_host {
        spam_signals.push(5);
    }
    let authority_multiplier = (1.0 + 0.15 * (item.inbound_sites as f32).ln_1p()).min(1.6);
    let spam_factor = legacy_spam_rank_factor(LegacySpamSignals {
        host,
        page_spam,
        page_spam_scored: true,
        site_spam: 0.0,
        page_quality: analysis.quality,
        site_quality: item.site_quality.clamp(0.0, 1.0),
        trusted: item.site_trusted,
        about_subject: false,
    });
    let mut fields = json!({
        "doc_type": "media",
        "url": item.media_url.as_str(),
        "site_host": host,
        "domain": index_stem_text(&host.replace('.', " ")),
        "domain_surface": surface_text(&host.replace('.', " ")),
        "domain_exact": host.strip_prefix("www.").unwrap_or(host).to_ascii_lowercase(),
        "title": index_stem_text(&item.title),
        "title_surface": surface_text(&item.title),
        "title_display": item.title.as_str(),
        "description": index_stem_text(&item.description),
        "description_surface": surface_text(&item.description),
        "description_display": item.description.as_str(),
        "body": "",
        "body_surface": "",
        "body_preview": "",
        "anchor": "",
        "anchor_surface": "",
        "language": "und",
        "page_url": item.page_url.as_str(),
        "media_type": item.media_type.as_str(),
        "active": item.active,
        "quality": analysis.quality,
        "spam_risk": page_spam,
        "page_spam": page_spam,
        "page_spam_scored": true,
        "site_spam": 0.0,
        "site_quality": item.site_quality.clamp(0.0, 1.0),
        "site_trust": if item.site_trusted { 1.0 } else { 0.0 },
        "site_distrust": 0.0,
        "site_copied": 0.0,
        "site_pages": 0,
        "trusted": item.site_trusted,
        "availability": "unchecked",
        "availability_checked_at": 0,
        "inbound_sites": item.inbound_sites as i64,
        "pagerank": 0.0,
        "authority": ((authority_multiplier - 1.0) / 0.6).clamp(0.0, 1.0),
        "authority_multiplier": authority_multiplier,
        "spam_rank_factor": spam_factor,
        "spam_signals": spam_signals,
        "spam_score_version": 1,
        "spam_signals_version": 1,
        "embedding": {"values": embedding}
    });
    if let Some(width) = item.width {
        fields["width"] = json!(width);
    }
    if let Some(height) = item.height {
        fields["height"] = json!(height);
    }
    json!({"fields": fields})
}

fn document_id(kind: &str, value: &str) -> String {
    let digest = Sha256::digest(format!("{kind}\0{value}").as_bytes());
    digest.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn response_children(value: &Value) -> &[Value] {
    value
        .pointer("/root/children")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[])
}

fn make_snippet(body: &str, query: &str) -> String {
    let body = body.trim();
    if body.is_empty() {
        return String::new();
    }

    let normalized_query = query_terms(query);
    let match_byte = body
        .split_whitespace()
        .find(|word| {
            let normalized_word = index_text(word);
            normalized_query.iter().any(|term| {
                normalized_word
                    .split_whitespace()
                    .any(|indexed_term| indexed_term == term)
            })
        })
        .and_then(|word| body.find(word))
        .unwrap_or(0);
    let chars = body.chars().collect::<Vec<_>>();
    let match_char = body[..match_byte].chars().count();
    let mut start = match_char.saturating_sub(100);
    while start > 0 && !chars[start].is_whitespace() {
        start -= 1;
    }
    let mut end = (start + 260).min(chars.len());
    while end < chars.len() && !chars[end].is_whitespace() {
        end += 1;
    }
    let mut snippet = chars[start..end].iter().collect::<String>();
    snippet = snippet.trim().to_owned();
    if start > 0 {
        snippet.insert(0, '…');
    }
    if end < chars.len() {
        snippet.push('…');
    }
    snippet
}

fn field_string(fields: &Value, name: &str) -> String {
    fields
        .get(name)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned()
}

fn as_u64(value: &Value) -> Option<u64> {
    value
        .as_u64()
        .or_else(|| value.as_i64().map(|number| number as u64))
}

fn as_i64(value: &Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_u64().map(|number| number as i64))
}

fn normalize_relevance(value: f32) -> f32 {
    if !value.is_finite() || value <= 0.0 {
        0.0
    } else {
        1.0 - (-value).exp()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn document_ids_are_stable_and_namespaced() {
        assert_eq!(
            document_id("page", "https://example.test/"),
            document_id("page", "https://example.test/")
        );
        assert_ne!(
            document_id("page", "https://example.test/"),
            document_id("media", "https://example.test/")
        );
    }

    #[test]
    fn live_page_documents_apply_host_spam_and_independent_link_authority() {
        let page = PendingPage {
            url: "https://promo-1xbet.example/article".into(),
            revision: 1,
            host: "promo-1xbet.example".into(),
            title: "خبر و اطلاعات".into(),
            description: "توضیحات".into(),
            body: "این یک متن فارسی معمولی برای بررسی رتبه‌بندی صفحه است. ".repeat(20),
            language: "fa".into(),
            published_at: None,
            fetched_at: 1_700_000_000,
            outgoing_links: 2,
            inbound_sites: 8,
            site_quality: 0.8,
            site_trusted: false,
        };
        let document = page_document(&page, &[0.0; EMBEDDING_DIMENSION]);
        let fields = document.get("fields").unwrap();
        assert!(fields["page_spam"].as_f64().unwrap() >= 0.95);
        assert!(fields["authority_multiplier"].as_f64().unwrap() > 1.0);
        assert!(
            fields["spam_signals"]
                .as_array()
                .unwrap()
                .contains(&json!(5))
        );
        assert_eq!(fields["inbound_sites"], json!(8));
    }

    #[test]
    fn media_documents_inherit_parent_page_spam_and_authority() {
        let media = PendingMedia {
            id: 1,
            revision: 1,
            page_url: "https://promo-1xbet.example/article".into(),
            page_host: "promo-1xbet.example".into(),
            media_url: "https://cdn.example/image.jpg".into(),
            media_type: "image".into(),
            title: "تصویر".into(),
            description: "توضیح تصویر".into(),
            width: Some(640),
            height: Some(480),
            active: true,
            page_title: "خبر و اطلاعات".into(),
            page_body: "این یک متن فارسی معمولی برای بررسی رتبه‌بندی صفحه است. ".repeat(20),
            page_outgoing_links: 2,
            inbound_sites: 8,
            site_quality: 0.8,
            site_trusted: false,
        };
        let document = media_document(&media, &[0.0; EMBEDDING_DIMENSION]);
        let fields = document.get("fields").unwrap();
        assert!(fields["page_spam"].as_f64().unwrap() >= 0.95);
        assert!(fields["authority_multiplier"].as_f64().unwrap() > 1.0);
        assert!(
            fields["spam_signals"]
                .as_array()
                .unwrap()
                .contains(&json!(5))
        );
    }

    #[test]
    fn response_helpers_handle_missing_and_signed_fingerprints() {
        assert!(response_children(&json!({"root":{"children":[]}})).is_empty());
        assert_eq!(as_u64(&json!(-1)), Some(u64::MAX));
        assert_eq!(as_i64(&json!(7)), Some(7));
    }

    #[test]
    fn snippets_center_on_query_terms_and_stay_bounded() {
        let body = format!(
            "{} عبارت هدف در این بخش قرار دارد {}",
            "متن ".repeat(80),
            "پایان ".repeat(80)
        );
        let snippet = make_snippet(&body, "عبارت هدف");
        assert!(snippet.contains("عبارت هدف"));
        assert!(snippet.starts_with('…'));
        assert!(snippet.chars().count() <= 280);
    }

    #[test]
    fn snippets_fall_back_to_the_start_and_handle_empty_content() {
        let snippet = make_snippet("متن فارسی برای نتیجه جست‌وجو", "عبارت ناموجود");
        assert!(snippet.starts_with("متن فارسی"));
        assert!(make_snippet("", "هر چیزی").is_empty());
    }

    #[test]
    fn embeddings_must_use_the_expected_dimension() {
        assert_eq!(EMBEDDING_DIMENSION, 384);
    }
}

#[cfg(test)]
mod embedding_cache_tests {
    use super::*;

    #[test]
    fn input_hash_matches_the_python_builder() {
        let hex = embedding_input_hash("passage: سلام")
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        assert_eq!(
            hex,
            "d1287b146170f9064fbb393ea2a9148fa2c0a31816f724b1adafbc86b9d7820f"
        );
    }

    #[test]
    fn vectors_round_trip_bit_exactly() -> Result<()> {
        let vector = (0..EMBEDDING_DIMENSION)
            .map(|i| i as f32 / 7.0)
            .collect::<Vec<_>>();
        assert_eq!(decode_vector(&encode_vector(&vector))?, vector);
        Ok(())
    }
}
