use std::sync::Arc;

use axum::{
    Json, Router,
    extract::{Query, State},
    http::StatusCode,
    response::{Html, IntoResponse, Response},
    routing::get,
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
        .with_state(ApiState { engine })
}

async fn home() -> Html<&'static str> {
    Html(include_str!("../../web/index.html"))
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
    let page = params.page.unwrap_or(1).clamp(1, 10_000);
    let limit = params.limit.unwrap_or(10).clamp(1, 50);
    let offset = (page - 1).saturating_mul(limit);
    if offset > 10_000 {
        return Err((StatusCode::BAD_REQUEST, "requested page is too deep".into()));
    }

    let engine = Arc::clone(&state.engine);
    let query_for_task = query.clone();
    let fetch_limit = limit + offset;
    let results = tokio::task::spawn_blocking(move || engine.search(&query_for_task, fetch_limit))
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
