//! Hub liveness, metrics and build identity.
use crate::application::state::AppState;
use axum::Json;
use axum::extract::State;
use axum::http::StatusCode;
use axum::http::header;
use axum::response::IntoResponse;
use axum::response::Response;
use uenv_contracts::hub_http as dto;
pub(crate) async fn healthz(State(state): State<AppState>) -> Response {
    let db_ok = crate::infrastructure::db::health_check(state.store.pool())
        .await
        .is_ok();
    let body = dto::HealthResponse {
        status: if db_ok {
            "ok".into()
        } else {
            "degraded".into()
        },
        db: if db_ok { "up".into() } else { "down".into() },
        details: Default::default(),
    };
    let status = if db_ok {
        StatusCode::OK
    } else {
        StatusCode::SERVICE_UNAVAILABLE
    };
    (status, Json(body)).into_response()
}

pub(crate) async fn metrics(State(state): State<AppState>) -> Response {
    (
        [(header::CONTENT_TYPE, "text/plain; version=0.0.4")],
        state.metrics.render(),
    )
        .into_response()
}

pub(crate) async fn version() -> Json<dto::VersionInfo> {
    Json(dto::VersionInfo {
        name: "uenv-hub".into(),
        version: env!("CARGO_PKG_VERSION").into(),
        git_sha: option_env!("UENV_HUB_GIT_SHA").map(|s| s.to_string()),
    })
}
