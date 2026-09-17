//! Immutable publication and sample-index transactions, using the existing SQLite pool.
use crate::HubError;
use crate::Result;
use crate::domain::registry::canonical;
use crate::domain::registry::invalid;
use serde_json::Value;
use sqlx::Row;
use sqlx::SqlitePool;

pub(crate) struct SampleIndex {
    pub sample_id: String,
    pub position: i64,
    pub blob: String,
    pub offset: i64,
    pub length: i64,
}
pub(crate) async fn list_datasets(
    pool: &SqlitePool,
    query: &Value,
    namespaces: Option<&[String]>,
) -> Result<Vec<Value>> {
    let scope = namespaces.map(serde_json::to_string).transpose()?;
    let id = query["id"].as_str();
    // Filter permissions BEFORE LIMIT/OFFSET: neither rows nor pagination reveal
    // inaccessible namespaces. Bound parameters make search terms literal.
    let rows = sqlx::query(
        "SELECT r.body, (SELECT COUNT(*) FROM unified_samples s WHERE s.id=r.id AND s.revision=r.revision) AS sample_count
         FROM unified_releases r WHERE r.kind='data'
         AND (? IS NULL OR r.id=?)
         AND instr(lower(r.id), lower(?))>0
         AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) n WHERE n.value=substr(r.id,1,instr(r.id || '/', '/')-1)))
         ORDER BY r.id, json_extract(r.body,'$.dataset.revision'), json_extract(r.body,'$.dataset.split'), json_extract(r.body,'$.dataset.subset'), r.revision
         LIMIT ? OFFSET ?",
    )
    .bind(id).bind(id).bind(query["search"].as_str().unwrap_or(""))
    .bind(&scope).bind(&scope)
    .bind(query["limit"].as_i64().unwrap() + 1)
    .bind(query["offset"].as_i64().unwrap())
    .fetch_all(pool).await?;
    rows.into_iter()
        .map(|row| {
            let manifest: Value = serde_json::from_str(row.try_get("body")?)?;
            let count: i64 = row.try_get("sample_count")?;
            Ok(serde_json::json!({"dataset": manifest["dataset"], "sample_count": count}))
        })
        .collect()
}

pub(crate) async fn list(
    pool: &SqlitePool,
    kind: &str,
    id: &str,
    offset: i64,
    limit: i64,
) -> Result<Vec<Value>> {
    let bodies: Vec<String> = sqlx::query_scalar(
        "SELECT body FROM unified_releases WHERE kind=? AND id=? ORDER BY COALESCE(json_extract(body,'$.dataset.revision'), revision), revision LIMIT ? OFFSET ?",
    ).bind(kind).bind(id).bind(limit).bind(offset).fetch_all(pool).await?;
    bodies
        .into_iter()
        .map(|body| Ok(serde_json::from_str(&body)?))
        .collect()
}
pub(crate) async fn get(pool: &SqlitePool, kind: &str, id: &str, revision: &str) -> Result<Value> {
    let body: Option<String> = sqlx::query_scalar(
        "SELECT body FROM unified_releases WHERE kind=? AND id=? AND revision=?",
    )
    .bind(kind)
    .bind(id)
    .bind(revision)
    .fetch_optional(pool)
    .await?;
    Ok(serde_json::from_str(
        &body.ok_or_else(|| HubError::not_found("release", id))?,
    )?)
}
pub(crate) async fn publish(
    pool: &SqlitePool,
    actor: &str,
    kind: &str,
    id: &str,
    revision: &str,
    body: &Value,
    rows: &[SampleIndex],
) -> Result<()> {
    let encoded = canonical(body)?;
    let mut tx = pool.begin().await?;
    let inserted = sqlx::query("INSERT INTO unified_releases(kind,id,revision,body) VALUES(?,?,?,?) ON CONFLICT DO NOTHING")
        .bind(kind).bind(id).bind(revision).bind(&encoded).execute(&mut *tx).await?.rows_affected();
    if inserted == 0 {
        let stored: String = sqlx::query_scalar(
            "SELECT body FROM unified_releases WHERE kind=? AND id=? AND revision=?",
        )
        .bind(kind)
        .bind(id)
        .bind(revision)
        .fetch_one(&mut *tx)
        .await?;
        if stored != encoded {
            return Err(HubError::Conflict("IMMUTABLE_REVISION_CONFLICT".into()));
        }
    } else {
        sqlx::query("INSERT INTO audit_log(timestamp,actor,action,resource_type,resource_id,details) VALUES(?,?,'PUBLISH',?,?,?)")
            .bind(crate::domain::models::now()).bind(actor).bind(kind).bind(id)
            .bind(canonical(&serde_json::json!({"revision":revision,"digest":crate::domain::registry::digest(body)?}))?)
            .execute(&mut *tx).await?;
        for row in rows {
            sqlx::query("INSERT INTO unified_samples VALUES(?,?,?,?,?,?,?)")
                .bind(id)
                .bind(revision)
                .bind(&row.sample_id)
                .bind(row.position)
                .bind(&row.blob)
                .bind(row.offset)
                .bind(row.length)
                .execute(&mut *tx)
                .await?;
        }
    }
    tx.commit().await?;
    Ok(())
}
pub(crate) async fn select(
    pool: &SqlitePool,
    id: &str,
    revision: &str,
    query: &Value,
) -> Result<Vec<SampleIndex>> {
    let mut out = Vec::new();
    let rows = if let Some(ids) = query["sample_ids"].as_array() {
        if ids.len() > query["limit"].as_u64().unwrap() as usize {
            return Err(invalid("SAMPLE_SELECTION_EXCEEDS_LIMIT"));
        }
        let mut rows = Vec::new();
        for key in ids {
            rows.push(sqlx::query("SELECT sample_id,position,blob,byte_offset,length FROM unified_samples WHERE id=? AND revision=? AND sample_id=?")
                .bind(id).bind(revision).bind(key.as_str().unwrap()).fetch_optional(pool).await?
                .ok_or_else(|| HubError::not_found("sample", key.as_str().unwrap()))?);
        }
        rows
    } else {
        sqlx::query("SELECT sample_id,position,blob,byte_offset,length FROM unified_samples WHERE id=? AND revision=? AND position>=? ORDER BY position LIMIT ?")
            .bind(id).bind(revision).bind(query["offset"].as_i64().unwrap_or(0)).bind(query["limit"].as_i64().unwrap()).fetch_all(pool).await?
    };
    for row in rows {
        out.push(SampleIndex {
            sample_id: row.try_get(0)?,
            position: row.try_get(1)?,
            blob: row.try_get(2)?,
            offset: row.try_get(3)?,
            length: row.try_get(4)?,
        });
    }
    Ok(out)
}
