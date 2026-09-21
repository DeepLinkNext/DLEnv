//! Audit records and shared access to the Hub SQLite pool.
use crate::Result;
use crate::domain::models::*;
use crate::infrastructure::convert;
use sqlx::SqlitePool;
use uenv_contracts::hub_http as dto;
#[derive(Clone)]
pub struct SqliteStore {
    pool: SqlitePool,
}
impl SqliteStore {
    pub fn new(pool: SqlitePool) -> Self {
        Self { pool }
    }
    pub fn pool(&self) -> &SqlitePool {
        &self.pool
    }
    /// Append an audit entry.
    pub async fn record_audit(&self, entry: NewAuditEntry) -> Result<()> {
        let details = match &entry.details {
            Some(d) => Some(serde_json::to_string(d)?),
            None => None,
        };
        sqlx::query(
            "INSERT INTO audit_log \
             (timestamp, actor, action, resource_type, resource_id, details, source_ip) \
             VALUES (?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(now())
        .bind(&entry.actor)
        .bind(&entry.action)
        .bind(&entry.resource_type)
        .bind(&entry.resource_id)
        .bind(&details)
        .bind(&entry.source_ip)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Query the audit log (newest first).
    pub async fn query_audit(&self, page: u32, per_page: u32) -> Result<Vec<dto::AuditEntryDto>> {
        let per_page = per_page.clamp(1, 500) as i64;
        let offset = (page.max(1) - 1) as i64 * per_page;
        let rows = sqlx::query_as::<_, AuditRow>(
            "SELECT * FROM audit_log ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
        )
        .bind(per_page)
        .bind(offset)
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.iter().map(convert::audit_entry).collect())
    }
}
