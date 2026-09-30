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
pub(crate) async fn list_datasets(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let id = query["id"].as_str();
    // Bound parameters make search terms literal; pagination spans all publications.
    let rows = sqlx::query(
        "SELECT r.body, (SELECT COUNT(*) FROM unified_samples s WHERE s.id=r.id AND s.revision=r.revision) AS sample_count
         FROM unified_releases r WHERE r.kind='data'
         AND (? IS NULL OR r.id=?)
         AND instr(lower(r.id), lower(?))>0
         ORDER BY r.id, json_extract(r.body,'$.dataset.revision'), json_extract(r.body,'$.dataset.split'), json_extract(r.body,'$.dataset.subset'), r.revision
         LIMIT ? OFFSET ?",
    )
    .bind(id).bind(id).bind(query["search"].as_str().unwrap_or(""))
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

pub(crate) async fn list_packages(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let role = query["role"].as_str();
    let rows: Vec<String> = sqlx::query_scalar(
        "SELECT body FROM unified_releases WHERE kind='package'
         AND instr(lower(id), lower(?))>0
         AND (? IS NULL OR CASE
           WHEN json_type(body,'$.entrypoints.environment')='text' THEN 'dataset'
           WHEN json_type(body,'$.entrypoints.agent')='text' THEN 'agent'
           ELSE 'tools' END=?)
         ORDER BY id,revision LIMIT ? OFFSET ?",
    ).bind(query["search"].as_str().unwrap_or(""))
     .bind(role).bind(role).bind(query["limit"].as_i64().unwrap()+1)
     .bind(query["offset"].as_i64().unwrap()).fetch_all(pool).await?;
    rows.into_iter().map(|body| Ok(serde_json::from_str(&body)?)).collect()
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
        let stored: Option<String> = sqlx::query_scalar(
            "SELECT body FROM unified_releases WHERE kind=? AND id=? AND revision=?",
        )
        .bind(kind)
        .bind(id)
        .bind(revision)
        .fetch_optional(&mut *tx)
        .await?;
        let stored =
            stored.ok_or_else(|| HubError::Conflict("IMMUTABLE_REVISION_CONFLICT".into()))?;
        if stored != encoded {
            return Err(HubError::Conflict("IMMUTABLE_REVISION_CONFLICT".into()));
        }
    } else {
        sqlx::query("INSERT INTO audit_log(timestamp,actor,action,resource_type,resource_id,details) VALUES(?,NULL,'PUBLISH',?,?,?)")
            .bind(crate::domain::models::now()).bind(kind).bind(id)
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

#[cfg(test)]
mod binding_tests {
    use super::*;
    use serde_json::json;
    #[tokio::test]
    async fn concurrent_splits_share_code_and_retry_is_idempotent() {
        let dir = tempfile::tempdir().unwrap();
        let pool = crate::infrastructure::db::connect(&crate::infrastructure::db::DbConfig {
            url: format!("sqlite://{}", dir.path().join("hub.db").display()),
            max_connections: 4,
            create_if_missing: true,
        })
        .await
        .unwrap();
        let a = json!({"release_format":"dataset.v1","dataset_package":{"id":"datasets/a","version":"1"},"dataset":{"revision":"a"}});
        let mut b = a.clone();
        b["dataset"]["revision"] = json!("b");
        let (first, second) = tokio::join!(
            publish(&pool, "data", "a", "a", &a, &[]),
            publish(&pool, "data", "b", "b", &b, &[])
        );
        first.unwrap();
        second.unwrap();
        publish(&pool, "data", "a", "a", &a, &[]).await.unwrap();
        let mut altered = a.clone();
        altered["dataset"]["revision"] = json!("changed");
        assert!(publish(&pool, "data", "a", "a", &altered, &[]).await.unwrap_err()
            .to_string().contains("IMMUTABLE_REVISION_CONFLICT"));
        let count: i64 =
            sqlx::query_scalar("SELECT count(*) FROM unified_releases WHERE kind='data'")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(count, 2);
        let count: i64 =
            sqlx::query_scalar("SELECT count(*) FROM audit_log WHERE action='PUBLISH'")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(count, 2);
    }
}

/// Reuse completed image imports across datasets and publication retries.
pub async fn image(pool: &SqlitePool, image: &str, platform: &str) -> Result<Option<Value>> {
    let body: Option<String> = sqlx::query_scalar("SELECT body FROM unified_image_archives WHERE image=? AND platform=?")
        .bind(image).bind(platform).fetch_optional(pool).await?;
    body.map(|text| serde_json::from_str(&text).map_err(Into::into)).transpose()
}
pub async fn store_image(pool: &SqlitePool, reference: &str, platform: &str, body: &Value) -> Result<Value> {
    sqlx::query("INSERT INTO unified_image_archives(image,platform,body) VALUES(?,?,?) ON CONFLICT DO NOTHING")
        .bind(reference).bind(platform).bind(canonical(body)?).execute(pool).await?;
    image(pool, reference, platform).await?.ok_or_else(|| crate::domain::registry::invalid("IMAGE_IMPORT_NOT_RECORDED"))
}

pub async fn repair_image_identity(pool: &SqlitePool, reference: &str, platform: &str, previous: &Value, image_id: &str) -> Result<Value> {
    let mut corrected = previous.clone();
    corrected["image_id"] = serde_json::json!(image_id);
    let updated = sqlx::query("UPDATE unified_image_archives SET body=? WHERE image=? AND platform=? AND body=?")
        .bind(canonical(&corrected)?).bind(reference).bind(platform).bind(canonical(previous)?)
        .execute(pool).await?;
    if updated.rows_affected() != 1 {
        return Err(crate::domain::registry::invalid("IMAGE_IMPORT_CHANGED_RETRY"));
    }
    Ok(corrected)
}


#[cfg(test)]
mod catalogue_tests {
    use super::*;
    #[tokio::test]
    async fn package_directory_uses_declared_roles_and_literal_search() {
        let pool = SqlitePool::connect("sqlite::memory:").await.unwrap();
        sqlx::query("CREATE TABLE unified_releases(kind TEXT,id TEXT,revision TEXT,body TEXT)").execute(&pool).await.unwrap();
        for (id,version,entries) in [("misleading/tools", "1",serde_json::json!({"agent":"x:Y"})),
            ("misleading/tools", "2",serde_json::json!({"agent":"x:Y"})),
            ("data%literal", "1",serde_json::json!({"environment":"x:Y"})),
            ("other", "1",serde_json::json!({"tools":{"a":"x:Y"}}))] {
            sqlx::query("INSERT INTO unified_releases VALUES('package',?,?,?)").bind(id).bind(version)
                .bind(serde_json::json!({"id":id,"version":version,"entrypoints":entries}).to_string()).execute(&pool).await.unwrap();
        }
        let page=list_packages(&pool,&serde_json::json!({"role":"agent","search":"tools","offset":0,"limit":1})).await.unwrap();
        assert_eq!(page.len(),2); // one look-ahead row, trimmed by Registry
        assert_eq!(page[0]["version"],"1");
        let tail=list_packages(&pool,&serde_json::json!({"role":"agent","offset":1,"limit":1})).await.unwrap();
        assert_eq!(tail.len(),1);
        assert_eq!(tail[0]["version"],"2");
        let literal=list_packages(&pool,&serde_json::json!({"search":"%","offset":0,"limit":10})).await.unwrap();
        assert_eq!(literal.len(),1);
        assert_eq!(literal[0]["id"],"data%literal");
        assert!(list_packages(&pool,&serde_json::json!({"search":"' OR 1=1 --","offset":0,"limit":10})).await.unwrap().is_empty());
    }
}
