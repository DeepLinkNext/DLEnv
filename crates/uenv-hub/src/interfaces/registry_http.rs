//! HTTP decoding only; publication rules live in application::registry.
use crate::application::state::AppState;
use crate::interfaces::errors::ApiError;
use crate::interfaces::errors::ApiResult;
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
use axum::routing::get;
use axum::routing::post;
use axum::routing::put;
use futures::TryStreamExt;
use serde_json::Value;
use tokio_util::io::ReaderStream;
use tokio_util::io::StreamReader;

pub fn router(state: AppState) -> Router {
    let api = Router::new()
        .route("/packages/list", post(list_packages))
        .route("/packages/catalog", post(package_catalog))
        .route("/packages/archive", post(archive_package))
        .route("/releases/list", post(list_releases))
        .route("/data/list", post(list_datasets))
        .route("/data/catalog", post(dataset_catalog))
        .route("/data/versions", post(dataset_versions))
        .route("/data/publications", post(declare_publication))
        .route("/data/archive", post(archive_publication))
        .route("/packages/publish", post(publish_package))
        .route("/packages/resolve", post(package))
        .route("/data/publish", post(publish_data))
        .route("/images/import", post(import_image))
        .route("/images/ensure", post(ensure_image))
        .route("/images/resolve", post(resolve_image))
        .route("/images/storage", post(image_storage))
        .route("/data/resolve", post(data))
        .route("/data/samples", post(samples))
        .route("/files/read", post(file))
        .route(
            "/files/:digest",
            put(upload).layer(DefaultBodyLimit::disable()),
        )
        .route("/admin/audit-log", get(super::admin_http::audit_log))
        .layer(axum::middleware::from_fn(service_auth))
        .layer(DefaultBodyLimit::max(16 * 1024 * 1024))
        .layer(axum::middleware::from_fn_with_state(
            state.clone(),
            crate::interfaces::middleware::rate_limit,
        ));
    Router::new()
        .route("/healthz", get(super::health_http::healthz))
        .route("/metrics", get(super::health_http::metrics))
        .route("/version", get(super::health_http::version))
        .nest("/api/v1", api)
        .layer(axum::middleware::from_fn(
            crate::interfaces::middleware::request_context,
        ))
        .layer(super::cors::build_cors(&state.config.cors))
        .with_state(state)
}
async fn list_packages(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.list_packages(&v).await?))
}
async fn list_releases(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.list_releases(&v).await?))
}
async fn list_datasets(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.list_datasets(&v).await?))
}
async fn publish_package(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.publish_package(v).await?))
}
async fn package(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.package(&v).await?))
}
async fn image_storage(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.image_storage(&v).await?))
}
async fn import_image(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.import_image(&v, &s.config.images).await?))
}
async fn ensure_image(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.ensure_image(&v, &s.config.images).await?))
}
async fn resolve_image(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.resolve_image(&v).await?))
}
async fn publish_data(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.publish_data(v).await?))
}
async fn data(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.data(&v).await?))
}
async fn samples(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.samples(&v).await?))
}
async fn upload(
    State(s): State<AppState>,
    Path(hash): Path<String>,
    headers: HeaderMap,
    body: Body,
) -> ApiResult<Response> {
    use axum::body::HttpBody;
    let expected_size = match headers.get(header::CONTENT_LENGTH) {
        Some(value) => value
            .to_str()
            .ok()
            .and_then(|value| value.parse::<u64>().ok()),
        None if body.is_end_stream() => Some(0),
        None => None,
    }
    .ok_or_else(|| {
        ApiError::from(crate::HubError::InvalidManifest(
            "CONTENT_LENGTH_REQUIRED".into(),
        ))
    })?;
    let stream = body.into_data_stream().map_err(std::io::Error::other);
    let reader = StreamReader::new(stream);
    let size = s.registry.files.put(&hash, expected_size, reader).await?;
    s.registry.record_upload(&hash, size).await?;
    let media = headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/octet-stream");
    Ok(Json(serde_json::json!({"uri":format!("uenv-hub-file://{hash}"),"digest":hash,"size_bytes":size,"media_type":media})).into_response())
}
async fn file(State(s): State<AppState>, Json(v): Json<Value>) -> ApiResult<Response> {
    let path = s.registry.file(&v).await?;
    let input = tokio::fs::File::open(path)
        .await
        .map_err(|_| ApiError::from(crate::HubError::Internal("FILE_UNREADABLE".into())))?;
    Ok((
        [(header::CONTENT_TYPE, "application/octet-stream")],
        Body::from_stream(ReaderStream::new(input)),
    )
        .into_response())
}

async fn dataset_catalog(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.dataset_directory(&v, false).await?))
}
async fn dataset_versions(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.dataset_directory(&v, true).await?))
}
async fn declare_publication(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.declare_publication(&v).await?))
}

async fn archive_publication(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.archive_publication(&v).await?))
}

async fn package_catalog(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.package_catalog(&v).await?))
}
async fn archive_package(
    State(s): State<AppState>,
    Json(v): Json<Value>,
) -> ApiResult<Json<Value>> {
    Ok(Json(s.registry.archive_package(&v).await?))
}

async fn service_auth(request: axum::extract::Request, next: axum::middleware::Next) -> Response {
    let path = request.uri().path();
    let read = [
        "/packages/list",
        "/packages/catalog",
        "/releases/list",
        "/data/list",
        "/data/catalog",
        "/data/versions",
        "/packages/resolve",
        "/data/resolve",
        "/data/samples",
        "/files/read",
        "/images/resolve",
    ];
    let scope = if read.contains(&path.trim_start_matches("/api/v1")) {
        "hub.read"
    } else {
        "hub.write"
    };
    match uenv_common::service_auth::authorize(request.headers().get("authorization").and_then(|v| v.to_str().ok()), scope, None) {
        Ok(()) => next.run(request).await,
        Err(e) => (if e.message()=="SERVICE_SCOPE_DENIED" { axum::http::StatusCode::FORBIDDEN } else { axum::http::StatusCode::UNAUTHORIZED }, Json(serde_json::json!({"error":{"message":e.message()}}))).into_response(),
    }
}
