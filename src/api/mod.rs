use std::sync::Arc;

use axum::{
    Json, Router,
    extract::{Query, State},
    http::{HeaderMap, StatusCode, header::AUTHORIZATION},
    response::{Html, IntoResponse, Response},
    routing::{get, post},
};
use serde::{Deserialize, Serialize};

use crate::{VERSION, engine::Engine};

#[derive(Clone)]
struct ApiState {
    engine: Arc<Engine>,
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

pub fn router(engine: Arc<Engine>) -> Router {
    Router::new()
        .route("/", get(home))
        .route("/health", get(health))
        .route("/ready", get(ready))
        .route("/search", get(search))
        .route("/images", get(image_search))
        .route("/videos", get(video_search))
        .route("/admin", get(admin_ui))
        .route("/admin/status", get(admin_status))
        .route("/admin/engine/start", post(admin_start))
        .route("/admin/engine/stop", post(admin_stop))
        .with_state(ApiState { engine })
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
    match state.engine.storage.integrity_check() {
        Ok(()) => (StatusCode::OK, Json(serde_json::json!({"ready": true}))).into_response(),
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
    let results = results.into_iter().skip(offset).take(limit).collect();
    Ok(Json(SearchResponse {
        query,
        page,
        limit,
        results,
    }))
}

fn authorized(state: &ApiState, headers: &HeaderMap) -> bool {
    let Some(token) = headers
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
    else {
        return false;
    };
    state.engine.admin_authorized(token)
}

async fn admin_status(State(state): State<ApiState>, headers: HeaderMap) -> Response {
    if !authorized(&state, &headers) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    match state.engine.stats() {
        Ok(stats) => Json(serde_json::json!({
            "engine_running": state.engine.control.is_running(),
            "stats": stats,
            "version": VERSION
        }))
        .into_response(),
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
