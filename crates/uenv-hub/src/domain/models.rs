//! Audit database records.
use serde::Deserialize;
use serde::Serialize;
use sqlx::FromRow;

/// Current Unix epoch in seconds.
pub fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

// ---------------------------------------------------------------------------
// Audit
// ---------------------------------------------------------------------------

/// Row of the `audit_log` table.
#[derive(Debug, Clone, FromRow)]
pub struct AuditRow {
    pub id: i64,
    pub timestamp: i64,
    pub actor: Option<String>,
    pub action: String,
    pub resource_type: String,
    pub resource_id: Option<String>,
    pub details: Option<String>,
    pub source_ip: Option<String>,
}

/// A new audit entry to record.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct NewAuditEntry {
    pub actor: Option<String>,
    pub action: String,
    pub resource_type: String,
    pub resource_id: Option<String>,
    pub details: Option<serde_json::Value>,
    pub source_ip: Option<String>,
}
