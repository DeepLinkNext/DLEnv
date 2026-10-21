//! Durable admission for existing Registry imports. Amounts are compressed image
//! content (deduplicated within an image), not Registry filesystem occupancy.
use crate::{
    Result,
    domain::registry::{contract, invalid},
};
use serde_json::{Value, json};
use sqlx::{Row, SqlitePool};

pub async fn bind(pool: &SqlitePool, access: &uenv_common::storage::StorageAccess) -> Result<()> {
    let identity: String =
        sqlx::query_scalar("SELECT identity FROM hub_storage_identity WHERE id=1")
            .fetch_one(pool)
            .await?;
    let path = access.directory().join(".hub-identity");
    if access.is_maintenance() {
        let saved = std::fs::read(path).map_err(|e| invalid(e.to_string()))?;
        if saved != identity.as_bytes() {
            return Err(invalid("FILE_STORE_HUB_MISMATCH"));
        }
    } else {
        uenv_common::storage::write_immutable(&path, identity.as_bytes())
            .map_err(|e| invalid(e.to_string()))?;
    }
    Ok(())
}

pub async fn reserve(
    pool: &SqlitePool,
    policy: &Value,
    image: &str,
    platform: &str,
    target: &str,
    size: u64,
    now: u64,
) -> Result<()> {
    contract("HubImageStoragePolicy", policy)?;
    let workspace = policy["workspace_id"].as_str().unwrap();
    // Acquire the SQLite write lock before reading usage (also fences other Hub
    // processes); in-memory transfer slots are not a storage quota.
    let mut tx = pool.begin_with("BEGIN IMMEDIATE").await?;
    let used:i64=sqlx::query_scalar("SELECT COALESCE(SUM(size),0) FROM (SELECT MAX(size_bytes) size FROM image_storage WHERE workspace_id=? AND state!='reclaimed' AND registry_image!=? GROUP BY registry_image)").bind(workspace).bind(target).fetch_one(&mut *tx).await?;
    if (used as u64).saturating_add(size) > policy["max_bytes"].as_u64().unwrap() {
        return Err(invalid("WORKSPACE_IMAGE_STORAGE_QUOTA"));
    }
    let expires = now
        .checked_add(
            policy["retention_days"]
                .as_u64()
                .unwrap()
                .checked_mul(86_400_000)
                .ok_or_else(|| invalid("IMAGE_RETENTION_OVERFLOW"))?,
        )
        .filter(|v| *v <= i64::MAX as u64)
        .ok_or_else(|| invalid("IMAGE_RETENTION_OVERFLOW"))?;
    sqlx::query("INSERT INTO image_storage(workspace_id,image,platform,registry_image,size_bytes,expires_at_ms,state) VALUES(?,?,?,?,?,?,'reserved') ON CONFLICT(workspace_id,image,platform) DO UPDATE SET size_bytes=excluded.size_bytes,registry_image=excluded.registry_image,expires_at_ms=excluded.expires_at_ms,state='reserved'")
        .bind(workspace).bind(image).bind(platform).bind(target).bind(i64::try_from(size).map_err(|_|invalid("IMAGE_SIZE_OVERFLOW"))?).bind(expires as i64).execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(())
}

pub async fn snapshot(pool: &SqlitePool, query: &Value, now: u64) -> Result<Value> {
    contract("HubImageStorageQuery", query)?;
    let space = query["workspace_id"].as_str().unwrap();
    let row=sqlx::query("SELECT COALESCE(SUM(size),0) bytes,COUNT(*) images,COALESCE(SUM(reserved),0) reserved,COALESCE(SUM(expired),0) expired FROM (SELECT MAX(size_bytes) size,MAX(state='reserved') reserved,MIN(expires_at_ms<=?) expired FROM image_storage WHERE workspace_id=? AND state!='reclaimed' GROUP BY registry_image)").bind(now as i64).bind(space).fetch_one(pool).await?;
    let value = json!({"workspace_id":space,"charged_bytes":row.get::<i64,_>("bytes"),"images":row.get::<i64,_>("images"),"reserved_images":row.get::<i64,_>("reserved"),"expired_images":row.get::<i64,_>("expired")});
    contract("HubImageStorageSnapshot", &value)?;
    Ok(value)
}

/// Called only while the Hub's original storage root is exclusively locked.
/// Every publication, including archived data, pins its image indefinitely.
pub async fn candidates(pool: &SqlitePool, now: u64) -> Result<Vec<(String, u64)>> {
    let rows=sqlx::query("SELECT s.registry_image,MAX(s.size_bytes) size FROM image_storage s WHERE s.state!='reclaimed' AND NOT EXISTS(SELECT 1 FROM image_storage other WHERE substr(other.registry_image,1,instr(other.registry_image,'@'))=substr(s.registry_image,1,instr(s.registry_image,'@')) AND other.state!='reclaimed' AND other.expires_at_ms>?) AND NOT EXISTS(SELECT 1 FROM unified_registry_images i WHERE substr(json_extract(i.body,'$.registry_image'),1,instr(json_extract(i.body,'$.registry_image'),'@'))=substr(s.registry_image,1,instr(s.registry_image,'@')) AND i.managed_storage=0) AND NOT EXISTS(SELECT 1 FROM unified_releases r, json_each(r.body,'$.images') i WHERE r.kind='data' AND substr(json_extract(i.value,'$.registry_image'),1,instr(json_extract(i.value,'$.registry_image'),'@'))=substr(s.registry_image,1,instr(s.registry_image,'@'))) GROUP BY s.registry_image LIMIT 1001").bind(now as i64).fetch_all(pool).await?;
    if rows.len() > 1000 {
        return Err(invalid("IMAGE_MAINTENANCE_LIMIT"));
    }
    Ok(rows
        .iter()
        .map(|row| (row.get(0), row.get::<i64, _>(1) as u64))
        .collect())
}

pub async fn reclaimed(pool: &SqlitePool, target: &str) -> Result<()> {
    let mut tx = pool.begin_with("BEGIN IMMEDIATE").await?;
    sqlx::query("UPDATE image_storage SET state='reclaimed' WHERE registry_image=?")
        .bind(target)
        .execute(&mut *tx)
        .await?;
    sqlx::query("UPDATE unified_registry_images SET reclaimed=1 WHERE json_extract(body,'$.registry_image')=?").bind(target).execute(&mut *tx).await?;
    sqlx::query("INSERT INTO audit_log(timestamp,action,resource_type,resource_id,details) VALUES(strftime('%s','now'),'DELETE','image',?,'{\"registry_gc_required\":true}')").bind(target).execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn concurrent_reservations_retries_shared_owners_and_archives_are_protected() {
        let pool = crate::infrastructure::db::connect(&crate::infrastructure::db::DbConfig {
            url: "sqlite::memory:".into(),
            max_connections: 1,
            create_if_missing: true,
        })
        .await
        .unwrap();
        let policy = json!({"workspace_id":"alice","max_bytes":10,"retention_days":1});
        let (a, b) = tokio::join!(
            reserve(
                &pool,
                &policy,
                "source/a",
                "linux/amd64",
                "target/a@sha256:aaa",
                8,
                0
            ),
            reserve(
                &pool,
                &policy,
                "source/b",
                "linux/amd64",
                "target/b@sha256:bbb",
                8,
                0
            )
        );
        assert_ne!(a.is_ok(), b.is_ok());
        let (image, target) = if a.is_ok() {
            ("source/a", "target/a@sha256:aaa")
        } else {
            ("source/b", "target/b@sha256:bbb")
        };
        reserve(&pool, &policy, image, "linux/amd64", target, 8, 0)
            .await
            .unwrap();
        assert_eq!(
            snapshot(&pool, &json!({"workspace_id":"alice"}), 0)
                .await
                .unwrap()["charged_bytes"],
            8
        );
        let bob = json!({"workspace_id":"bob","max_bytes":8,"retention_days":2});
        reserve(&pool, &bob, image, "linux/amd64", target, 8, 0)
            .await
            .unwrap();
        assert!(candidates(&pool, 86_400_000).await.unwrap().is_empty());
        let child = format!("{}@sha256:child", target.split_once('@').unwrap().0);
        reserve(
            &pool,
            &json!({"workspace_id":"child-owner","max_bytes":8,"retention_days":3}),
            "source/child",
            "linux/amd64",
            &child,
            8,
            0,
        )
        .await
        .unwrap();
        assert!(candidates(&pool, 172_800_000).await.unwrap().is_empty());
        reclaimed(&pool, &child).await.unwrap();
        assert_eq!(candidates(&pool, 172_800_000).await.unwrap().len(), 1);
        sqlx::query("INSERT INTO unified_releases VALUES('data','dataset','r1',?)")
            .bind(json!({"images":[{"registry_image":target}]}).to_string())
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO archived_data_publications VALUES('dataset','r1','retired',0)")
            .execute(&pool)
            .await
            .unwrap();
        assert!(candidates(&pool, 172_800_000).await.unwrap().is_empty());
        // Only unpublished fixture rows are removed here, never production data.
        sqlx::query("DELETE FROM unified_releases")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO unified_registry_images(image,platform,body) VALUES(?,?,?)")
            .bind(image)
            .bind("linux/amd64")
            .bind(json!({"registry_image":target}).to_string())
            .execute(&pool)
            .await
            .unwrap();
        assert!(candidates(&pool, 172_800_000).await.unwrap().is_empty()); // legacy owner unknown
        sqlx::query("UPDATE unified_registry_images SET managed_storage=1")
            .execute(&pool)
            .await
            .unwrap();
        assert_eq!(candidates(&pool, 172_800_000).await.unwrap().len(), 1);
        reclaimed(&pool, target).await.unwrap();
        assert_eq!(
            snapshot(&pool, &json!({"workspace_id":"alice"}), 0)
                .await
                .unwrap()["charged_bytes"],
            0
        );
        reserve(&pool, &policy, image, "linux/amd64", target, 8, 0)
            .await
            .unwrap();
        assert_eq!(
            snapshot(&pool, &json!({"workspace_id":"alice"}), 0)
                .await
                .unwrap()["charged_bytes"],
            8
        );
    }
}
