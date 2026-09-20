//! Token administration and audit queries.
use crate::application::state::AppState;
use crate::domain::models::NewToken;
use crate::interfaces::errors::ApiResult;
use crate::interfaces::middleware::Principal;
use crate::interfaces::middleware::ensure_role;
use axum::Json;
use axum::extract::ConnectInfo;
use axum::extract::Path;
use axum::extract::Query;
use axum::extract::State;
use axum::http::StatusCode;
use serde::Deserialize;
use std::net::SocketAddr;
use uenv_contracts::hub_http as dto;
use uenv_contracts::hub_http::Role;
fn one() -> u32 {
    1
}
fn client_ip(connect_info: &Option<ConnectInfo<SocketAddr>>) -> Option<String> {
    connect_info.as_ref().map(|ci| ci.0.ip().to_string())
}
pub(crate) async fn create_token(
    State(state): State<AppState>,
    Principal(principal): Principal,
    connect_info: Option<ConnectInfo<SocketAddr>>,
    Json(req): Json<dto::CreateTokenRequest>,
) -> ApiResult<(StatusCode, Json<dto::CreateTokenResponse>)> {
    ensure_role(&principal, Role::Admin)?;
    let new_token = NewToken {
        name: req.name,
        owner: req.owner,
        role: req.role,
        namespaces: req.namespaces,
        expires_at: req.expires_at,
    };
    let resp = if let Some(secret) = req.secret {
        state.store.ensure_reader_token(new_token, &secret).await?
    } else {
        state.store.create_token(new_token).await?
    };
    record_audit(
        &state,
        &principal,
        client_ip(&connect_info),
        "CREATE",
        "token",
        &resp.id.to_string(),
    )
    .await;
    Ok((StatusCode::CREATED, Json(resp)))
}

pub(crate) async fn revoke_token(
    State(state): State<AppState>,
    Principal(principal): Principal,
    connect_info: Option<ConnectInfo<SocketAddr>>,
    Path(id): Path<i64>,
) -> ApiResult<StatusCode> {
    ensure_role(&principal, Role::Admin)?;
    state.store.revoke_token(id).await?;
    record_audit(
        &state,
        &principal,
        client_ip(&connect_info),
        "DELETE",
        "token",
        &id.to_string(),
    )
    .await;
    Ok(StatusCode::NO_CONTENT)
}

/// Best-effort audit write for admin token operations.
async fn record_audit(
    state: &AppState,
    principal: &dto::TokenInfo,
    source_ip: Option<String>,
    action: &str,
    resource_type: &str,
    resource_id: &str,
) {
    let entry = crate::domain::models::NewAuditEntry {
        actor: Some(principal.name.clone()),
        action: action.to_string(),
        resource_type: resource_type.to_string(),
        resource_id: Some(resource_id.to_string()),
        details: None,
        source_ip,
    };
    if let Err(e) = state.store.record_audit(entry).await {
        tracing::warn!(error = %e, "failed to record audit entry");
    }
}

#[derive(Debug, Deserialize)]
pub(crate) struct AuditQuery {
    #[serde(default = "one")]
    page: u32,
    #[serde(default = "fifty")]
    per_page: u32,
}
fn fifty() -> u32 {
    50
}

pub(crate) async fn audit_log(
    State(state): State<AppState>,
    Principal(principal): Principal,
    Query(q): Query<AuditQuery>,
) -> ApiResult<Json<Vec<dto::AuditEntryDto>>> {
    ensure_role(&principal, Role::Admin)?;
    let entries = state.store.query_audit(q.page, q.per_page).await?;
    Ok(Json(entries))
}
