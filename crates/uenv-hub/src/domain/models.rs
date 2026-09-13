//! Authentication and audit database records.
use serde::Deserialize;
use serde::Serialize;
use sqlx::FromRow;
use uenv_contracts::hub_http::Role;

/// Current Unix epoch in seconds.
pub fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// Row of the `api_tokens` table.
#[derive(Debug, Clone, FromRow)]
pub struct TokenRow {
    pub id: i64,
    pub token_hash: String,
    pub token_prefix: String,
    pub name: String,
    pub owner: Option<String>,
    pub role: String,
    pub namespaces: String,
    pub expires_at: Option<i64>,
    pub created_at: i64,
    pub last_used_at: Option<i64>,
    pub is_revoked: i64,
}

impl TokenRow {
    pub fn role(&self) -> Role {
        match self.role.as_str() {
            "admin" => Role::Admin,
            "publisher" => Role::Publisher,
            _ => Role::Reader,
        }
    }

    pub fn namespaces(&self) -> Vec<String> {
        serde_json::from_str(&self.namespaces).unwrap_or_default()
    }
}

/// Parameters to create an API token (hashing happens in the repository).
#[derive(Debug, Clone)]
pub struct NewToken {
    pub name: String,
    pub owner: Option<String>,
    pub role: Role,
    pub namespaces: Vec<String>,
    pub expires_at: Option<i64>,
}

/// Helper to stringify a role for storage.
pub fn role_str(role: Role) -> &'static str {
    match role {
        Role::Admin => "admin",
        Role::Publisher => "publisher",
        Role::Reader => "reader",
    }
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
