use std::sync::Arc;

use axum::{
    Json, Router,
    extract::{Query, State},
    http::{HeaderMap, StatusCode, header::AUTHORIZATION},
    response::{Html, IntoResponse, Response},
    routing::{get, post},
};
use serde::{Deserialize, Serialize};
use tokio::sync::Semaphore;

use crate::{VERSION, engine::Engine};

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
    let engine = Arc::clone(&state.engine);
    match tokio::task::spawn_blocking(move || engine.storage.integrity_check()).await {
        Ok(Ok(())) => (StatusCode::OK, Json(serde_json::json!({"ready": true}))).into_response(),
        Ok(Err(err)) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({"ready": false, "error": err.to_string()})),
        )
            .into_response(),
        Err(err) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({"ready": false, "error": err.to_string()})),
        )
            .into_response(),
    }
}

async fn search(
    State(state): State<ApiState>,
    Query(params): Query<SearchParams>,
) -> Result<Json<SearchResponse>, (StatusCode, String)> {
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

    let engine = Arc::clone(&state.engine);
    let query_for_task = query.clone();
    let results =
        tokio::task::spawn_blocking(move || engine.search(&query_for_task, offset, limit))
            .await
            .map_err(|err| (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()))?
            .map_err(|err| (StatusCode::BAD_REQUEST, err.to_string()))?;

    Ok(Json(SearchResponse {
        query,
        page,
        limit,
        results,
    }))
}

async fn news_search(
    State(state): State<ApiState>,
    Query(params): Query<SearchParams>,
) -> Result<Json<SearchResponse>, (StatusCode, String)> {
    let _permit = state.news_slots.clone().try_acquire_owned().map_err(|_| {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            "news search capacity is temporarily full".into(),
        )
    })?;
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
    let engine = Arc::clone(&state.engine);
    let query_for_task = query.clone();
    let results = tokio::task::spawn_blocking(move || {
        engine
            .index
            .search_news(&query_for_task, offset, limit, crate::engine::unix_now())
    })
    .await
    .map_err(|err| (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()))?
    .map_err(|err| (StatusCode::BAD_REQUEST, err.to_string()))?;
    Ok(Json(SearchResponse {
        query,
        page,
        limit,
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
    let _permit = state.media_slots.clone().try_acquire_owned().map_err(|_| {
        (
            StatusCode::SERVICE_UNAVAILABLE,
            "media search capacity is temporarily full".into(),
        )
    })?;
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

    let engine = Arc::clone(&state.engine);
    let query_for_task = query.clone();
    let type_for_task = media_type.to_owned();
    let results = tokio::task::spawn_blocking(move || {
        engine
            .index
            .search_media(&query_for_task, &type_for_task, offset, limit)
    })
    .await
    .map_err(|err| (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()))?
    .map_err(|err| (StatusCode::BAD_REQUEST, err.to_string()))?;

    Ok(Json(MediaSearchResponse {
        query,
        page,
        limit,
        media_type: media_type.to_owned(),
        results,
    }))
}

fn authorized(state: &ApiState, headers: &HeaderMap) -> bool {
    let Some(token) = headers
        .get(AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
    else {
        return false;
    };
    state.engine.admin_authorized(token)
}

async fn admin_status(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized(&state, &headers) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let engine = Arc::clone(&state.engine);
    match tokio::task::spawn_blocking(move || engine.stats()).await {
        Ok(Ok(stats)) => Json(serde_json::json!({
            "engine_running": state.engine.control.is_running(),
            "stats": stats,
            "version": VERSION
        }))
        .into_response(),
        Ok(Err(err)) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

async fn admin_start(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized(&state, &headers) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.start_crawling() {
        Ok(()) => Json(serde_json::json!({"ok": true, "engine_running": true})).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

async fn admin_stop(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized(&state, &headers) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.stop_crawling() {
        Ok(()) => Json(serde_json::json!({"ok": true, "engine_running": false})).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}
