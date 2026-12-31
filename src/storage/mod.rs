use std::{
    path::Path,
    process::{Command, Stdio},
    time::Duration,
};

use anyhow::{Context, Result, bail};
use percent_encoding::percent_decode_str;
use sqlx::{PgPool, Row, postgres::PgPoolOptions};

static MIGRATOR: sqlx::migrate::Migrator = sqlx::migrate!("./migrations");

#[derive(Clone, Debug)]
pub struct PageRecord {
    pub url: String,
    pub host: String,
    pub canonical_url: Option<String>,
    pub title: String,
    pub description: String,
    pub body: String,
    pub language: String,
    pub content_hash: String,
    pub published_at: Option<i64>,
    pub fetched_at: i64,
    pub http_status: u16,
}
#[derive(Clone, Debug)]
pub struct PageText {
    pub url: String,
    pub title: String,
    pub description: String,
    pub body: String,
}
#[derive(Clone, Debug)]
pub struct PendingPage {
    pub url: String,
    pub revision: i64,
    pub host: String,
    pub title: String,
    pub description: String,
    pub body: String,
    pub language: String,
    pub published_at: Option<i64>,
    pub fetched_at: i64,
    pub outgoing_links: usize,
    pub inbound_sites: usize,
    pub site_quality: f32,
    pub site_trusted: bool,
}
#[derive(Clone, Debug)]
pub struct PendingMedia {
    pub id: i64,
    pub revision: i64,
    pub page_url: String,
    pub page_host: String,
    pub media_url: String,
    pub media_type: String,
    pub title: String,
    pub description: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub active: bool,
    pub page_title: String,
    pub page_body: String,
    pub page_outgoing_links: usize,
    pub inbound_sites: usize,
    pub site_quality: f32,
    pub site_trusted: bool,
}
#[derive(Clone, Debug)]
pub struct QueueItem {
    pub url: String,
    pub host: String,
    pub depth: u32,
    pub attempts: u32,
    pub kind: String,
}
#[derive(Clone, Debug)]
pub struct LinkRecord {
    pub url: String,
    pub anchor: String,
    pub host: String,
    pub depth: u32,
}
#[derive(Clone, Debug)]
pub struct MediaRecord {
    pub url: String,
    pub media_type: String,
    pub title: String,
    pub description: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
}

pub struct Storage {
    pool: PgPool,
    database_url: String,
}

impl Storage {
    /// Connects to PostgreSQL using an asynchronous bounded pool and applies
    /// Paida2's own idempotent schema. It never imports any external data.
    pub async fn open(database_url: &str) -> Result<Self> {
        anyhow::ensure!(
            database_url.starts_with("postgres://") || database_url.starts_with("postgresql://"),
            "PAIDA_DATABASE_URL must be a PostgreSQL connection URL"
        );
        let pool = PgPoolOptions::new()
            .min_connections(1)
            .max_connections(32)
            .acquire_timeout(Duration::from_secs(8))
            .idle_timeout(Duration::from_secs(300))
            .max_lifetime(Duration::from_secs(1800))
            .connect(database_url)
            .await
            .context("could not connect to PostgreSQL")?;
        MIGRATOR
            .run(&pool)
            .await
            .context("could not apply Paida2 PostgreSQL migrations")?;
        Ok(Self {
            pool,
            database_url: database_url.to_owned(),
        })
    }

    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    /// Acquire a database-wide transactional lock for the Vespa indexer.
    /// Keeping this transaction open across a feed batch serializes all app replicas,
    /// so a delayed older feed cannot overwrite a newer completed feed.
    pub async fn try_indexer_lock(&self) -> Result<Option<sqlx::Transaction<'_, sqlx::Postgres>>> {
        let mut transaction = self.pool.begin().await?;
        let acquired: bool = sqlx::query_scalar("SELECT pg_try_advisory_xact_lock($1)")
            .bind(0x5041_4944_4149_4E44_i64)
            .fetch_one(&mut *transaction)
            .await?;
        if acquired {
            Ok(Some(transaction))
        } else {
            transaction.rollback().await?;
            Ok(None)
        }
    }

    pub async fn save_page(&self, page: &PageRecord) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        sqlx::query(
            r#"INSERT INTO pages(
                url,host,canonical_url,title,description,body,language,content_hash,
                published_at,fetched_at,http_status,created_at,updated_at
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$10,$10)
            ON CONFLICT(url) DO UPDATE SET
                host=EXCLUDED.host,canonical_url=EXCLUDED.canonical_url,
                title=EXCLUDED.title,description=EXCLUDED.description,body=EXCLUDED.body,
                language=EXCLUDED.language,content_hash=EXCLUDED.content_hash,
                published_at=EXCLUDED.published_at,fetched_at=EXCLUDED.fetched_at,
                http_status=EXCLUDED.http_status,
                revision=CASE WHEN pages.content_hash <> EXCLUDED.content_hash
                    OR pages.title <> EXCLUDED.title
                    OR pages.description <> EXCLUDED.description
                    OR pages.body <> EXCLUDED.body
                    OR pages.language <> EXCLUDED.language
                    OR pages.published_at IS DISTINCT FROM EXCLUDED.published_at
                    THEN pages.revision + 1 ELSE pages.revision END,
                indexed_at=CASE WHEN pages.content_hash <> EXCLUDED.content_hash
                    OR pages.title <> EXCLUDED.title
                    OR pages.description <> EXCLUDED.description
                    OR pages.body <> EXCLUDED.body
                    OR pages.language <> EXCLUDED.language
                    OR pages.published_at IS DISTINCT FROM EXCLUDED.published_at
                    THEN NULL ELSE pages.indexed_at END,
                updated_at=EXCLUDED.updated_at"#,
        )
        .bind(&page.url)
        .bind(&page.host)
        .bind(&page.canonical_url)
        .bind(&page.title)
        .bind(&page.description)
        .bind(&page.body)
        .bind(&page.language)
        .bind(&page.content_hash)
        .bind(page.published_at)
        .bind(page.fetched_at)
        .bind(i16::try_from(page.http_status).unwrap_or(500))
        .execute(&mut *tx)
        .await?;

        sqlx::query(
            "INSERT INTO hosts(host,first_seen,last_seen) VALUES ($1,$2,$2)
             ON CONFLICT(host) DO UPDATE SET last_seen=GREATEST(hosts.last_seen,EXCLUDED.last_seen)"
        )
        .bind(&page.host).bind(page.fetched_at).execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(())
    }

    /// Fetch only a few original page texts selected by Vespa.
    /// PostgreSQL keeps the unexpanded text used for user-facing citations.
    pub async fn answer_pages(&self, urls: &[String]) -> Result<Vec<PageText>> {
        let urls = urls.iter().take(5).cloned().collect::<Vec<_>>();
        if urls.is_empty() {
            return Ok(Vec::new());
        }

        let rows = sqlx::query(
            "SELECT url,title,description,LEFT(body,16000) AS body
             FROM pages
             WHERE url = ANY($1::text[])
             ORDER BY array_position($1::text[], url)",
        )
        .bind(urls)
        .fetch_all(&self.pool)
        .await?;

        rows.into_iter()
            .map(|row| {
                Ok(PageText {
                    url: row.try_get("url")?,
                    title: row.try_get("title")?,
                    description: row.try_get("description")?,
                    body: row.try_get("body")?,
                })
            })
            .collect()
    }

    pub async fn pending_pages(&self, limit: usize) -> Result<Vec<PendingPage>> {
        let rows = sqlx::query(
            "SELECT pages.url,pages.revision,pages.host,pages.title,pages.description,
                    pages.body,pages.language,pages.published_at,pages.fetched_at,
                    (SELECT COUNT(*) FROM links WHERE links.source_url=pages.url) AS outgoing_links,
                    (SELECT COUNT(DISTINCT source_pages.host)
                     FROM links inbound
                     JOIN pages source_pages ON source_pages.url=inbound.source_url
                     WHERE inbound.target_url=pages.url AND source_pages.host<>pages.host
                       AND regexp_replace(lower(source_pages.host),
                           '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
                           ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)') AS inbound_sites,
                    COALESCE(NULLIF(hosts.quality_score,0.0),0.5)::real AS site_quality,
                    COALESCE(hosts.trusted,FALSE) AS site_trusted
             FROM pages
             LEFT JOIN hosts ON hosts.host=pages.host
             WHERE pages.indexed_at IS NULL ORDER BY pages.id LIMIT $1",
        )
        .bind(limit.clamp(1, 10_000) as i64)
        .fetch_all(&self.pool)
        .await?;
        rows.into_iter()
            .map(|row| {
                Ok(PendingPage {
                    url: row.try_get("url")?,
                    revision: row.try_get("revision")?,
                    host: row.try_get("host")?,
                    title: row.try_get("title")?,
                    description: row.try_get("description")?,
                    body: row.try_get("body")?,
                    language: row.try_get("language")?,
                    published_at: row.try_get("published_at")?,
                    fetched_at: row.try_get("fetched_at")?,
                    outgoing_links: usize::try_from(row.try_get::<i64, _>("outgoing_links")?)
                        .unwrap_or(usize::MAX),
                    inbound_sites: usize::try_from(row.try_get::<i64, _>("inbound_sites")?)
                        .unwrap_or(0),
                    site_quality: row.try_get("site_quality")?,
                    site_trusted: row.try_get("site_trusted")?,
                })
            })
            .collect()
    }

    /// Acknowledge only the exact page revisions that were fed to Vespa.
    /// A concurrent recrawl increments revision and therefore remains pending.
    pub async fn mark_indexed(&self, pages: &[PendingPage], indexed_at: i64) -> Result<()> {
        if pages.is_empty() {
            return Ok(());
        }
        let urls = pages
            .iter()
            .map(|page| page.url.clone())
            .collect::<Vec<_>>();
        let revisions = pages.iter().map(|page| page.revision).collect::<Vec<_>>();
        sqlx::query(
            "UPDATE pages AS p SET indexed_at=$1
             FROM unnest($2::text[], $3::bigint[]) AS pending(url, revision)
             WHERE p.url=pending.url AND p.revision=pending.revision",
        )
        .bind(indexed_at)
        .bind(urls)
        .bind(revisions)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn pending_media(&self, limit: usize) -> Result<Vec<PendingMedia>> {
        let rows = sqlx::query(
            "SELECT media.id,media.revision,media.page_url,pages.host AS page_host,media.media_url,
                    media.media_type,media.title,media.description,media.width,
                    media.height,media.active,pages.title AS page_title,LEFT(pages.body,8000) AS page_body,
                    (SELECT COUNT(*) FROM links WHERE links.source_url=pages.url) AS page_outgoing_links,
                    (SELECT COUNT(DISTINCT source_pages.host)
                     FROM links inbound
                     JOIN pages source_pages ON source_pages.url=inbound.source_url
                     WHERE inbound.target_url=pages.url AND source_pages.host<>pages.host
                       AND regexp_replace(lower(source_pages.host),
                           '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
                           ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)') AS inbound_sites,
                    COALESCE(NULLIF(hosts.quality_score,0.0),0.5)::real AS site_quality,
                    COALESCE(hosts.trusted,FALSE) AS site_trusted
             FROM media JOIN pages ON pages.url=media.page_url
             LEFT JOIN hosts ON hosts.host=pages.host
             WHERE media.indexed_at IS NULL ORDER BY media.id LIMIT $1",
        )
        .bind(limit.clamp(1, 10_000) as i64)
        .fetch_all(&self.pool)
        .await?;
        rows.into_iter()
            .map(|row| {
                let width: Option<i32> = row.try_get("width")?;
                let height: Option<i32> = row.try_get("height")?;
                Ok(PendingMedia {
                    id: row.try_get("id")?,
                    revision: row.try_get("revision")?,
                    page_url: row.try_get("page_url")?,
                    page_host: row.try_get("page_host")?,
                    media_url: row.try_get("media_url")?,
                    media_type: row.try_get("media_type")?,
                    title: row.try_get("title")?,
                    description: row.try_get("description")?,
                    width: width.and_then(|v| u32::try_from(v).ok()),
                    height: height.and_then(|v| u32::try_from(v).ok()),
                    active: row.try_get("active")?,
                    page_title: row.try_get("page_title")?,
                    page_body: row.try_get("page_body")?,
                    page_outgoing_links: usize::try_from(
                        row.try_get::<i64, _>("page_outgoing_links")?,
                    )
                    .unwrap_or(usize::MAX),
                    inbound_sites: usize::try_from(row.try_get::<i64, _>("inbound_sites")?)
                        .unwrap_or(0),
                    site_quality: row.try_get("site_quality")?,
                    site_trusted: row.try_get("site_trusted")?,
                })
            })
            .collect()
    }

    /// Acknowledge only the exact media revisions that were fed or deleted in Vespa.
    pub async fn mark_media_indexed(&self, media: &[PendingMedia], indexed_at: i64) -> Result<()> {
        if media.is_empty() {
            return Ok(());
        }
        let ids = media.iter().map(|item| item.id).collect::<Vec<_>>();
        let revisions = media.iter().map(|item| item.revision).collect::<Vec<_>>();
        sqlx::query(
            "UPDATE media AS m SET indexed_at=$1
             FROM unnest($2::bigint[], $3::bigint[]) AS pending(id, revision)
             WHERE m.id=pending.id AND m.revision=pending.revision",
        )
        .bind(indexed_at)
        .bind(ids)
        .bind(revisions)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn enqueue(
        &self,
        url: &str,
        host: &str,
        depth: u32,
        priority: f64,
        scheduled_at: i64,
    ) -> Result<bool> {
        let result = sqlx::query(
            "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at)
             VALUES ($1,$2,$3,$4,$5) ON CONFLICT(url) DO NOTHING",
        )
        .bind(url)
        .bind(host)
        .bind(i32::try_from(depth).unwrap_or(i32::MAX))
        .bind(priority)
        .bind(scheduled_at)
        .execute(&self.pool)
        .await?;
        Ok(result.rows_affected() == 1)
    }

    pub async fn enqueue_sitemap(&self, url: &str, host: &str, now: i64) -> Result<bool> {
        let mut tx = self.pool.begin().await?;
        sqlx::query(
            "INSERT INTO sitemap_registry(url,discovered_at,next_refresh_at)
             VALUES ($1,$2,0) ON CONFLICT(url) DO NOTHING",
        )
        .bind(url)
        .bind(now)
        .execute(&mut *tx)
        .await?;
        let scheduled = sqlx::query(
            "UPDATE sitemap_registry SET next_refresh_at=$2
             WHERE url=$1 AND next_refresh_at <= $3 RETURNING url",
        )
        .bind(url)
        .bind(now.saturating_add(86_400))
        .bind(now)
        .fetch_optional(&mut *tx)
        .await?
        .is_some();
        if scheduled {
            sqlx::query(
                "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at,kind)
                 VALUES ($1,$2,0,0.5,$3,'sitemap') ON CONFLICT(url) DO NOTHING",
            )
            .bind(url)
            .bind(host)
            .bind(now)
            .execute(&mut *tx)
            .await?;
        }
        tx.commit().await?;
        Ok(scheduled)
    }

    /// Concurrent workers claim disjoint leases with FOR UPDATE SKIP LOCKED.
    /// The anti-join ensures that one batch takes no more than one URL per host.
    pub async fn claim_due(&self, now: i64, limit: usize) -> Result<Vec<QueueItem>> {
        let mut tx = self.pool.begin().await?;
        let rows = sqlx::query(
            r#"SELECT q.url,q.host,q.depth,q.attempts,q.kind
               FROM crawl_queue q
               WHERE q.scheduled_at <= $1
                 AND (q.claimed_at IS NULL OR q.claimed_at <= $2)
                 AND NOT EXISTS (
                     SELECT 1 FROM crawl_queue b
                     WHERE b.host=q.host AND b.scheduled_at <= $1
                       AND (b.claimed_at IS NULL OR b.claimed_at <= $2)
                       AND (b.priority > q.priority
                         OR (b.priority=q.priority AND b.scheduled_at < q.scheduled_at)
                         OR (b.priority=q.priority AND b.scheduled_at=q.scheduled_at AND b.url < q.url))
                 )
               ORDER BY q.priority DESC,q.scheduled_at ASC,q.url ASC
               LIMIT $3 FOR UPDATE OF q SKIP LOCKED"#
        ).bind(now).bind(now.saturating_sub(60))
            .bind(limit.clamp(1, 1000) as i64).fetch_all(&mut *tx).await?;
        let mut items = Vec::with_capacity(rows.len());
        for row in rows {
            let item = QueueItem {
                url: row.try_get("url")?,
                host: row.try_get("host")?,
                depth: u32::try_from(row.try_get::<i32, _>("depth")?).unwrap_or(0),
                attempts: u32::try_from(row.try_get::<i32, _>("attempts")?).unwrap_or(0),
                kind: row.try_get("kind")?,
            };
            sqlx::query("UPDATE crawl_queue SET claimed_at=$1 WHERE url=$2")
                .bind(now)
                .bind(&item.url)
                .execute(&mut *tx)
                .await?;
            items.push(item);
        }
        tx.commit().await?;
        Ok(items)
    }

    pub async fn finish_queue_item(&self, url: &str) -> Result<()> {
        sqlx::query("DELETE FROM crawl_queue WHERE url=$1")
            .bind(url)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn retry_queue_item(&self, url: &str, next_at: i64, error: &str) -> Result<()> {
        sqlx::query(
            "UPDATE crawl_queue SET attempts=attempts+1,scheduled_at=$2,
             claimed_at=NULL,last_error=$3 WHERE url=$1",
        )
        .bind(url)
        .bind(next_at)
        .bind(error.chars().take(500).collect::<String>())
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn save_robots(
        &self,
        origin: &str,
        body: &[u8],
        fetched_at: i64,
        expires_at: i64,
    ) -> Result<()> {
        sqlx::query(
            "INSERT INTO robots(origin,body,fetched_at,expires_at) VALUES ($1,$2,$3,$4)
             ON CONFLICT(origin) DO UPDATE SET body=EXCLUDED.body,
             fetched_at=EXCLUDED.fetched_at,expires_at=EXCLUDED.expires_at",
        )
        .bind(origin)
        .bind(body)
        .bind(fetched_at)
        .bind(expires_at)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn robots(&self, origin: &str, now: i64) -> Result<Option<Vec<u8>>> {
        Ok(
            sqlx::query_scalar("SELECT body FROM robots WHERE origin=$1 AND expires_at>$2")
                .bind(origin)
                .bind(now)
                .fetch_optional(&self.pool)
                .await?,
        )
    }

    pub async fn save_edges(
        &self,
        source_url: &str,
        links: &[LinkRecord],
        media: &[MediaRecord],
        observed_at: i64,
    ) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        for link in links {
            sqlx::query(
                "INSERT INTO links(source_url,target_url,anchor_text,observed_at) VALUES ($1,$2,$3,$4)
                 ON CONFLICT(source_url,target_url) DO UPDATE SET anchor_text=EXCLUDED.anchor_text,observed_at=EXCLUDED.observed_at"
            ).bind(source_url).bind(&link.url).bind(&link.anchor).bind(observed_at)
                .execute(&mut *tx).await?;
            sqlx::query(
                "INSERT INTO hosts(host,first_seen,last_seen) VALUES ($1,$2,$2)
                 ON CONFLICT(host) DO UPDATE SET last_seen=GREATEST(hosts.last_seen,EXCLUDED.last_seen)"
            ).bind(&link.host).bind(observed_at).execute(&mut *tx).await?;
            sqlx::query(
                "INSERT INTO crawl_queue(url,host,depth,priority,scheduled_at)
                 VALUES ($1,$2,$3,0.0,$4) ON CONFLICT(url) DO NOTHING",
            )
            .bind(&link.url)
            .bind(&link.host)
            .bind(i32::try_from(link.depth).unwrap_or(i32::MAX))
            .bind(observed_at)
            .execute(&mut *tx)
            .await?;
        }
        // Only media that disappeared from the page is deactivated; an unchanged
        // recrawl must not put every image back into the outbox.
        let (kept_urls, kept_types): (Vec<String>, Vec<String>) = media
            .iter()
            .map(|item| (item.url.clone(), item.media_type.clone()))
            .unzip();
        sqlx::query(
            "UPDATE media SET active=FALSE,indexed_at=NULL,revision=revision+1
             WHERE page_url=$1 AND active=TRUE
               AND (media_url,media_type) NOT IN
                   (SELECT u,t FROM unnest($2::text[], $3::text[]) AS kept(u,t))",
        )
        .bind(source_url)
        .bind(kept_urls)
        .bind(kept_types)
        .execute(&mut *tx)
        .await?;
        for item in media {
            if item.media_type != "image" && item.media_type != "video" {
                continue;
            }
            // A pending parent page means its ranking signals changed, and media
            // documents copy those signals, so they are fed again too.
            sqlx::query(
                r#"INSERT INTO media(page_url,media_url,media_type,title,description,width,height,first_seen,last_seen,active,indexed_at)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$8,TRUE,NULL)
                   ON CONFLICT(page_url,media_url,media_type) DO UPDATE SET
                   title=EXCLUDED.title,description=EXCLUDED.description,width=EXCLUDED.width,
                   height=EXCLUDED.height,last_seen=EXCLUDED.last_seen,active=TRUE,
                   indexed_at=CASE WHEN NOT media.active
                       OR media.title IS DISTINCT FROM EXCLUDED.title
                       OR media.description IS DISTINCT FROM EXCLUDED.description
                       OR media.width IS DISTINCT FROM EXCLUDED.width
                       OR media.height IS DISTINCT FROM EXCLUDED.height
                       OR EXISTS(SELECT 1 FROM pages p WHERE p.url=media.page_url AND p.indexed_at IS NULL)
                       THEN NULL ELSE media.indexed_at END,
                   revision=CASE WHEN NOT media.active
                       OR media.title IS DISTINCT FROM EXCLUDED.title
                       OR media.description IS DISTINCT FROM EXCLUDED.description
                       OR media.width IS DISTINCT FROM EXCLUDED.width
                       OR media.height IS DISTINCT FROM EXCLUDED.height
                       OR EXISTS(SELECT 1 FROM pages p WHERE p.url=media.page_url AND p.indexed_at IS NULL)
                       THEN media.revision + 1 ELSE media.revision END"#
            ).bind(source_url).bind(&item.url).bind(&item.media_type).bind(&item.title)
                .bind(&item.description)
                .bind(item.width.and_then(|v| i32::try_from(v).ok()))
                .bind(item.height.and_then(|v| i32::try_from(v).ok()))
                .bind(observed_at).execute(&mut *tx).await?;
        }
        tx.commit().await?;
        Ok(())
    }

    /// Record aggregate-friendly search telemetry. No IP, user-agent, or session identifier is stored.
    pub async fn record_search_event(
        &self,
        query: &str,
        category: &str,
        results: usize,
        elapsed_ms: u128,
        now: i64,
    ) -> Result<()> {
        let query = query.trim();
        if query.is_empty()
            || query.chars().count() > 256
            || !matches!(category, "web" | "news" | "image" | "video")
        {
            return Ok(());
        }
        let id: i64 = sqlx::query_scalar("INSERT INTO search_events(query,category,results_count,elapsed_ms,created_at) VALUES($1,$2,$3,$4,$5) RETURNING id")
            .bind(query).bind(category)
            .bind(i32::try_from(results).unwrap_or(i32::MAX))
            .bind(i32::try_from(elapsed_ms).unwrap_or(i32::MAX))
            .bind(now).fetch_one(&self.pool).await?;
        // Run retention cleanup once per 128 events, not on every public search.
        if id % 128 == 0 {
            sqlx::query("DELETE FROM search_events WHERE created_at < $1")
                .bind(now.saturating_sub(30 * 86_400))
                .execute(&self.pool)
                .await?;
        }
        Ok(())
    }

    pub async fn record_admin_audit(
        &self,
        action: &str,
        details: serde_json::Value,
        now: i64,
    ) -> Result<()> {
        self.record_admin_audit_as("admin", action, details, now)
            .await
    }

    pub async fn record_admin_audit_as(
        &self,
        actor: &str,
        action: &str,
        details: serde_json::Value,
        now: i64,
    ) -> Result<()> {
        let actor = actor.chars().take(64).collect::<String>();
        sqlx::query("INSERT INTO admin_audit(actor,action,details,created_at) VALUES($1,$2,$3,$4)")
            .bind(actor)
            .bind(action)
            .bind(details)
            .bind(now)
            .execute(&self.pool)
            .await?;
        sqlx::query("DELETE FROM admin_audit WHERE created_at < $1")
            .bind(now.saturating_sub(365 * 86_400))
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn admin_analytics(&self, days: i64) -> Result<serde_json::Value> {
        let days = days.clamp(1, 90);
        let cutoff = crate::engine::unix_now().saturating_sub(days * 86_400);
        let totals = sqlx::query("SELECT COUNT(*) AS searches, COUNT(*) FILTER(WHERE results_count=0) AS zero_results, COALESCE(AVG(elapsed_ms),0)::BIGINT AS avg_ms FROM search_events WHERE created_at >= $1")
            .bind(cutoff).fetch_one(&self.pool).await?;
        let daily = sqlx::query("SELECT to_char(to_timestamp(created_at)::date,'YYYY-MM-DD') AS day, COUNT(*) AS searches, COUNT(*) FILTER(WHERE results_count=0) AS zero_results FROM search_events WHERE created_at >= $1 GROUP BY to_timestamp(created_at)::date ORDER BY to_timestamp(created_at)::date")
            .bind(cutoff).fetch_all(&self.pool).await?;
        let top = sqlx::query("SELECT query, COUNT(*) AS count, COUNT(*) FILTER(WHERE results_count=0) AS zero_results FROM search_events WHERE created_at >= $1 GROUP BY query ORDER BY count DESC, query LIMIT 20")
            .bind(cutoff).fetch_all(&self.pool).await?;
        let categories = sqlx::query("SELECT category,COUNT(*) AS searches,COUNT(*) FILTER(WHERE results_count=0) AS zero_results,COALESCE(AVG(elapsed_ms),0)::BIGINT AS avg_ms FROM search_events WHERE created_at >= $1 GROUP BY category ORDER BY category")
            .bind(cutoff).fetch_all(&self.pool).await?;
        let daily = daily.into_iter().map(|r| Ok(serde_json::json!({"day":r.try_get::<String,_>("day")?,"searches":r.try_get::<i64,_>("searches")?,"zero_results":r.try_get::<i64,_>("zero_results")?}))).collect::<Result<Vec<_>>>()?;
        let top = top.into_iter().map(|r| Ok(serde_json::json!({"query":r.try_get::<String,_>("query")?,"count":r.try_get::<i64,_>("count")?,"zero_results":r.try_get::<i64,_>("zero_results")?}))).collect::<Result<Vec<_>>>()?;
        let categories = categories.into_iter().map(|r| Ok(serde_json::json!({"category":r.try_get::<String,_>("category")?,"searches":r.try_get::<i64,_>("searches")?,"zero_results":r.try_get::<i64,_>("zero_results")?,"avg_ms":r.try_get::<i64,_>("avg_ms")?}))).collect::<Result<Vec<_>>>()?;
        Ok(
            serde_json::json!({"days":days,"searches":totals.try_get::<i64,_>("searches")?,"zero_results":totals.try_get::<i64,_>("zero_results")?,"avg_ms":totals.try_get::<i64,_>("avg_ms")?,"daily":daily,"by_category":categories,"top_queries":top}),
        )
    }

    pub async fn admin_audit(&self, limit: i64) -> Result<Vec<serde_json::Value>> {
        let rows = sqlx::query(
            "SELECT id,actor,action,details,created_at FROM admin_audit ORDER BY id DESC LIMIT $1",
        )
        .bind(limit.clamp(1, 200))
        .fetch_all(&self.pool)
        .await?;
        rows.into_iter()
            .map(|r| {
                Ok(serde_json::json!({
                    "id":r.try_get::<i64,_>("id")?,
                    "actor":r.try_get::<String,_>("actor")?,
                    "action":r.try_get::<String,_>("action")?,
                    "details":r.try_get::<serde_json::Value,_>("details")?,
                    "created_at":r.try_get::<i64,_>("created_at")?
                }))
            })
            .collect()
    }

    pub async fn create_admin_account(
        &self,
        username: &str,
        role: &str,
        login_token_hash: &str,
        now: i64,
    ) -> Result<i64> {
        anyhow::ensure!(
            matches!(role, "admin" | "readonly"),
            "new accounts may be admin or readonly"
        );
        let id = sqlx::query_scalar(
            "INSERT INTO admin_accounts(username,role,login_token_hash,created_at)
             VALUES($1,$2,$3,$4) RETURNING id",
        )
        .bind(username)
        .bind(role)
        .bind(login_token_hash)
        .bind(now)
        .fetch_one(&self.pool)
        .await?;
        Ok(id)
    }

    pub async fn admin_accounts(&self) -> Result<Vec<serde_json::Value>> {
        let rows = sqlx::query(
            "SELECT id,username,role,active,created_at,last_used_at FROM admin_accounts ORDER BY id"
        ).fetch_all(&self.pool).await?;
        rows.into_iter()
            .map(|row| {
                Ok(serde_json::json!({
                    "id": row.try_get::<i64,_>("id")?,
                    "username": row.try_get::<String,_>("username")?,
                    "role": row.try_get::<String,_>("role")?,
                    "active": row.try_get::<bool,_>("active")?,
                    "created_at": row.try_get::<i64,_>("created_at")?,
                    "last_used_at": row.try_get::<Option<i64>,_>("last_used_at")?
                }))
            })
            .collect()
    }

    pub async fn revoke_admin_account(&self, id: i64, now: i64) -> Result<bool> {
        let mut tx = self.pool.begin().await?;
        let changed =
            sqlx::query("UPDATE admin_accounts SET active=FALSE WHERE id=$1 AND active=TRUE")
                .bind(id)
                .execute(&mut *tx)
                .await?
                .rows_affected()
                > 0;
        sqlx::query(
            "UPDATE admin_sessions SET revoked_at=$2 WHERE account_id=$1 AND revoked_at IS NULL",
        )
        .bind(id)
        .bind(now)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(changed)
    }

    pub async fn create_admin_session(
        &self,
        username: &str,
        login_hash: &str,
        session_hash: &str,
        now: i64,
        expires_at: i64,
    ) -> Result<Option<i64>> {
        let mut tx = self.pool.begin().await?;
        sqlx::query(
            "DELETE FROM admin_sessions WHERE expires_at < $1 - 7 * 86400
             OR revoked_at < $1 - 7 * 86400",
        )
        .bind(now)
        .execute(&mut *tx)
        .await?;
        let account_id: Option<i64> = sqlx::query_scalar(
            "SELECT id FROM admin_accounts WHERE username=$1 AND login_token_hash=$2 AND active=TRUE FOR UPDATE"
        ).bind(username).bind(login_hash).fetch_optional(&mut *tx).await?;
        let Some(account_id) = account_id else {
            tx.rollback().await?;
            return Ok(None);
        };
        let session_id = sqlx::query_scalar(
            "INSERT INTO admin_sessions(account_id,token_hash,created_at,last_seen_at,expires_at)
             VALUES($1,$2,$3,$3,$4) RETURNING id",
        )
        .bind(account_id)
        .bind(session_hash)
        .bind(now)
        .bind(expires_at)
        .fetch_one(&mut *tx)
        .await?;
        sqlx::query("UPDATE admin_accounts SET last_used_at=$2 WHERE id=$1")
            .bind(account_id)
            .bind(now)
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(Some(session_id))
    }

    pub async fn authenticate_admin_session(
        &self,
        token_hash: &str,
        now: i64,
    ) -> Result<Option<serde_json::Value>> {
        let row = sqlx::query(
            "UPDATE admin_sessions s SET last_seen_at=$2
             FROM admin_accounts a
             WHERE s.account_id=a.id AND s.token_hash=$1 AND s.revoked_at IS NULL
               AND s.expires_at>$2 AND a.active=TRUE
             RETURNING a.id AS account_id,a.username,a.role",
        )
        .bind(token_hash)
        .bind(now)
        .fetch_optional(&self.pool)
        .await?;
        row.map(|row| {
            Ok(serde_json::json!({
                "account_id": row.try_get::<i64,_>("account_id")?,
                "username": row.try_get::<String,_>("username")?,
                "role": row.try_get::<String,_>("role")?
            }))
        })
        .transpose()
    }

    pub async fn admin_sessions(&self) -> Result<Vec<serde_json::Value>> {
        let rows = sqlx::query(
            "SELECT s.id,s.account_id,a.username,a.role,s.created_at,s.last_seen_at,s.expires_at,s.revoked_at
             FROM admin_sessions s JOIN admin_accounts a ON a.id=s.account_id
             ORDER BY s.id DESC LIMIT 200"
        ).fetch_all(&self.pool).await?;
        rows.into_iter()
            .map(|row| {
                let revoked_at: Option<i64> = row.try_get("revoked_at")?;
                let expires_at: i64 = row.try_get("expires_at")?;
                Ok(serde_json::json!({
                    "id": row.try_get::<i64,_>("id")?,
                    "account_id": row.try_get::<i64,_>("account_id")?,
                    "username": row.try_get::<String,_>("username")?,
                    "role": row.try_get::<String,_>("role")?,
                    "created_at": row.try_get::<i64,_>("created_at")?,
                    "last_seen_at": row.try_get::<i64,_>("last_seen_at")?,
                    "expires_at": expires_at,
                    "revoked_at": revoked_at,
                    "active": revoked_at.is_none() && expires_at > crate::engine::unix_now()
                }))
            })
            .collect()
    }

    pub async fn revoke_admin_session_token(&self, token_hash: &str, now: i64) -> Result<bool> {
        let changed = sqlx::query(
            "UPDATE admin_sessions SET revoked_at=$2 WHERE token_hash=$1 AND revoked_at IS NULL",
        )
        .bind(token_hash)
        .bind(now)
        .execute(&self.pool)
        .await?
        .rows_affected()
            > 0;
        Ok(changed)
    }

    pub async fn revoke_admin_session(&self, id: i64, now: i64) -> Result<bool> {
        let changed = sqlx::query(
            "UPDATE admin_sessions SET revoked_at=$2 WHERE id=$1 AND revoked_at IS NULL",
        )
        .bind(id)
        .bind(now)
        .execute(&self.pool)
        .await?
        .rows_affected()
            > 0;
        Ok(changed)
    }

    /// Record a sanitized operational event; never persist credentials or request bodies.
    pub async fn record_service_event(
        &self,
        level: &str,
        source: &str,
        message: &str,
        now: i64,
    ) -> Result<()> {
        if !matches!(level, "error" | "warn" | "info") {
            return Ok(());
        }
        let source = source.chars().take(80).collect::<String>();
        let message = message.chars().take(1000).collect::<String>();
        let id: Option<i64> = sqlx::query_scalar(
            "INSERT INTO service_events(level,source,message,created_at)
             SELECT $1,$2,$3,$4
             WHERE NOT EXISTS (
                 SELECT 1 FROM service_events
                 WHERE source=$2 AND message=$3 AND created_at >= $4 - 60
             ) RETURNING id",
        )
        .bind(level)
        .bind(source)
        .bind(message)
        .bind(now)
        .fetch_optional(&self.pool)
        .await?;
        if id.is_some() {
            sqlx::query("DELETE FROM service_events WHERE created_at < $1")
                .bind(now.saturating_sub(30 * 86_400))
                .execute(&self.pool)
                .await?;
        }
        Ok(())
    }

    pub async fn admin_service_events(&self, limit: i64) -> Result<Vec<serde_json::Value>> {
        let rows = sqlx::query(
            "SELECT id,level,source,message,created_at FROM service_events ORDER BY id DESC LIMIT $1"
        ).bind(limit.clamp(1, 200)).fetch_all(&self.pool).await?;
        rows.into_iter()
            .map(|row| {
                Ok(serde_json::json!({
                    "id": row.try_get::<i64,_>("id")?,
                    "level": row.try_get::<String,_>("level")?,
                    "source": row.try_get::<String,_>("source")?,
                    "message": row.try_get::<String,_>("message")?,
                    "created_at": row.try_get::<i64,_>("created_at")?
                }))
            })
            .collect()
    }

    pub async fn admin_queue_items(&self, limit: i64) -> Result<Vec<serde_json::Value>> {
        let rows = sqlx::query(
            "SELECT url,host,depth,priority,scheduled_at,attempts,last_error,claimed_at,kind
             FROM crawl_queue ORDER BY priority DESC, scheduled_at ASC, url ASC LIMIT $1",
        )
        .bind(limit.clamp(1, 200))
        .fetch_all(&self.pool)
        .await?;
        rows.into_iter()
            .map(|row| {
                Ok(serde_json::json!({
                    "url": row.try_get::<String,_>("url")?,
                    "host": row.try_get::<String,_>("host")?,
                    "depth": row.try_get::<i32,_>("depth")?,
                    "priority": row.try_get::<f64,_>("priority")?,
                    "scheduled_at": row.try_get::<i64,_>("scheduled_at")?,
                    "attempts": row.try_get::<i32,_>("attempts")?,
                    "last_error": row.try_get::<Option<String>,_>("last_error")?,
                    "claimed_at": row.try_get::<Option<i64>,_>("claimed_at")?,
                    "kind": row.try_get::<String,_>("kind")?
                }))
            })
            .collect()
    }

    /// Enable crawler automatically once on first install, without overriding later manual stops.
    pub async fn initialize_crawler_autostart(&self, now: i64) -> Result<()> {
        let inserted = sqlx::query("INSERT INTO system_meta(key,value) VALUES('crawler_autostart_initialized','1') ON CONFLICT(key) DO NOTHING")
            .execute(&self.pool).await?.rows_affected() == 1;
        if inserted {
            self.set_desired_running(true, now).await?;
        }
        Ok(())
    }

    pub async fn stats(&self) -> Result<StorageStats> {
        let row = sqlx::query(
            r#"SELECT (SELECT COUNT(*) FROM pages) AS pages,
                (SELECT COUNT(*) FROM hosts) AS hosts,
                (SELECT COUNT(*) FROM crawl_queue) AS queued,
                (SELECT COUNT(*) FROM pages WHERE indexed_at IS NULL) AS pending_index,
                (SELECT COUNT(*) FROM media WHERE active=TRUE) AS media,
                (SELECT COUNT(*) FROM media WHERE indexed_at IS NULL) AS pending_media,
                (SELECT COUNT(*) FROM pages WHERE fetched_at >= extract(epoch FROM now())::BIGINT - 86400) AS pages_last_24h,
                (SELECT COUNT(*) FROM crawl_queue WHERE scheduled_at <= extract(epoch FROM now())::BIGINT) AS due_queue,
                (SELECT COUNT(*) FROM crawl_queue WHERE claimed_at > extract(epoch FROM now())::BIGINT - 60) AS claimed_queue,
                (SELECT COUNT(*) FROM crawl_queue WHERE attempts > 0) AS retrying_queue,
                (SELECT COUNT(*) FROM hosts WHERE failure_count > 0) AS hosts_with_failures,
                (SELECT COALESCE(MAX(fetched_at), 0) FROM pages) AS last_crawl_at,
                (SELECT COALESCE(MAX(indexed_at), 0) FROM pages WHERE indexed_at IS NOT NULL) AS last_indexed_at"#,
        )
        .fetch_one(&self.pool)
        .await?;
        Ok(StorageStats {
            pages: row.try_get("pages")?,
            hosts: row.try_get("hosts")?,
            queued: row.try_get("queued")?,
            pending_index: row.try_get("pending_index")?,
            media: row.try_get("media")?,
            pending_media: row.try_get("pending_media")?,
            pages_last_24h: row.try_get("pages_last_24h")?,
            due_queue: row.try_get("due_queue")?,
            claimed_queue: row.try_get("claimed_queue")?,
            retrying_queue: row.try_get("retrying_queue")?,
            hosts_with_failures: row.try_get("hosts_with_failures")?,
            last_crawl_at: row.try_get("last_crawl_at")?,
            last_indexed_at: row.try_get("last_indexed_at")?,
        })
    }

    pub async fn desired_running(&self) -> Result<bool> {
        Ok(
            sqlx::query_scalar("SELECT desired_running FROM engine_state WHERE id=1")
                .fetch_one(&self.pool)
                .await?,
        )
    }

    pub async fn set_desired_running(&self, running: bool, now: i64) -> Result<()> {
        sqlx::query("UPDATE engine_state SET desired_running=$1,updated_at=$2 WHERE id=1")
            .bind(running)
            .bind(now)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    /// Vectors already computed for these exact inputs.
    pub async fn cached_embeddings(
        &self,
        model: &str,
        hashes: &[Vec<u8>],
    ) -> Result<std::collections::HashMap<Vec<u8>, Vec<u8>>> {
        let rows: Vec<(Vec<u8>, Vec<u8>)> = sqlx::query_as(
            "SELECT input_hash,vector FROM embedding_cache
             WHERE model=$1 AND input_hash=ANY($2::bytea[])",
        )
        .bind(model)
        .bind(hashes.to_vec())
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.into_iter().collect())
    }

    pub async fn store_embeddings(
        &self,
        model: &str,
        hashes: &[Vec<u8>],
        vectors: &[Vec<u8>],
    ) -> Result<()> {
        sqlx::query(
            "INSERT INTO embedding_cache(model,input_hash,vector)
             SELECT $1,h,v FROM unnest($2::bytea[], $3::bytea[]) AS fresh(h,v)
             ON CONFLICT (model,input_hash) DO NOTHING",
        )
        .bind(model)
        .bind(hashes.to_vec())
        .bind(vectors.to_vec())
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn reset_index_state(&self) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("UPDATE pages SET indexed_at=NULL")
            .execute(&mut *tx)
            .await?;
        sqlx::query("UPDATE media SET indexed_at=NULL")
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn ping(&self) -> Result<()> {
        let value: i32 = sqlx::query_scalar("SELECT 1").fetch_one(&self.pool).await?;
        anyhow::ensure!(value == 1, "PostgreSQL ping returned an unexpected value");
        Ok(())
    }

    pub async fn integrity_check(&self) -> Result<()> {
        self.ping().await?;
        let version: i32 = sqlx::query_scalar(
            "SELECT version FROM paida_schema_version ORDER BY version DESC LIMIT 1",
        )
        .fetch_one(&self.pool)
        .await
        .context("Paida2 PostgreSQL schema version is missing")?;
        anyhow::ensure!(version == 6, "unsupported Paida2 schema version {version}");
        Ok(())
    }

    /// Create a verified custom-format dump. Connection details are passed through
    /// PG* environment variables rather than command-line arguments.
    pub fn backup_to(&self, destination: &Path) -> Result<()> {
        if destination.exists() {
            bail!(
                "backup destination already exists: {}",
                destination.display()
            );
        }
        if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::create_dir_all(parent)?;
        }
        let partial = destination.with_extension("dump.partial");
        if partial.exists() {
            bail!("partial backup already exists: {}", partial.display());
        }
        let envs = postgres_env(&self.database_url)?;
        let output = Command::new("pg_dump")
            .args(["--format=custom", "--no-owner", "--no-privileges", "--file"])
            .arg(&partial)
            .envs(envs.iter().map(|(k, v)| (k, v)))
            .stdin(Stdio::null())
            .output()
            .context("could not start pg_dump; install PostgreSQL client tools")?;
        if !output.status.success() {
            let _ = std::fs::remove_file(&partial);
            bail!(
                "pg_dump failed: {}",
                String::from_utf8_lossy(&output.stderr)
            );
        }
        let validation = Command::new("pg_restore")
            .arg("--list")
            .arg(&partial)
            .output()
            .context("could not start pg_restore to validate the dump")?;
        if !validation.status.success() {
            let _ = std::fs::remove_file(&partial);
            bail!(
                "PostgreSQL dump validation failed: {}",
                String::from_utf8_lossy(&validation.stderr)
            );
        }
        std::fs::File::open(&partial)?.sync_all()?;
        if destination.exists() {
            bail!("backup destination appeared during backup");
        }
        std::fs::rename(&partial, destination)?;
        if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty()) {
            std::fs::File::open(parent)?.sync_all()?;
        }
        Ok(())
    }

    /// Restore a Paida2 dump only into an existing empty database.
    pub fn restore_new(source: &Path, database_url: &str) -> Result<()> {
        if !source.is_file() {
            bail!("backup file does not exist: {}", source.display());
        }
        let envs = postgres_env(database_url)?;
        let listing = Command::new("pg_restore")
            .arg("--list")
            .arg(source)
            .output()
            .context("could not start pg_restore; install PostgreSQL client tools")?;
        if !listing.status.success() {
            bail!("source is not a valid PostgreSQL custom-format dump");
        }
        let check = Command::new("psql")
            .args(["--no-psqlrc", "--tuples-only", "--no-align", "--set", "ON_ERROR_STOP=1", "--command"])
            .arg("SELECT COUNT(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('r','p','v','m','S')")
            .envs(envs.iter().map(|(k,v)| (k,v))).output()
            .context("could not start psql to verify restore target")?;
        if !check.status.success() {
            bail!(
                "could not verify PostgreSQL restore target: {}",
                String::from_utf8_lossy(&check.stderr)
            );
        }
        let count = String::from_utf8_lossy(&check.stdout)
            .trim()
            .parse::<i64>()
            .context("could not parse PostgreSQL restore target table count")?;
        if count != 0 {
            bail!("restore target is not empty; refusing to overwrite an existing database");
        }
        let database = envs
            .iter()
            .find(|(k, _)| k == "PGDATABASE")
            .map(|(_, v)| v.as_str())
            .unwrap_or_default();
        let restored = Command::new("pg_restore")
            .args([
                "--exit-on-error",
                "--no-owner",
                "--no-privileges",
                "--dbname",
            ])
            .arg(database)
            .arg(source)
            .envs(envs.iter().map(|(k, v)| (k, v)))
            .output()
            .context("could not start pg_restore")?;
        if !restored.status.success() {
            bail!(
                "PostgreSQL restore failed: {}",
                String::from_utf8_lossy(&restored.stderr)
            );
        }
        Ok(())
    }
}

fn postgres_env(database_url: &str) -> Result<Vec<(String, String)>> {
    let url = url::Url::parse(database_url).context("invalid PostgreSQL connection URL")?;
    anyhow::ensure!(
        matches!(url.scheme(), "postgres" | "postgresql"),
        "expected PostgreSQL URL"
    );
    let database = url.path().trim_start_matches('/');
    anyhow::ensure!(
        !database.is_empty(),
        "PostgreSQL URL must include a database name"
    );
    let mut envs = vec![
        (
            "PGHOST".into(),
            url.host_str().unwrap_or("localhost").into(),
        ),
        ("PGPORT".into(), url.port().unwrap_or(5432).to_string()),
        (
            "PGDATABASE".into(),
            percent_decode_str(database).decode_utf8_lossy().to_string(),
        ),
        (
            "PGUSER".into(),
            percent_decode_str(url.username())
                .decode_utf8_lossy()
                .to_string(),
        ),
    ];
    if let Some(password) = url.password() {
        envs.push((
            "PGPASSWORD".into(),
            percent_decode_str(password).decode_utf8_lossy().to_string(),
        ));
    }
    for (key, value) in url.query_pairs() {
        match key.as_ref() {
            "sslmode" => envs.push(("PGSSLMODE".into(), value.into_owned())),
            "application_name" => envs.push(("PGAPPNAME".into(), value.into_owned())),
            _ => {}
        }
    }
    Ok(envs)
}

#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct StorageStats {
    pub pages: i64,
    pub hosts: i64,
    pub queued: i64,
    pub pending_index: i64,
    pub media: i64,
    pub pending_media: i64,
    pub pages_last_24h: i64,
    pub due_queue: i64,
    pub claimed_queue: i64,
    pub retrying_queue: i64,
    pub hosts_with_failures: i64,
    pub last_crawl_at: i64,
    pub last_indexed_at: i64,
}

#[cfg(test)]
mod integration_tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    /// Isolated synthetic schema used by the disposable CI PostgreSQL service.
    #[tokio::test]
    async fn postgres_queue_pages_media_and_outbox_round_trip() -> Result<()> {
        let Ok(database_url) = std::env::var("PAIDA_TEST_DATABASE_URL") else {
            return Ok(());
        };
        let parsed = url::Url::parse(&database_url)?;
        anyhow::ensure!(
            parsed.path().trim_end_matches('/').ends_with("_ci"),
            "PAIDA_TEST_DATABASE_URL must point to a dedicated database ending in _ci"
        );
        let storage = Storage::open(&database_url).await?;
        // CI supplies a dedicated disposable database. Reset only Paida2's tables so
        // tests are deterministic without relying on connection-specific search_path.
        sqlx::query(
            "TRUNCATE TABLE admin_sessions, admin_accounts, service_events, admin_audit, search_events, links, media, pages, crawl_queue, sitemap_registry, robots, hosts, system_meta RESTART IDENTITY CASCADE"
        )
        .execute(storage.pool())
        .await?;

        storage.ping().await?;
        storage.integrity_check().await?;

        storage.initialize_crawler_autostart(100).await?;
        assert!(storage.desired_running().await?);
        storage.set_desired_running(false, 101).await?;
        storage.initialize_crawler_autostart(102).await?;
        assert!(
            !storage.desired_running().await?,
            "a later manual stop must survive restart initialization"
        );
        storage
            .record_search_event("آزمایش جست‌وجو", "web", 0, 17, crate::engine::unix_now())
            .await?;
        let analytics = storage.admin_analytics(30).await?;
        assert_eq!(analytics["searches"], 1);
        assert_eq!(analytics["zero_results"], 1);
        storage
            .record_admin_audit("crawler.stop", serde_json::json!({}), 104)
            .await?;
        assert_eq!(storage.admin_audit(10).await?.len(), 1);

        let login_token = "a".repeat(64);
        let login_hash = crate::admin::token_digest(&login_token);
        let account_id = storage
            .create_admin_account("ops-test", "admin", &login_hash, 105)
            .await?;
        let session_token = "b".repeat(64);
        let session_hash = crate::admin::token_digest(&session_token);
        let session_id = storage
            .create_admin_session("ops-test", &login_hash, &session_hash, 106, 106 + 43_200)
            .await?
            .expect("valid account credentials should create a session");
        let principal = storage
            .authenticate_admin_session(&session_hash, 107)
            .await?
            .expect("new session should authenticate");
        assert_eq!(principal["role"], "admin");
        assert!(storage.revoke_admin_session(session_id, 108).await?);
        assert!(
            storage
                .authenticate_admin_session(&session_hash, 109)
                .await?
                .is_none()
        );
        assert!(storage.revoke_admin_account(account_id, 110).await?);
        let accounts = storage.admin_accounts().await?;
        assert_eq!(accounts[0]["active"], serde_json::Value::Bool(false));
        storage
            .record_service_event("error", "integration", "synthetic failure", 111)
            .await?;
        assert_eq!(storage.admin_service_events(10).await?.len(), 1);

        let first_lock = storage
            .try_indexer_lock()
            .await?
            .expect("the first indexer should acquire the lock");
        assert!(
            storage.try_indexer_lock().await?.is_none(),
            "a second indexer must not enter while a feed batch is running"
        );
        first_lock.rollback().await?;
        let released_lock = storage
            .try_indexer_lock()
            .await?
            .expect("a new indexer should enter after rollback");
        released_lock.rollback().await?;

        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() as i64;
        let host_a = format!("test-{}.example", std::process::id());
        let host_b = format!("other-{}.example", std::process::id());
        let base = format!("https://{host_a}/");
        let url_a = format!("{base}a");
        let url_b = format!("{base}b");
        let url_c = format!("https://{host_b}/c");
        storage.enqueue(&url_a, &host_a, 0, 1.0, now).await?;
        storage.enqueue(&url_b, &host_a, 0, 0.5, now).await?;
        storage.enqueue(&url_c, &host_b, 0, 0.5, now).await?;

        let claimed = storage.claim_due(now, 10).await?;
        assert_eq!(
            claimed.len(),
            2,
            "only one URL per host is claimed in a batch"
        );
        assert_ne!(claimed[0].host, claimed[1].host);
        let retry = claimed[0].url.clone();
        storage
            .retry_queue_item(&retry, now + 120, "synthetic retry")
            .await?;
        assert!(
            storage
                .claim_due(now + 121, 10)
                .await?
                .iter()
                .any(|item| item.url == retry)
        );
        storage.finish_queue_item(&retry).await?;
        for item in claimed {
            storage.finish_queue_item(&item.url).await?;
        }

        let page_url = format!("{base}page");
        storage
            .save_page(&PageRecord {
                url: page_url.clone(),
                host: host_a.clone(),
                canonical_url: Some(page_url.clone()),
                title: "Synthetic Paida2 page".into(),
                description: "Synthetic integration fixture".into(),
                body: "این یک متن آزمایشی مستقل برای تست پایگاه داده است.".into(),
                language: "fa".into(),
                content_hash: "synthetic-hash-v1".into(),
                published_at: Some(now),
                fetched_at: now,
                http_status: 200,
            })
            .await?;
        let page_snapshot_v1 = storage.pending_pages(10).await?;
        assert_eq!(page_snapshot_v1.len(), 1);

        storage
            .save_page(&PageRecord {
                url: page_url.clone(),
                host: host_a.clone(),
                canonical_url: Some(page_url.clone()),
                title: "Synthetic Paida2 page updated".into(),
                description: "Synthetic integration fixture".into(),
                body: "آ".repeat(16_100),
                language: "fa".into(),
                content_hash: "synthetic-hash-v2".into(),
                published_at: Some(now),
                fetched_at: now + 1,
                http_status: 200,
            })
            .await?;
        let answer_context = storage
            .answer_pages(&[page_url.clone(), format!("{base}missing")])
            .await?;
        assert_eq!(
            answer_context.len(),
            1,
            "only selected stored pages are returned"
        );
        assert_eq!(answer_context[0].title, "Synthetic Paida2 page updated");
        assert_eq!(answer_context[0].body.chars().count(), 16_000);
        assert_eq!(answer_context[0].body, "آ".repeat(16_000));

        storage.mark_indexed(&page_snapshot_v1, now).await?;
        let page_snapshot_v2 = storage.pending_pages(10).await?;
        assert_eq!(
            page_snapshot_v2.len(),
            1,
            "stale page acknowledgement must not clear a newer revision"
        );
        assert!(page_snapshot_v2[0].revision > page_snapshot_v1[0].revision);
        storage.mark_indexed(&page_snapshot_v2, now + 1).await?;
        assert!(storage.pending_pages(10).await?.is_empty());

        storage
            .save_edges(
                &page_url,
                &[LinkRecord {
                    url: format!("{base}linked"),
                    anchor: "synthetic link".into(),
                    host: host_a.clone(),
                    depth: 1,
                }],
                &[MediaRecord {
                    url: format!("{base}image.png"),
                    media_type: "image".into(),
                    title: "synthetic image".into(),
                    description: "fixture only".into(),
                    width: Some(640),
                    height: Some(480),
                }],
                now + 1,
            )
            .await?;
        let media_snapshot_v1 = storage.pending_media(10).await?;
        assert_eq!(media_snapshot_v1.len(), 1);
        storage
            .save_edges(
                &page_url,
                &[],
                &[MediaRecord {
                    url: format!("{base}image.png"),
                    media_type: "image".into(),
                    title: "updated synthetic image".into(),
                    description: "updated fixture".into(),
                    width: Some(640),
                    height: Some(480),
                }],
                now + 2,
            )
            .await?;
        storage
            .mark_media_indexed(&media_snapshot_v1, now + 3)
            .await?;
        let media_snapshot_v2 = storage.pending_media(10).await?;
        assert_eq!(
            media_snapshot_v2.len(),
            1,
            "stale media acknowledgement must not clear a newer revision"
        );
        assert!(media_snapshot_v2[0].revision > media_snapshot_v1[0].revision);
        storage
            .mark_media_indexed(&media_snapshot_v2, now + 4)
            .await?;
        assert!(storage.pending_media(10).await?.is_empty());
        storage
            .save_edges(
                &page_url,
                &[],
                &[MediaRecord {
                    url: format!("{base}image.png"),
                    media_type: "image".into(),
                    title: "updated synthetic image".into(),
                    description: "updated fixture".into(),
                    width: Some(640),
                    height: Some(480),
                }],
                now + 5,
            )
            .await?;
        assert!(
            storage.pending_media(10).await?.is_empty(),
            "an unchanged recrawl must not requeue media"
        );

        let key = vec![vec![7_u8; 32]];
        storage
            .store_embeddings("test-model", &key, &[vec![1_u8; 1536]])
            .await?;
        let cached = storage.cached_embeddings("test-model", &key).await?;
        assert_eq!(cached.get(&key[0]), Some(&vec![1_u8; 1536]));

        storage
            .save_robots(
                "https://test.example",
                b"User-agent: *\\nDisallow: /private",
                now,
                now + 3600,
            )
            .await?;
        assert!(storage.robots("https://test.example", now).await?.is_some());
        assert_eq!(storage.stats().await?.pages, 1);

        storage.pool().close().await;
        Ok(())
    }
}
