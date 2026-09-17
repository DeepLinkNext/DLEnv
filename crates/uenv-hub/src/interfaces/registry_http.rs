//! HTTP authentication/decoding only; publication rules live in core::registry.
use crate::application::state::AppState;
use crate::interfaces::errors::ApiError;
use crate::interfaces::errors::ApiResult;
use crate::interfaces::middleware::Principal;
use crate::interfaces::middleware::ensure_role;
use axum::Json;
use axum::Router;
use axum::body::Body;
use axum::extract::DefaultBodyLimit;
use axum::extract::Path;
use axum::extract::State;
use axum::http::HeaderMap;
use axum::http::header;
use axum::response::IntoResponse;
use axum::response::Response;
use axum::routing::delete;
use axum::routing::get;
use axum::routing::post;
use axum::routing::put;
use futures::TryStreamExt;
use serde_json::Value;
use tokio_util::io::ReaderStream;
use tokio_util::io::StreamReader;
use uenv_contracts::hub_http::Role;

pub fn router(state: AppState) -> Router {
    let protected = Router::new()
        .route("/releases/list", post(list_releases))
        .route("/data/list", post(list_datasets))
        .route("/packages/publish", post(publish_package))
        .route("/packages/resolve", post(package))
        .route("/data/publish", post(publish_data))
        .route("/data/resolve", post(data))
        .route("/data/samples", post(samples))
        .route("/files/read", post(file))
        .route(
            "/files/:digest",
            put(upload).layer(DefaultBodyLimit::disable()),
        )
        .route("/admin/tokens", post(super::admin_http::create_token))
        .route("/admin/tokens/:id", delete(super::admin_http::revoke_token))
        .route("/admin/audit-log", get(super::admin_http::audit_log))
        .layer(DefaultBodyLimit::max(16 * 1024 * 1024))
        .layer(axum::middleware::from_fn_with_state(
            state.clone(),
            crate::interfaces::middleware::auth,
        ));
    Router::new()
        .route("/healthz", get(super::health_http::healthz))
        .route("/metrics", get(super::health_http::metrics))
        .route("/version", get(super::health_http::version))
        .nest("/api/v1", protected)
        .layer(axum::middleware::from_fn(
            crate::interfaces::middleware::request_context,
        ))
        .layer(super::cors::build_cors(&state.config.cors))
        .with_state(state)
}
async fn list_releases(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.list_releases(&p, &v).await?))
}
async fn list_datasets(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.list_datasets(&p, &v).await?))
}
async fn publish_package(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.publish_package(&p, v).await?))
}
async fn package(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.package(&p, &v).await?))
}
async fn publish_data(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.publish_data(&p, v).await?))
}
async fn data(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.data(&p, &v).await?))
}
async fn samples(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.samples(&p, &v).await?))
}
async fn upload(
    State(s): State<AppState>,
    Principal(p): Principal,
    Path(hash): Path<String>,
    headers: HeaderMap,
    body: Body,
) -> ApiResult<Response> {
    ensure_role(&p, Role::Publisher)?;
    let stream = body.into_data_stream().map_err(std::io::Error::other);
    let reader = StreamReader::new(stream);
    let size = tokio::time::timeout(
        std::time::Duration::from_secs(300),
        s.registry.files.put(&hash, reader),
    )
    .await
    .map_err(|_| ApiError::from(crate::HubError::InvalidManifest("UPLOAD_TIMEOUT".into())))??;
    s.registry.record_upload(&p, &hash, size).await?;
    let media = headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/octet-stream");
    Ok(Json(serde_json::json!({"uri":format!("uenv-hub-file://{hash}"),"digest":hash,"size_bytes":size,"media_type":media})).into_response())
}
async fn file(
    State(s): State<AppState>,
    Principal(p): Principal,
    Json(v): Json<Value>,
) -> ApiResult<Response> {
    let path = s.registry.file(&p, &v).await?;
    let input = tokio::fs::File::open(path)
        .await
        .map_err(|_| ApiError::from(crate::HubError::Internal("FILE_UNREADABLE".into())))?;
    Ok((
        [(header::CONTENT_TYPE, "application/octet-stream")],
        Body::from_stream(ReaderStream::new(input)),
    )
        .into_response())
}
