//! Shared authentication and audit storage on the Hub database pool.
use crate::domain::error::HubError;
use crate::domain::error::Result;
use crate::domain::models::*;
use crate::infrastructure::auth;
use crate::infrastructure::convert;
use sqlx::SqlitePool;
use uenv_contracts::hub_http as dto;
#[derive(Clone)]
pub struct SqliteStore {
    pool: SqlitePool,
}

impl SqliteStore {
    /// Reuse an exact credential after an interrupted installer response.
    pub async fn ensure_reader_token(
        &self,
        new: NewToken,
        secret: &str,
    ) -> Result<dto::CreateTokenResponse> {
        if new.role != dto::Role::Reader
            || secret.len() < 32
            || secret.len() > 256
            || !secret
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
            || new.namespaces.is_empty()
            || new.namespaces.iter().any(|n| n == "*" || n.is_empty())
            || new.expires_at.is_some()
        {
            return Err(HubError::InvalidManifest(
                "Provisioned reader requires a strong secret and explicit namespaces".into(),
            ));
        }
        if let Some(existing) = self.authenticate(secret).await? {
            if existing.name != new.name
                || existing.owner != new.owner
                || existing.role != new.role
                || existing.namespaces != new.namespaces
            {
                return Err(HubError::Conflict(
                    "Credential already belongs to another principal".into(),
                ));
            }
            return Ok(dto::CreateTokenResponse {
                id: existing.id,
                name: existing.name,
                role: existing.role,
                token: secret.into(),
            });
        }
        // A revoked/expired credential must not be silently resurrected.
        let (count,): (i64,) =
            sqlx::query_as("SELECT COUNT(*) FROM api_tokens WHERE token_prefix = ?")
                .bind(auth::prefix_of(secret))
                .fetch_one(&self.pool)
                .await?;
        if count != 0 {
            return Err(HubError::Conflict(
                "Credential prefix already exists; refusing replacement".into(),
            ));
        }
        let name = new.name.clone();
        let role = new.role;
        let id = self.create_token_with_secret(new, secret).await?;
        Ok(dto::CreateTokenResponse {
            id,
            name,
            role,
            token: secret.into(),
        })
    }

    pub fn new(pool: SqlitePool) -> Self {
        Self { pool }
    }

    pub fn pool(&self) -> &SqlitePool {
        &self.pool
    }

    /// Create an API token, returning its plaintext (shown once).
    pub async fn create_token(&self, new_token: NewToken) -> Result<dto::CreateTokenResponse> {
        let generated = auth::generate_token().map_err(HubError::Internal)?;
        let ns = serde_json::to_string(&new_token.namespaces)?;
        let ts = now();
        let res = sqlx::query(
            "INSERT INTO api_tokens \
             (token_hash, token_prefix, name, owner, role, namespaces, expires_at, created_at) \
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(&generated.hash)
        .bind(&generated.prefix)
        .bind(&new_token.name)
        .bind(&new_token.owner)
        .bind(role_str(new_token.role))
        .bind(&ns)
        .bind(new_token.expires_at)
        .bind(ts)
        .execute(&self.pool)
        .await?;

        Ok(dto::CreateTokenResponse {
            id: res.last_insert_rowid(),
            name: new_token.name,
            role: new_token.role,
            token: generated.plaintext,
        })
    }

    /// Create a token with a caller-supplied plaintext secret (used by the
    /// server's bootstrap-admin flow). Returns the new token id.
    pub async fn create_token_with_secret(
        &self,
        new_token: NewToken,
        plaintext: &str,
    ) -> Result<i64> {
        let hash = auth::hash_token(plaintext).map_err(HubError::Internal)?;
        let prefix = auth::prefix_of(plaintext);
        let ns = serde_json::to_string(&new_token.namespaces)?;
        let ts = now();
        let res = sqlx::query(
            "INSERT INTO api_tokens \
             (token_hash, token_prefix, name, owner, role, namespaces, expires_at, created_at) \
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(&hash)
        .bind(&prefix)
        .bind(&new_token.name)
        .bind(&new_token.owner)
        .bind(role_str(new_token.role))
        .bind(&ns)
        .bind(new_token.expires_at)
        .bind(ts)
        .execute(&self.pool)
        .await?;
        Ok(res.last_insert_rowid())
    }

    /// Authenticate a plaintext token, returning the principal if valid.
    pub async fn authenticate(&self, plaintext: &str) -> Result<Option<dto::TokenInfo>> {
        let prefix = auth::prefix_of(plaintext);
        let candidates = sqlx::query_as::<_, TokenRow>(
            "SELECT * FROM api_tokens WHERE token_prefix = ? AND is_revoked = 0",
        )
        .bind(&prefix)
        .fetch_all(&self.pool)
        .await?;

        let now_ts = now();
        for row in &candidates {
            if let Some(exp) = row.expires_at
                && exp < now_ts
            {
                continue;
            }
            if auth::verify_token(plaintext, &row.token_hash) {
                let _ = sqlx::query("UPDATE api_tokens SET last_used_at = ? WHERE id = ?")
                    .bind(now_ts)
                    .bind(row.id)
                    .execute(&self.pool)
                    .await;
                return Ok(Some(convert::token_info(row)));
            }
        }
        Ok(None)
    }

    /// Revoke a token by id.
    pub async fn revoke_token(&self, id: i64) -> Result<()> {
        let res = sqlx::query("UPDATE api_tokens SET is_revoked = 1 WHERE id = ?")
            .bind(id)
            .execute(&self.pool)
            .await?;
        if res.rows_affected() == 0 {
            return Err(HubError::not_found("token", id.to_string()));
        }
        Ok(())
    }

    /// Count active tokens (used for bootstrap detection).
    pub async fn token_count(&self) -> Result<i64> {
        let (n,): (i64,) = sqlx::query_as("SELECT COUNT(*) FROM api_tokens")
            .fetch_one(&self.pool)
            .await?;
        Ok(n)
    }

    // ---------------------------------------------------------------- audit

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
