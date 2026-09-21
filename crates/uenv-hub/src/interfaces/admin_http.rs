//! Read publication and historical audit records.
use crate::application::state::AppState;
use crate::interfaces::errors::ApiResult;
use axum::{
    Json,
    extract::{Query, State},
};
use serde::Deserialize;
use uenv_contracts::hub_http as dto;
fn one() -> u32 {
    1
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
    Query(q): Query<AuditQuery>,
) -> ApiResult<Json<Vec<dto::AuditEntryDto>>> {
    let entries = state.store.query_audit(q.page, q.per_page).await?;
    Ok(Json(entries))
}
