use std::{net::IpAddr, sync::Arc};

use axum::body::Body;
use tokio_util::io::ReaderStream;

use axum::{
    Json, Router,
    extract::{Path as AxumPath, Query, State},
    http::{
        HeaderMap, HeaderValue, StatusCode,
        header::{AUTHORIZATION, CONTENT_DISPOSITION, CONTENT_TYPE},
    },
    response::{Html, IntoResponse, Response},
    routing::{get, post},
};
use serde::{Deserialize, Serialize};
use tokio::sync::Semaphore;
use url::Url;

use crate::{
    VERSION,
    admin::{generate_admin_token, token_digest},
    answer::DirectAnswer,
    engine::{Engine, unix_now},
};

#[derive(Clone)]
struct ApiState {
    engine: Arc<Engine>,
    search_slots: Arc<Semaphore>,
    news_slots: Arc<Semaphore>,
    media_slots: Arc<Semaphore>,
}

#[derive(Debug, Deserialize)]
struct SearchParams {
    q: String,
    page: Option<usize>,
    limit: Option<usize>,
    site: Option<String>,
}

fn normalize_site_filter(raw: Option<&str>) -> Result<Option<String>, String> {
    let Some(raw) = raw else {
        return Ok(None);
    };
    let raw = raw.trim();
    if raw.is_empty() {
        return Ok(None);
    }
    if raw.len() > 253 || raw.chars().any(char::is_whitespace) {
        return Err("site must be a hostname without spaces".into());
    }
    let candidate = if raw.starts_with("https://") || raw.starts_with("http://") {
        raw.to_owned()
    } else {
        format!("https://{raw}")
    };
    let parsed = Url::parse(&candidate).map_err(|_| "site must be a valid hostname".to_owned())?;
    let default_port = match parsed.scheme() {
        "https" => Some(443),
        "http" => Some(80),
        _ => None,
    };
    if !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.port().is_some_and(|port| Some(port) != default_port)
        || !parsed.path().trim_matches('/').is_empty()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return Err(
            "site accepts a hostname only, without a non-default port, path or credentials".into(),
        );
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| "site must contain a hostname".to_owned())?
        .trim_end_matches('.')
        .to_ascii_lowercase();
    if host.is_empty()
        || host.parse::<IpAddr>().is_ok()
        || !host.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label.chars().all(|c| c.is_ascii_alphanumeric() || c == '-')
        })
    {
        return Err("site must be a DNS hostname, not an IP address".into());
    }
    Ok(Some(host))
}

#[derive(Debug, Deserialize)]
struct MediaParams {
    q: String,
    page: Option<usize>,
    limit: Option<usize>,
}

#[derive(Debug, Serialize)]
struct SearchResponse {
    query: String,
    page: usize,
    limit: usize,
    direct_answer: Option<DirectAnswer>,
    results: Vec<crate::index::SearchHit>,
}

#[derive(Debug, Serialize)]
struct MediaSearchResponse {
    query: String,
    page: usize,
    limit: usize,
    media_type: String,
    results: Vec<crate::index::MediaHit>,
}

pub fn router(engine: Arc<Engine>) -> Router {
    Router::new()
        .route("/", get(home))
        .route("/health", get(health))
        .route("/ready", get(ready))
        .route("/search", get(search))
        .route("/news", get(news_search))
        .route("/images", get(image_search))
        .route("/videos", get(video_search))
        .route("/admin", get(admin_ui))
        .route("/admin/status", get(admin_status))
        .route("/admin/engine/start", post(admin_start))
        .route("/admin/engine/stop", post(admin_stop))
        .route("/admin/analytics", get(admin_analytics))
        .route("/admin/audit", get(admin_audit))
        .route("/admin/events", get(admin_events))
        .route("/admin/queue", get(admin_queue))
        .route("/admin/resources", get(admin_resources))
        .route("/admin/backups", get(admin_backups))
        .route("/admin/backups/create", post(admin_backup_create))
        .route("/admin/backups/{name}", get(admin_backup_download))
        .route("/admin/backups/{name}/delete", post(admin_backup_delete))
        .route("/admin/session", post(admin_session_login))
        .route("/admin/session/logout", post(admin_session_logout))
        .route(
            "/admin/accounts",
            get(admin_accounts).post(admin_account_create),
        )
        .route("/admin/accounts/{id}", post(admin_account_revoke))
        .route("/admin/sessions", get(admin_sessions))
        .route("/admin/sessions/{id}/revoke", post(admin_session_revoke))
        .with_state(ApiState {
            engine,
            search_slots: Arc::new(Semaphore::new(32)),
            news_slots: Arc::new(Semaphore::new(8)),
            media_slots: Arc::new(Semaphore::new(8)),
        })
}

async fn home() -> Html<&'static str> {
    Html(include_str!("../../web/index.html"))
}

async fn admin_ui() -> Html<&'static str> {
    Html(include_str!("../../web/admin.html"))
}

async fn health() -> Json<serde_json::Value> {
    Json(serde_json::json!({ "status": "ok", "version": VERSION }))
}

async fn ready(State(state): State<ApiState>) -> Response {
    let (postgres, (vespa, embeddings)) = tokio::join!(
        state.engine.storage.ping(),
        state.engine.index.health_components()
    );
    let ready = postgres.is_ok() && vespa.is_ok() && embeddings.is_ok();
    let payload = Json(serde_json::json!({
        "ready": ready,
        "postgres": component_health(postgres),
        "vespa": component_health(vespa),
        "embeddings": component_health(embeddings),
        "version": VERSION
    }));
    if ready {
        (StatusCode::OK, payload).into_response()
    } else {
        (StatusCode::SERVICE_UNAVAILABLE, payload).into_response()
    }
}

fn component_health(result: anyhow::Result<()>) -> serde_json::Value {
    match result {
        Ok(()) => serde_json::json!({ "ok": true, "message": "متصل" }),
        Err(error) => serde_json::json!({ "ok": false, "message": error.to_string() }),
    }
}

async fn search(
    State(state): State<ApiState>,
    Query(params): Query<SearchParams>,
) -> Result<Json<SearchResponse>, (StatusCode, String)> {
    let _search_load = state.engine.search_load_guard();
    let _permit = state
        .search_slots
        .clone()
        .try_acquire_owned()
        .map_err(|_| {
            (
                StatusCode::SERVICE_UNAVAILABLE,
                "search capacity is temporarily full".into(),
            )
        })?;
    let started = std::time::Instant::now();
    let query = params.q.trim().to_owned();
    if query.is_empty() || query.chars().count() > 256 {
        return Err((
            StatusCode::BAD_REQUEST,
            "q must contain between 1 and 256 characters".into(),
        ));
    }
    let page = params.page.unwrap_or(1).clamp(1, 100);
    let limit = params.limit.unwrap_or(10).clamp(1, 50);
    let offset = (page - 1).saturating_mul(limit);
    let site = normalize_site_filter(params.site.as_deref())
        .map_err(|error| (StatusCode::BAD_REQUEST, error))?;
    let search_result = if let Some(site) = site.as_deref() {
        state
            .engine
            .search_with_answer_on_site(&query, site, offset, limit)
            .await
    } else {
        state.engine.search_with_answer(&query, offset, limit).await
    };
    let (results, direct_answer) = match search_result {
        Ok(value) => value,
        Err(error) => {
            let _ = state
                .engine
                .storage
                .record_service_event("error", "web-search", &error.to_string(), unix_now())
                .await;
            return Err((StatusCode::BAD_GATEWAY, error.to_string()));
        }
    };
    let _ = state
        .engine
        .storage
        .record_search_event(
            &query,
            "web",
            results.len(),
            started.elapsed().as_millis(),
            unix_now(),
        )
        .await;
    Ok(Json(SearchResponse {
        query,
        page,
        limit,
        direct_answer,
        results,
    }))
}

async fn news_search(
    State(state): State<ApiState>,
    Query(params): Query<SearchParams>,
) -> Result<Json<SearchResponse>, (StatusCode, String)> {
    let _search_load = state.engine.search_load_guard();
    let _permit = state.news_slots.clone().try_acquire_owned().map_err(|_| {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            "news search capacity is temporarily full".into(),
        )
    })?;
    let started = std::time::Instant::now();
    let query = params.q.trim().to_owned();
    if query.is_empty() || query.chars().count() > 256 {
        return Err((
            StatusCode::BAD_REQUEST,
            "q must contain between 1 and 256 characters".into(),
        ));
    }
    let page = params.page.unwrap_or(1).clamp(1, 100);
    let limit = params.limit.unwrap_or(10).clamp(1, 50);
    let offset = (page - 1).saturating_mul(limit);
    let site = normalize_site_filter(params.site.as_deref())
        .map_err(|error| (StatusCode::BAD_REQUEST, error))?;
    let search_result = if let Some(site) = site.as_deref() {
        state
            .engine
            .search_news_with_answer_on_site(&query, site, offset, limit, crate::engine::unix_now())
            .await
    } else {
        state
            .engine
            .search_news_with_answer(&query, offset, limit, crate::engine::unix_now())
            .await
    };
    let (results, direct_answer) = match search_result {
        Ok(value) => value,
        Err(error) => {
            let _ = state
                .engine
                .storage
                .record_service_event("error", "news-search", &error.to_string(), unix_now())
                .await;
            return Err((StatusCode::BAD_GATEWAY, error.to_string()));
        }
    };
    let _ = state
        .engine
        .storage
        .record_search_event(
            &query,
            "news",
            results.len(),
            started.elapsed().as_millis(),
            unix_now(),
        )
        .await;
    Ok(Json(SearchResponse {
        query,
        page,
        limit,
        direct_answer,
        results,
    }))
}

async fn image_search(
    State(state): State<ApiState>,
    Query(params): Query<MediaParams>,
) -> Result<Json<MediaSearchResponse>, (StatusCode, String)> {
    media_search(state, params, "image").await
}

async fn video_search(
    State(state): State<ApiState>,
    Query(params): Query<MediaParams>,
) -> Result<Json<MediaSearchResponse>, (StatusCode, String)> {
    media_search(state, params, "video").await
}

async fn media_search(
    state: ApiState,
    params: MediaParams,
    media_type: &str,
) -> Result<Json<MediaSearchResponse>, (StatusCode, String)> {
    let _search_load = state.engine.search_load_guard();
    let _permit = state.media_slots.clone().try_acquire_owned().map_err(|_| {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            "media search capacity is temporarily full".into(),
        )
    })?;
    let started = std::time::Instant::now();
    let query = params.q.trim().to_owned();
    if query.is_empty() || query.chars().count() > 256 {
        return Err((
            StatusCode::BAD_REQUEST,
            "q must contain between 1 and 256 characters".into(),
        ));
    }
    let page = params.page.unwrap_or(1).clamp(1, 100);
    let limit = params.limit.unwrap_or(10).clamp(1, 50);
    let offset = (page - 1).saturating_mul(limit);
    let results = match state
        .engine
        .index
        .search_media(&query, media_type, offset, limit)
        .await
    {
        Ok(value) => value,
        Err(error) => {
            let source = if media_type == "image" {
                "image-search"
            } else {
                "video-search"
            };
            let _ = state
                .engine
                .storage
                .record_service_event("error", source, &error.to_string(), unix_now())
                .await;
            return Err((StatusCode::BAD_GATEWAY, error.to_string()));
        }
    };
    let category = if media_type == "image" {
        "image"
    } else {
        "video"
    };
    let _ = state
        .engine
        .storage
        .record_search_event(
            &query,
            category,
            results.len(),
            started.elapsed().as_millis(),
            unix_now(),
        )
        .await;
    Ok(Json(MediaSearchResponse {
        query,
        page,
        limit,
        media_type: media_type.to_owned(),
        results,
    }))
}

async fn authorized(state: &ApiState, headers: &HeaderMap) -> Option<String> {
    let token = headers
        .get(AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))?;
    state.engine.admin_role(token).await.ok().flatten()
}

#[derive(Debug, Deserialize)]
struct AdminLogin {
    username: String,
    token: String,
}

#[derive(Debug, Deserialize)]
struct AdminAccountCreate {
    username: String,
    role: String,
}

async fn admin_session_login(
    State(state): State<ApiState>,
    Json(input): Json<AdminLogin>,
) -> Response {
    let username = input.username.trim();
    if username.len() < 3
        || username.len() > 64
        || !username
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
        || input.token.len() < 32
        || input.token.len() > 256
    {
        return StatusCode::BAD_REQUEST.into_response();
    }
    let (session_token, session_hash) = match generate_admin_token() {
        Ok(value) => value,
        Err(error) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, error.to_string()).into_response();
        }
    };
    let now = unix_now();
    match state.engine.storage.create_admin_session(
        username, &token_digest(&input.token), &session_hash, now, now.saturating_add(12 * 3600)
    ).await {
        Ok(Some(id)) => Json(serde_json::json!({"ok":true,"session_token":session_token,"session_id":id,"expires_at":now.saturating_add(12*3600)})).into_response(),
        Ok(None) => StatusCode::UNAUTHORIZED.into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_session_logout(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    let Some(token) = headers
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
    else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    match state
        .engine
        .storage
        .revoke_admin_session_token(&token_digest(token), unix_now())
        .await
    {
        Ok(_) => Json(serde_json::json!({"ok":true})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_accounts(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.as_deref() != Some("owner") {
        return StatusCode::FORBIDDEN.into_response();
    }
    match state.engine.storage.admin_accounts().await {
        Ok(accounts) => Json(serde_json::json!({"accounts":accounts})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_account_create(
    State(state): State<ApiState>,
    headers: HeaderMap,
    Json(input): Json<AdminAccountCreate>,
) -> Response {
    if authorized(&state, &headers).await.as_deref() != Some("owner") {
        return StatusCode::FORBIDDEN.into_response();
    }
    let username = input.username.trim();
    if username.len() < 3
        || username.len() > 64
        || !username
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
        || !matches!(input.role.as_str(), "admin" | "readonly")
    {
        return StatusCode::BAD_REQUEST.into_response();
    }
    let (login_token, digest) = match generate_admin_token() {
        Ok(v) => v,
        Err(e) => return (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()).into_response(),
    };
    match state
        .engine
        .storage
        .create_admin_account(username, &input.role, &digest, unix_now())
        .await
    {
        Ok(id) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "admin.account.create",
                    serde_json::json!({"username":username,"role":input.role}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok":true,"id":id,"username":username,"role":input.role,"login_token":login_token})).into_response()
        }
        Err(error) => (StatusCode::CONFLICT, error.to_string()).into_response(),
    }
}

async fn admin_account_revoke(
    State(state): State<ApiState>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<i64>,
) -> Response {
    if authorized(&state, &headers).await.as_deref() != Some("owner") {
        return StatusCode::FORBIDDEN.into_response();
    }
    match state
        .engine
        .storage
        .revoke_admin_account(id, unix_now())
        .await
    {
        Ok(true) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "admin.account.revoke",
                    serde_json::json!({"account_id":id}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok":true})).into_response()
        }
        Ok(false) => StatusCode::NOT_FOUND.into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_sessions(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.as_deref() != Some("owner") {
        return StatusCode::FORBIDDEN.into_response();
    }
    match state.engine.storage.admin_sessions().await {
        Ok(sessions) => Json(serde_json::json!({"sessions":sessions})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_session_revoke(
    State(state): State<ApiState>,
    headers: HeaderMap,
    AxumPath(id): AxumPath<i64>,
) -> Response {
    if authorized(&state, &headers).await.as_deref() != Some("owner") {
        return StatusCode::FORBIDDEN.into_response();
    }
    match state
        .engine
        .storage
        .revoke_admin_session(id, unix_now())
        .await
    {
        Ok(true) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "admin.session.revoke",
                    serde_json::json!({"session_id":id}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok":true})).into_response()
        }
        Ok(false) => StatusCode::NOT_FOUND.into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_actor(state: &ApiState, headers: &HeaderMap) -> String {
    let token = headers
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "));
    match token {
        Some(value) => state
            .engine
            .admin_actor(value)
            .await
            .unwrap_or_else(|_| "unknown".to_owned()),
        None => "unknown".to_owned(),
    }
}

async fn authorized_admin(state: &ApiState, headers: &HeaderMap) -> bool {
    matches!(
        authorized(state, headers).await.as_deref(),
        Some("owner" | "admin")
    )
}

async fn admin_status(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    let Some(admin_role) = authorized(&state, &headers).await else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let (stats, postgres, (vespa, embeddings)) = tokio::join!(
        state.engine.stats(),
        state.engine.storage.ping(),
        state.engine.index.health_components()
    );
    match stats {
        Ok(stats) => {
            let running = state.engine.control.is_running();
            let health = serde_json::json!({
                "postgres": component_health(postgres),
                "vespa": component_health(vespa),
                "embeddings": component_health(embeddings)
            });
            let mut resources = state.engine.resource_metrics();
            resources["adaptive_budget"] = serde_json::to_value(state.engine.adaptive_budget())
                .unwrap_or(serde_json::Value::Null);
            let mut alerts = Vec::<serde_json::Value>::new();
            for component in ["postgres", "vespa", "embeddings"] {
                if health[component]["ok"] != true {
                    alerts.push(serde_json::json!({
                        "severity": "critical",
                        "code": format!("{component}_unavailable"),
                        "message": format!("اتصال سرویس {component} برقرار نیست")
                    }));
                }
            }
            if !running {
                alerts.push(serde_json::json!({
                    "severity": "warning", "code": "crawler_stopped",
                    "message": "موتور پس‌زمینه متوقف است؛ جست‌وجو در دسترس می‌ماند اما خزش و ایندکس متوقف‌اند."
                }));
            }
            if stats.pending_index > 10_000 {
                alerts.push(serde_json::json!({
                    "severity": "warning", "code": "index_backlog_high",
                    "message": "صف انتظار ایندکس از ۱۰ هزار صفحه بیشتر شده است."
                }));
            }
            if stats.retrying_queue > 1_000 {
                alerts.push(serde_json::json!({
                    "severity": "warning", "code": "crawl_retries_high",
                    "message": "تعداد کارهای دارای retry از ۱۰۰۰ بیشتر شده است."
                }));
            }
            if resources["memory_available_bytes"]
                .as_u64()
                .is_some_and(|bytes| bytes < 512 * 1024 * 1024)
            {
                alerts.push(serde_json::json!({
                    "severity": "critical", "code": "memory_pressure",
                    "message": "حافظهٔ آزاد میزبان کمتر از ۵۱۲ مگابایت است."
                }));
            }
            if resources["disk_available_bytes"]
                .as_u64()
                .is_some_and(|bytes| bytes < 5 * 1024 * 1024 * 1024)
            {
                alerts.push(serde_json::json!({
                    "severity": "critical", "code": "disk_space_low",
                    "message": "فضای آزاد دیسک داده کمتر از ۵ گیگابایت است."
                }));
            }
            Json(serde_json::json!({
                "engine_running": running,
                "admin_role": admin_role,
                "stats": stats,
                "health": health,
                "alerts": alerts,
                "resources": resources,
                "backup": state.engine.backup_status(),
                "observed_at": unix_now(),
                "version": VERSION
            }))
            .into_response()
        }
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_analytics(
    State(state): State<ApiState>,
    headers: HeaderMap,
    Query(params): Query<std::collections::HashMap<String, String>>,
) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let days = params
        .get("days")
        .and_then(|v| v.parse::<i64>().ok())
        .unwrap_or(30);
    match state.engine.storage.admin_analytics(days).await {
        Ok(data) => Json(data).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_audit(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.storage.admin_audit(100).await {
        Ok(data) => Json(serde_json::json!({"events":data})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_events(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.storage.admin_service_events(100).await {
        Ok(events) => Json(serde_json::json!({"events": events})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_queue(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.storage.admin_queue_items(100).await {
        Ok(items) => Json(serde_json::json!({"items": items})).into_response(),
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_resources(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let mut metrics = state.engine.resource_metrics();
    metrics["adaptive_budget"] =
        serde_json::to_value(state.engine.adaptive_budget()).unwrap_or(serde_json::Value::Null);
    Json(metrics).into_response()
}

async fn admin_backups(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    Json(serde_json::json!({"backups": state.engine.list_backups()})).into_response()
}

async fn admin_backup_download(
    State(state): State<ApiState>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
) -> Response {
    if authorized(&state, &headers).await.is_none() {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.open_backup(&name).await {
        Ok(file) => {
            let mut response = Response::new(Body::from_stream(ReaderStream::new(file)));
            *response.status_mut() = StatusCode::OK;
            response.headers_mut().insert(
                CONTENT_TYPE,
                HeaderValue::from_static("application/octet-stream"),
            );
            if let Ok(value) = HeaderValue::from_str(&format!("attachment; filename=\"{name}\"")) {
                response.headers_mut().insert(CONTENT_DISPOSITION, value);
            }
            response
        }
        Err(error) => (StatusCode::NOT_FOUND, error.to_string()).into_response(),
    }
}

async fn admin_backup_delete(
    State(state): State<ApiState>,
    headers: HeaderMap,
    AxumPath(name): AxumPath<String>,
) -> Response {
    if !authorized_admin(&state, &headers).await {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.delete_backup(&name) {
        Ok(()) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "backup.delete",
                    serde_json::json!({"name": name}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok": true})).into_response()
        }
        Err(error) => (StatusCode::BAD_REQUEST, error.to_string()).into_response(),
    }
}

async fn admin_backup_create(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized_admin(&state, &headers).await {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.create_backup().await {
        Ok(backup) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "backup.create",
                    serde_json::json!({"name": backup["name"]}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok": true, "backup": backup})).into_response()
        }
        Err(error) => {
            let _ = state
                .engine
                .storage
                .record_service_event("error", "backup", &error.to_string(), unix_now())
                .await;
            (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response()
        }
    }
}

async fn admin_start(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized_admin(&state, &headers).await {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.start_crawling().await {
        Ok(()) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "crawler.start",
                    serde_json::json!({}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok": true, "engine_running": true})).into_response()
        }
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

async fn admin_stop(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized_admin(&state, &headers).await {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.stop_crawling().await {
        Ok(()) => {
            let _ = state
                .engine
                .storage
                .record_admin_audit_as(
                    &admin_actor(&state, &headers).await,
                    "crawler.stop",
                    serde_json::json!({}),
                    unix_now(),
                )
                .await;
            Json(serde_json::json!({"ok": true, "engine_running": false})).into_response()
        }
        Err(error) => (StatusCode::SERVICE_UNAVAILABLE, error.to_string()).into_response(),
    }
}

#[cfg(test)]
mod site_filter_tests {
    use super::normalize_site_filter;

    #[test]
    fn site_filter_normalizes_dns_hostnames() {
        assert_eq!(
            normalize_site_filter(Some("HTTPS://WWW.Example.COM/")).unwrap(),
            Some("www.example.com".to_owned())
        );
        assert_eq!(normalize_site_filter(Some("")).unwrap(), None);
        assert_eq!(normalize_site_filter(None).unwrap(), None);
    }

    #[test]
    fn site_filter_rejects_paths_ports_and_ip_addresses() {
        assert!(normalize_site_filter(Some("example.com/path")).is_err());
        assert!(normalize_site_filter(Some("example.com:8443")).is_err());
        assert!(normalize_site_filter(Some("127.0.0.1")).is_err());
    }
}
