//! Audit HTTP boundary conversions.
use crate::domain::models::AuditRow;
use uenv_contracts::hub_http as dto;
fn json_value(raw: &Option<String>) -> Option<serde_json::Value> {
    raw.as_ref()
        .and_then(|value| serde_json::from_str(value).ok())
}
/// Build a public audit entry from a row.
pub fn audit_entry(row: &AuditRow) -> dto::AuditEntryDto {
    dto::AuditEntryDto {
        id: row.id,
        timestamp: row.timestamp,
        actor: row.actor.clone(),
        action: row.action.clone(),
        resource_type: row.resource_type.clone(),
        resource_id: row.resource_id.clone(),
        details: json_value(&row.details),
        source_ip: row.source_ip.clone(),
    }
}
