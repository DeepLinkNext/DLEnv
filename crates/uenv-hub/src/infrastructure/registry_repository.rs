//! Immutable publication and sample-index transactions, using the existing SQLite pool.
use crate::HubError;
use crate::Result;
use crate::domain::registry::canonical;
use crate::domain::registry::invalid;
use serde_json::Value;
use sqlx::Row;
use sqlx::SqlitePool;

fn scope_versions(query: &Value) -> Option<String> {
    query.get("scope").map(|scope| scope["versions"].to_string())
}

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
         AND NOT EXISTS (SELECT 1 FROM archived_data_publications a WHERE a.id=r.id AND a.revision=json_extract(r.body,'$.dataset.revision'))
         AND (? IS NULL OR r.id=?)
         AND instr(lower(r.id), lower(?))>0
         AND NOT EXISTS (SELECT 1 FROM data_publications d WHERE d.id=r.id
             AND d.revision=json_extract(r.body,'$.dataset.revision')
             AND json_array_length(d.declaration,'$.partitions') !=
                 (SELECT COUNT(*) FROM unified_releases p WHERE p.kind='data' AND p.id=d.id AND json_extract(p.body,'$.dataset.revision')=d.revision))
         AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) allowed WHERE json_extract(allowed.value,'$.id')=r.id AND json_extract(allowed.value,'$.version')=json_extract(r.body,'$.dataset.revision')))
         ORDER BY r.id, json_extract(r.body,'$.dataset.revision'), json_extract(r.body,'$.dataset.split'), json_extract(r.body,'$.dataset.subset'), r.revision
         LIMIT ? OFFSET ?",
    )
    .bind(id).bind(id).bind(query["search"].as_str().unwrap_or(""))
    .bind(scope_versions(query)).bind(scope_versions(query))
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

fn package_order(a: &Value, b: &Value) -> std::cmp::Ordering {
    a["id"].as_str().cmp(&b["id"].as_str()).then_with(|| {
        let av = a["version"].as_str().unwrap();
        let bv = b["version"].as_str().unwrap();
        match (semver::Version::parse(av), semver::Version::parse(bv)) {
            (Ok(a), Ok(b)) => a.cmp(&b).then_with(|| av.cmp(bv)),
            (Ok(_), Err(_)) => std::cmp::Ordering::Greater,
            (Err(_), Ok(_)) => std::cmp::Ordering::Less,
            (Err(_), Err(_)) => av.cmp(bv),
        }
    })
}
async fn visible_packages(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let role = query["role"].as_str();
    let bodies: Vec<String> = sqlx::query_scalar(
        "SELECT body FROM unified_releases r WHERE kind='package'
         AND NOT EXISTS (SELECT 1 FROM archived_package_releases a WHERE a.id=r.id AND a.version=r.revision)
         AND instr(lower(id), lower(?))>0
         AND (? IS NULL OR CASE
           WHEN json_type(body,'$.entrypoints.environment')='text' THEN 'dataset'
           WHEN json_type(body,'$.entrypoints.agent')='text' THEN 'agent'
           ELSE 'tools' END=?)
         AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) allowed WHERE json_extract(allowed.value,'$.id')=r.id AND json_extract(allowed.value,'$.version')=r.revision))"
    ).bind(query["search"].as_str().unwrap_or("")).bind(role).bind(role).bind(scope_versions(query)).bind(scope_versions(query)).fetch_all(pool).await?;
    let mut rows = bodies
        .into_iter()
        .map(|body| Ok(serde_json::from_str(&body)?))
        .collect::<Result<Vec<Value>>>()?;
    rows.sort_by(package_order);
    Ok(rows)
}
fn package_page(rows: Vec<Value>, query: &Value) -> Vec<Value> {
    rows.into_iter()
        .skip(usize::try_from(query["offset"].as_u64().unwrap()).unwrap_or(usize::MAX))
        .take(query["limit"].as_u64().unwrap() as usize + 1)
        .collect()
}
pub(crate) async fn list_packages(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    Ok(package_page(visible_packages(pool, query).await?, query))
}
pub(crate) async fn package_catalog(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let mut counts = std::collections::BTreeMap::<String, usize>::new();
    for row in visible_packages(pool, query).await? {
        *counts
            .entry(row["id"].as_str().unwrap().to_owned())
            .or_default() += 1;
    }
    Ok(package_page(
        counts
            .into_iter()
            .map(|(id, count)| serde_json::json!({"id":id,"version_count":count}))
            .collect(),
        query,
    ))
}

pub(crate) async fn list(
    pool: &SqlitePool,
    kind: &str,
    id: &str,
    offset: i64,
    limit: i64,
    scope: Option<&Value>,
) -> Result<Vec<Value>> {
    if kind == "package" {
        let mut query = serde_json::json!({"search":id,"offset":0,"limit":100});
        if let Some(scope) = scope { query["scope"] = scope.clone(); }
        let rows = visible_packages(pool, &query)
            .await?
            .into_iter()
            .filter(|row| row["id"] == id);
        return Ok(rows
            .skip(usize::try_from(offset).unwrap_or(usize::MAX))
            .take(limit as usize)
            .collect());
    }
    let versions = scope.map(|s| s["versions"].to_string());
    let bodies: Vec<String> = sqlx::query_scalar(
        "SELECT body FROM unified_releases r WHERE kind=? AND id=?
         AND (kind!='data' OR NOT EXISTS (SELECT 1 FROM archived_data_publications a WHERE a.id=r.id AND a.revision=json_extract(r.body,'$.dataset.revision')))
         AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) allowed WHERE json_extract(allowed.value,'$.id')=r.id AND json_extract(allowed.value,'$.version')=json_extract(r.body,'$.dataset.revision')))
         ORDER BY COALESCE(json_extract(body,'$.dataset.revision'), revision), revision LIMIT ? OFFSET ?",
    ).bind(kind).bind(id).bind(&versions).bind(&versions).bind(limit).bind(offset).fetch_all(pool).await?;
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
    if kind == "data" {
        let data_revision = body["dataset"]["revision"].as_str().unwrap();
        let siblings: Vec<String> = sqlx::query_scalar("SELECT body FROM unified_releases WHERE kind='data' AND id=? AND json_extract(body,'$.dataset.revision')=?")
            .bind(id).bind(data_revision).fetch_all(&mut *tx).await?;
        for stored in siblings {
            let other: Value = serde_json::from_str(&stored)?;
            if other["dataset_package"] != body["dataset_package"] {
                return Err(HubError::Conflict("PUBLICATION_PACKAGE_CONFLICT".into()));
            }
        }
        let declared: Option<String> = sqlx::query_scalar(
            "SELECT declaration FROM data_publications WHERE id=? AND revision=?",
        )
        .bind(id)
        .bind(data_revision)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(declared) = declared {
            let declared: Value = serde_json::from_str(&declared)?;
            if declared["dataset_package"] != body["dataset_package"]
                || !declared["partitions"]
                    .as_array()
                    .unwrap()
                    .contains(&body["dataset"])
            {
                return Err(HubError::Conflict("PUBLICATION_PARTITION_CONFLICT".into()));
            }
        }
    }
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
        assert!(
            publish(&pool, "data", "a", "a", &altered, &[])
                .await
                .unwrap_err()
                .to_string()
                .contains("IMMUTABLE_REVISION_CONFLICT")
        );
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
    let body: Option<String> =
        sqlx::query_scalar("SELECT body FROM unified_registry_images WHERE image=? AND platform=? AND reclaimed=0")
            .bind(image)
            .bind(platform)
            .fetch_optional(pool)
            .await?;
    body.map(|text| serde_json::from_str(&text).map_err(Into::into))
        .transpose()
}

/// Bodies whose `image` key is `repository@sha256:…` for the platform.
pub async fn images_for_repository(
    pool: &SqlitePool,
    repository: &str,
    platform: &str,
) -> Result<Vec<Value>> {
    let prefix = format!("{repository}@sha256:");
    let rows: Vec<String> = sqlx::query_scalar(
        "SELECT body FROM unified_registry_images WHERE platform=? AND reclaimed=0 AND image LIKE ? ESCAPE '\\'",
    )
    .bind(platform)
    .bind(format!(
        "{}%",
        prefix.replace('\\', "\\\\").replace('%', "\\%").replace('_', "\\_")
    ))
    .fetch_all(pool)
    .await?;
    let mut out = Vec::with_capacity(rows.len());
    for text in rows {
        let body: Value = serde_json::from_str(&text)?;
        if body
            .get("image")
            .and_then(Value::as_str)
            .is_some_and(|image| image.starts_with(&prefix))
        {
            out.push(body);
        }
    }
    Ok(out)
}
pub async fn store_image(
    pool: &SqlitePool,
    reference: &str,
    platform: &str,
    body: &Value,
    managed: bool,
) -> Result<Value> {
    sqlx::query("INSERT INTO unified_registry_images(image,platform,body,managed_storage) VALUES(?,?,?,?) ON CONFLICT(image,platform) DO UPDATE SET reclaimed=0, managed_storage=MIN(managed_storage,excluded.managed_storage)")
        .bind(reference).bind(platform).bind(canonical(body)?).bind(managed).execute(pool).await?;
    let stored = image(pool, reference, platform)
        .await?
        .ok_or_else(|| crate::domain::registry::invalid("IMAGE_IMPORT_NOT_RECORDED"))?;
    if stored != *body {
        return Err(crate::domain::registry::invalid(
            "IMAGE_REGISTRY_IDENTITY_CONFLICT",
        ));
    }
    Ok(stored)
}

#[cfg(test)]
mod catalogue_tests {
    use super::*;
    #[tokio::test]
    async fn package_archive_keeps_exact_history_and_orders_before_pagination() {
        let pool = SqlitePool::connect("sqlite::memory:").await.unwrap();
        sqlx::query("CREATE TABLE unified_releases(kind TEXT,id TEXT,revision TEXT,body TEXT)")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("CREATE TABLE audit_log(timestamp INTEGER,actor TEXT,action TEXT,resource_type TEXT,resource_id TEXT,details TEXT)").execute(&pool).await.unwrap();
        sqlx::query(include_str!(
            "../../migrations/0014_archived_package_releases.sql"
        ))
        .execute(&pool)
        .await
        .unwrap();
        for (id, version) in [
            ("a", "1.0.10"),
            ("a", "1.0.2"),
            ("a", "1.0.11"),
            ("b", "1.0.1"),
        ] {
            sqlx::query("INSERT INTO unified_releases VALUES('package',?,?,?)").bind(id).bind(version).bind(serde_json::json!({"id":id,"version":version,"entrypoints":{"environment":"x:Y"}}).to_string()).execute(&pool).await.unwrap();
        }
        let query = serde_json::json!({"role":"dataset","offset":0,"limit":1});
        let page = list_packages(&pool, &query).await.unwrap();
        assert_eq!(page[0]["version"], "1.0.2");
        assert_eq!(page[1]["version"], "1.0.10");
        let groups = package_catalog(&pool, &query).await.unwrap();
        assert_eq!(
            groups,
            vec![
                serde_json::json!({"id":"a","version_count":3}),
                serde_json::json!({"id":"b","version_count":1})
            ]
        );
        let request = serde_json::json!({"id":"a","version":"1.0.2","reason":"superseded"});
        archive_package(&pool, &request).await.unwrap();
        archive_package(&pool, &request).await.unwrap();
        assert_eq!(
            get(&pool, "package", "a", "1.0.2").await.unwrap()["version"],
            "1.0.2"
        );
        let selectable = list(&pool, "package", "a", 0, 1, None).await.unwrap();
        assert_eq!(selectable[0]["version"], "1.0.10");
        let tail = list(&pool, "package", "a", 1, 1, None).await.unwrap();
        assert_eq!(tail[0]["version"], "1.0.11");
        assert_eq!(
            package_catalog(&pool, &query).await.unwrap()[0]["version_count"],
            2
        );
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM audit_log")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(count, 1);
        assert!(
            archive_package(
                &pool,
                &serde_json::json!({"id":"a","version":"1.0.2","reason":"changed"})
            )
            .await
            .is_err()
        );
        assert!(
            archive_package(
                &pool,
                &serde_json::json!({"id":"missing","version":"1.0.1","reason":"none"})
            )
            .await
            .is_err()
        );
    }
    #[tokio::test]
    async fn package_directory_uses_declared_roles_and_literal_search() {
        let pool = SqlitePool::connect("sqlite::memory:").await.unwrap();
        sqlx::query("CREATE TABLE unified_releases(kind TEXT,id TEXT,revision TEXT,body TEXT)")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query(include_str!(
            "../../migrations/0014_archived_package_releases.sql"
        ))
        .execute(&pool)
        .await
        .unwrap();
        for (id, version, entries) in [
            ("misleading/tools", "1", serde_json::json!({"agent":"x:Y"})),
            ("misleading/tools", "2", serde_json::json!({"agent":"x:Y"})),
            (
                "data%literal",
                "1",
                serde_json::json!({"environment":"x:Y"}),
            ),
            ("other", "1", serde_json::json!({"tools":{"a":"x:Y"}})),
        ] {
            sqlx::query("INSERT INTO unified_releases VALUES('package',?,?,?)")
                .bind(id)
                .bind(version)
                .bind(
                    serde_json::json!({"id":id,"version":version,"entrypoints":entries})
                        .to_string(),
                )
                .execute(&pool)
                .await
                .unwrap();
        }
        let page = list_packages(
            &pool,
            &serde_json::json!({"role":"agent","search":"tools","offset":0,"limit":1}),
        )
        .await
        .unwrap();
        assert_eq!(page.len(), 2); // one look-ahead row, trimmed by Registry
        assert_eq!(page[0]["version"], "1");
        let tail = list_packages(
            &pool,
            &serde_json::json!({"role":"agent","offset":1,"limit":1}),
        )
        .await
        .unwrap();
        assert_eq!(tail.len(), 1);
        assert_eq!(tail[0]["version"], "2");
        let literal = list_packages(
            &pool,
            &serde_json::json!({"search":"%","offset":0,"limit":10}),
        )
        .await
        .unwrap();
        assert_eq!(literal.len(), 1);
        assert_eq!(literal[0]["id"], "data%literal");
        assert!(
            list_packages(
                &pool,
                &serde_json::json!({"search":"' OR 1=1 --","offset":0,"limit":10})
            )
            .await
            .unwrap()
            .is_empty()
        );
    }
}

// Existing data identities, not a second revision scheme. Publication is complete
// only when every declared immutable partition is present in the same snapshot.
pub async fn declare_publication(pool: &SqlitePool, declaration: &Value) -> Result<()> {
    let refs = declaration["partitions"].as_array().unwrap();
    let first = &refs[0];
    if refs
        .iter()
        .any(|r| r["id"] != first["id"] || r["revision"] != first["revision"])
    {
        return Err(invalid("PUBLICATION_IDENTITY_MISMATCH"));
    }
    let mut refs = refs.clone();
    refs.sort_by_key(|r| canonical(r).unwrap());
    let declaration =
        serde_json::json!({"dataset_package": declaration["dataset_package"], "partitions": refs});
    let encoded = canonical(&declaration)?;
    let id = first["id"].as_str().unwrap();
    let revision = first["revision"].as_str().unwrap();
    let mut tx = pool.begin().await?;
    // Acquire the SQLite write lock before comparing sibling records.
    sqlx::query("INSERT INTO data_publications VALUES(?,?,?) ON CONFLICT DO NOTHING")
        .bind(id)
        .bind(revision)
        .bind(&encoded)
        .execute(&mut *tx)
        .await?;
    let stored: String =
        sqlx::query_scalar("SELECT declaration FROM data_publications WHERE id=? AND revision=?")
            .bind(id)
            .bind(revision)
            .fetch_one(&mut *tx)
            .await?;
    if stored != encoded {
        return Err(HubError::Conflict("IMMUTABLE_PUBLICATION_CONFLICT".into()));
    }
    let siblings: Vec<String> = sqlx::query_scalar("SELECT body FROM unified_releases WHERE kind='data' AND id=? AND json_extract(body,'$.dataset.revision')=?")
        .bind(id).bind(revision).fetch_all(&mut *tx).await?;
    for body in siblings {
        let body: Value = serde_json::from_str(&body)?;
        if body["dataset_package"] != declaration["dataset_package"]
            || !refs.contains(&body["dataset"])
        {
            return Err(HubError::Conflict("PUBLICATION_PARTITION_CONFLICT".into()));
        }
    }
    tx.commit().await?;
    Ok(())
}

pub async fn catalog(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let rows = sqlx::query("SELECT id, COUNT(DISTINCT revision) AS versions FROM (
        SELECT id,json_extract(body,'$.dataset.revision') AS revision FROM unified_releases WHERE kind='data'
        UNION SELECT id,revision FROM data_publications
        ) publications WHERE NOT EXISTS (SELECT 1 FROM archived_data_publications a WHERE a.id=publications.id AND a.revision=publications.revision)
        AND instr(lower(id),lower(?))>0 AND (? IS NULL OR id=?)
        AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) allowed WHERE json_extract(allowed.value,'$.id')=publications.id AND json_extract(allowed.value,'$.version')=publications.revision))
        GROUP BY id ORDER BY id LIMIT ? OFFSET ?")
        .bind(query["search"].as_str().unwrap_or(""))
        .bind(query["id"].as_str()).bind(query["id"].as_str())
        .bind(scope_versions(query)).bind(scope_versions(query))
        .bind(query["limit"].as_i64().unwrap()+1).bind(query["offset"].as_i64().unwrap())
        .fetch_all(pool).await?;
    rows.into_iter().map(|r| Ok(serde_json::json!({"id":r.try_get::<String,_>("id")?, "version_count":r.try_get::<i64,_>("versions")?}))).collect()
}

pub async fn versions(pool: &SqlitePool, query: &Value) -> Result<Vec<Value>> {
    let id = query["id"]
        .as_str()
        .ok_or_else(|| invalid("DATASET_ID_REQUIRED"))?;
    let mut tx = pool.begin().await?;
    let revisions: Vec<String> = sqlx::query_scalar("SELECT revision FROM (
        SELECT json_extract(body,'$.dataset.revision') AS revision FROM unified_releases WHERE kind='data' AND id=?
        UNION SELECT revision FROM data_publications WHERE id=?
        ) publications WHERE NOT EXISTS (SELECT 1 FROM archived_data_publications a WHERE a.id=? AND a.revision=publications.revision)
        AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) allowed WHERE json_extract(allowed.value,'$.id')=? AND json_extract(allowed.value,'$.version')=publications.revision))
        ORDER BY revision LIMIT ? OFFSET ?")
        .bind(id).bind(id).bind(id).bind(scope_versions(query)).bind(scope_versions(query)).bind(id).bind(query["limit"].as_i64().unwrap()+1).bind(query["offset"].as_i64().unwrap())
        .fetch_all(&mut *tx).await?;
    let mut result = Vec::new();
    for revision in revisions {
        let declaration: Option<String> = sqlx::query_scalar(
            "SELECT declaration FROM data_publications WHERE id=? AND revision=?",
        )
        .bind(id)
        .bind(&revision)
        .fetch_optional(&mut *tx)
        .await?;
        let declaration = declaration
            .map(|s| serde_json::from_str::<Value>(&s))
            .transpose()?;
        let rows = sqlx::query("SELECT body,(SELECT COUNT(*) FROM unified_samples s WHERE s.id=r.id AND s.revision=r.revision) AS samples
            FROM unified_releases r WHERE kind='data' AND id=? AND json_extract(body,'$.dataset.revision')=?
            ORDER BY json_extract(body,'$.dataset.split'),json_extract(body,'$.dataset.subset')")
            .bind(id).bind(&revision).fetch_all(&mut *tx).await?;
        let mut package = declaration.as_ref().map(|d| d["dataset_package"].clone());
        let mut partitions = Vec::new();
        for row in rows {
            let body: Value = serde_json::from_str(row.try_get("body")?)?;
            if package
                .as_ref()
                .is_some_and(|p| *p != body["dataset_package"])
            {
                return Err(invalid("PUBLICATION_PACKAGE_CONFLICT"));
            }
            package = Some(body["dataset_package"].clone());
            partitions.push(serde_json::json!({"dataset":body["dataset"], "sample_count":row.try_get::<i64,_>("samples")?}));
        }
        let status = if let Some(d) = &declaration {
            if d["partitions"]
                .as_array()
                .unwrap()
                .iter()
                .all(|r| partitions.iter().any(|p| p["dataset"] == *r))
            {
                "complete"
            } else {
                "publishing"
            }
        } else {
            "legacy_unknown"
        };
        let mut version = serde_json::json!({"id":id,"revision":revision,"dataset_package":package,
            "publication_status":status,"partitions":partitions});
        if let Some(d) = declaration {
            version["expected_partitions"] =
                serde_json::json!(d["partitions"].as_array().unwrap().len());
        }
        result.push(version);
    }
    tx.commit().await?;
    Ok(result)
}

pub async fn require_complete(pool: &SqlitePool, dataset: &Value) -> Result<()> {
    let row = sqlx::query("SELECT d.declaration, (SELECT COUNT(*) FROM unified_releases r WHERE r.kind='data' AND r.id=d.id AND json_extract(r.body,'$.dataset.revision')=d.revision) AS published
        FROM data_publications d WHERE id=? AND revision=?")
        .bind(dataset["id"].as_str().unwrap()).bind(dataset["revision"].as_str().unwrap()).fetch_optional(pool).await?;
    if let Some(row) = row {
        let declaration: Value = serde_json::from_str(row.try_get("declaration")?)?;
        if row.try_get::<i64, _>("published")?
            != declaration["partitions"].as_array().unwrap().len() as i64
        {
            return Err(invalid("DATA_PUBLICATION_INCOMPLETE"));
        }
    }
    Ok(())
}

#[cfg(test)]
mod publication_tests {
    use super::*;
    use serde_json::json;
    fn partition(id: &str, split: &str, code: &str) -> Value {
        json!({"dataset":{"id":id,"revision":"fixed","split":split,"subset":""},
            "dataset_package":{"id":"datasets/shared","version":code,"digest":"sha256:test"}})
    }
    async fn store(pool: &SqlitePool, body: &Value) -> Result<()> {
        publish(
            pool,
            "data",
            body["dataset"]["id"].as_str().unwrap(),
            &crate::domain::registry::digest(&body["dataset"])?,
            body,
            &[],
        )
        .await
    }
    async fn pool() -> (tempfile::TempDir, SqlitePool) {
        let dir = tempfile::tempdir().unwrap();
        let pool = crate::infrastructure::db::connect(&crate::infrastructure::db::DbConfig {
            url: format!("sqlite://{}", dir.path().join("test.db").display()),
            max_connections: 4,
            create_if_missing: true,
        })
        .await
        .unwrap();
        (dir, pool)
    }
    #[tokio::test]
    async fn scope_filters_versions_counts_and_pages_before_returning_rows() {
        let (_dir, pool) = pool().await;
        for id in ["a", "b", "c"] {
            for revision in ["private", "public"] {
                let mut value = partition(id, "train", "1");
                value["dataset"]["revision"] = json!(revision);
                store(&pool, &value).await.unwrap();
            }
            for version in ["1.0.0", "2.0.0"] {
                let body = json!({"id":id,"version":version,"entrypoints":{"agent":"x:Y"}});
                publish(&pool,"package",id,version,&body,&[]).await.unwrap();
            }
        }
        let scope = json!({"versions":[{"id":"b","version":"public"}]});
        let q = json!({"offset":0,"limit":1,"scope":scope});
        assert_eq!(catalog(&pool,&q).await.unwrap(), vec![json!({"id":"b","version_count":1})]);
        assert_eq!(list_datasets(&pool,&q).await.unwrap().len(),1);
        let q = json!({"id":"b","offset":0,"limit":1,"scope":scope});
        assert_eq!(versions(&pool,&q).await.unwrap()[0]["revision"],"public");
        assert_eq!(list(&pool,"data","b",0,1,Some(&scope)).await.unwrap()[0]["dataset"]["revision"],"public");
        let scope = json!({"versions":[{"id":"b","version":"2.0.0"}]});
        let q = json!({"offset":0,"limit":1,"scope":scope});
        assert_eq!(package_catalog(&pool,&q).await.unwrap(),vec![json!({"id":"b","version_count":1})]);
        assert_eq!(list_packages(&pool,&q).await.unwrap()[0]["version"],"2.0.0");
        assert_eq!(list(&pool,"package","b",0,1,Some(&scope)).await.unwrap()[0]["version"],"2.0.0");
        assert!(list(&pool,"package","b",1,1,Some(&scope)).await.unwrap().is_empty());
        let empty = json!({"versions":[]});
        let q = json!({"id":"b","offset":0,"limit":1,"scope":empty});
        assert!(versions(&pool,&q).await.unwrap().is_empty());
        assert!(catalog(&pool,&q).await.unwrap().is_empty());
        assert!(list_datasets(&pool,&q).await.unwrap().is_empty());
        assert!(list_packages(&pool,&q).await.unwrap().is_empty());
        assert!(package_catalog(&pool,&q).await.unwrap().is_empty());
        assert!(list(&pool,"data","b",0,1,Some(&empty)).await.unwrap().is_empty());
    }
    #[tokio::test]
    async fn partial_publication_is_visible_but_not_runnable_and_retry_completes_it() {
        let (_dir, pool) = pool().await;
        let train = partition("data", "train", "1");
        let test = partition("data", "test", "1");
        let declaration = json!({"dataset_package":train["dataset_package"],"partitions":[train["dataset"],test["dataset"]]});
        declare_publication(&pool, &declaration).await.unwrap();
        let q = json!({"id":"data","offset":0,"limit":20});
        assert_eq!(catalog(&pool, &q).await.unwrap()[0]["version_count"], 1);
        assert_eq!(
            versions(&pool, &q).await.unwrap()[0]["publication_status"],
            "publishing"
        );
        store(&pool, &train).await.unwrap();
        assert!(
            require_complete(&pool, &train["dataset"])
                .await
                .unwrap_err()
                .to_string()
                .contains("DATA_PUBLICATION_INCOMPLETE")
        );
        assert!(list_datasets(&pool, &q).await.unwrap().is_empty());
        let reversed = json!({"dataset_package":train["dataset_package"],"partitions":[test["dataset"],train["dataset"]]});
        declare_publication(&pool, &reversed).await.unwrap();
        store(&pool, &train).await.unwrap();
        store(&pool, &test).await.unwrap();
        require_complete(&pool, &train["dataset"]).await.unwrap();
        let version = &versions(&pool, &q).await.unwrap()[0];
        assert_eq!(version["publication_status"], "complete");
        assert_eq!(version["expected_partitions"], 2);
        assert_eq!(list_datasets(&pool, &q).await.unwrap().len(), 2);
        let extra = partition("data", "dev", "1");
        assert!(
            store(&pool, &extra)
                .await
                .unwrap_err()
                .to_string()
                .contains("PUBLICATION_PARTITION_CONFLICT")
        );
        let changed =
            json!({"dataset_package":train["dataset_package"],"partitions":[train["dataset"]]});
        assert!(
            declare_publication(&pool, &changed)
                .await
                .unwrap_err()
                .to_string()
                .contains("IMMUTABLE_PUBLICATION_CONFLICT")
        );
        assert_eq!(
            versions(&pool, &q).await.unwrap()[0]["partitions"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }
    #[tokio::test]
    async fn legacy_grouping_preserves_data_ids_and_rejects_mixed_code_atomically() {
        let (_dir, pool) = pool().await;
        let a = partition("a", "train", "1");
        let b = partition("b", "test", "1");
        store(&pool, &a).await.unwrap();
        store(&pool, &b).await.unwrap();
        let q = json!({"offset":0,"limit":1});
        let rows = catalog(&pool, &q).await.unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["id"], "a");
        assert_eq!(rows[1]["id"], "b");
        assert_eq!(
            catalog(&pool, &json!({"offset":1,"limit":1}))
                .await
                .unwrap()[0]["id"],
            "b"
        );
        assert!(
            catalog(
                &pool,
                &json!({"offset":0,"limit":20,"search":"' OR 1=1 --"})
            )
            .await
            .unwrap()
            .is_empty()
        );
        let mixed = partition("a", "test", "2");
        assert!(
            store(&pool, &mixed)
                .await
                .unwrap_err()
                .to_string()
                .contains("PUBLICATION_PACKAGE_CONFLICT")
        );
        let q = json!({"id":"a","offset":0,"limit":20});
        let rows = versions(&pool, &q).await.unwrap();
        assert_eq!(rows[0]["publication_status"], "legacy_unknown");
        assert!(rows[0].get("expected_partitions").is_none());
        assert_eq!(rows[0]["partitions"].as_array().unwrap().len(), 1);
        require_complete(&pool, &a["dataset"]).await.unwrap();
        let invalid = json!({"dataset_package":a["dataset_package"],"partitions":[a["dataset"],b["dataset"]]});
        assert!(
            declare_publication(&pool, &invalid)
                .await
                .unwrap_err()
                .to_string()
                .contains("PUBLICATION_IDENTITY_MISMATCH")
        );
    }
    #[tokio::test]
    async fn archive_preserves_exact_reads_and_paginates_only_selectable_versions() {
        let (_dir, pool) = pool().await;
        let a = partition("a", "train", "1");
        let b = partition("a", "test", "1");
        let c = partition("b", "test", "1");
        store(&pool, &a).await.unwrap();
        store(&pool, &b).await.unwrap();
        store(&pool, &c).await.unwrap();
        declare_publication(&pool,&json!({"dataset_package":a["dataset_package"],"partitions":[a["dataset"],b["dataset"]]})).await.unwrap();
        let request = json!({"id":"a","revision":"fixed","reason":"superseded"});
        archive_publication(&pool, &request).await.unwrap();
        archive_publication(&pool, &request).await.unwrap();
        assert_eq!(
            catalog(&pool, &json!({"offset":0,"limit":1}))
                .await
                .unwrap(),
            vec![json!({"id":"b","version_count":1})]
        );
        assert!(
            catalog(&pool, &json!({"offset":1,"limit":1}))
                .await
                .unwrap()
                .is_empty()
        );
        let q = json!({"id":"a","offset":0,"limit":20});
        assert!(versions(&pool, &q).await.unwrap().is_empty());
        assert!(list_datasets(&pool, &q).await.unwrap().is_empty());
        assert!(list(&pool, "data", "a", 0, 20, None).await.unwrap().is_empty());
        assert_eq!(
            get(
                &pool,
                "data",
                "a",
                &crate::domain::registry::digest(&a["dataset"]).unwrap()
            )
            .await
            .unwrap(),
            a
        );
        require_complete(&pool, &a["dataset"]).await.unwrap();
        store(&pool, &a).await.unwrap();
        assert!(list_datasets(&pool, &q).await.unwrap().is_empty());
        let audit: i64 =
            sqlx::query_scalar("SELECT count(*) FROM audit_log WHERE action='ARCHIVE'")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(audit, 1);
        assert!(
            archive_publication(
                &pool,
                &json!({"id":"a","revision":"missing","reason":"superseded"})
            )
            .await
            .is_err()
        );
        assert!(
            archive_publication(
                &pool,
                &json!({"id":"a","revision":"fixed","reason":"changed"})
            )
            .await
            .unwrap_err()
            .to_string()
            .contains("ARCHIVE_REASON_CONFLICT")
        );
    }
    #[tokio::test]
    async fn archive_pending_declaration_cannot_return_to_selection_on_publish() {
        let (_dir, pool) = pool().await;
        let a = partition("pending", "test", "1");
        declare_publication(
            &pool,
            &json!({"dataset_package":a["dataset_package"],"partitions":[a["dataset"]]}),
        )
        .await
        .unwrap();
        archive_publication(
            &pool,
            &json!({"id":"pending","revision":"fixed","reason":"abandoned"}),
        )
        .await
        .unwrap();
        store(&pool, &a).await.unwrap();
        require_complete(&pool, &a["dataset"]).await.unwrap();
        assert!(
            catalog(&pool, &json!({"offset":0,"limit":20}))
                .await
                .unwrap()
                .is_empty()
        );
    }
    #[tokio::test]
    async fn concurrent_siblings_cannot_commit_different_code() {
        let (_dir, pool) = pool().await;
        let a = partition("same", "train", "1");
        let b = partition("same", "test", "2");
        let (a, b) = tokio::join!(store(&pool, &a), store(&pool, &b));
        assert_ne!(a.is_ok(), b.is_ok());
        let rows = versions(&pool, &json!({"id":"same","offset":0,"limit":20}))
            .await
            .unwrap();
        assert_eq!(rows[0]["partitions"].as_array().unwrap().len(), 1);
    }
}

/// Retire one complete data identity; never remove bytes used by historical jobs.
pub async fn archive_publication(pool: &SqlitePool, request: &Value) -> Result<()> {
    let id = request["id"].as_str().unwrap();
    let revision = request["revision"].as_str().unwrap();
    let reason = request["reason"].as_str().unwrap();
    let mut tx = pool.begin().await?;
    // Acquire the write lock before checking identity and inserting the audit row.
    let inserted = sqlx::query("INSERT INTO archived_data_publications SELECT ?,?,?,? WHERE EXISTS (
        SELECT 1 FROM unified_releases WHERE kind='data' AND id=? AND json_extract(body,'$.dataset.revision')=?
        UNION SELECT 1 FROM data_publications WHERE id=? AND revision=?) ON CONFLICT DO NOTHING")
        .bind(id).bind(revision).bind(reason).bind(crate::domain::models::now())
        .bind(id).bind(revision).bind(id).bind(revision).execute(&mut *tx).await?.rows_affected();
    let stored: Option<String> = sqlx::query_scalar(
        "SELECT reason FROM archived_data_publications WHERE id=? AND revision=?",
    )
    .bind(id)
    .bind(revision)
    .fetch_optional(&mut *tx)
    .await?;
    if stored
        .as_deref()
        .ok_or_else(|| HubError::not_found("data publication", id))?
        != reason
    {
        return Err(HubError::Conflict("ARCHIVE_REASON_CONFLICT".into()));
    }
    if inserted == 1 {
        sqlx::query("INSERT INTO audit_log(timestamp,actor,action,resource_type,resource_id,details) VALUES(?,NULL,'ARCHIVE','data',?,?)")
            .bind(crate::domain::models::now()).bind(id).bind(canonical(request)?).execute(&mut *tx).await?;
    }
    tx.commit().await?;
    Ok(())
}

pub async fn archive_package(pool: &SqlitePool, request: &Value) -> Result<()> {
    let id = request["id"].as_str().unwrap();
    let version = request["version"].as_str().unwrap();
    let reason = request["reason"].as_str().unwrap();
    let mut tx = pool.begin().await?;
    // Acquire the write lock before checking identity and inserting the audit row.
    let inserted = sqlx::query("INSERT INTO archived_package_releases SELECT ?,?,?,? WHERE EXISTS (
        SELECT 1 FROM unified_releases WHERE kind='package' AND id=? AND revision=?) ON CONFLICT DO NOTHING")
        .bind(id).bind(version).bind(reason).bind(crate::domain::models::now())
        .bind(id).bind(version).execute(&mut *tx).await?.rows_affected();
    let stored: Option<String> =
        sqlx::query_scalar("SELECT reason FROM archived_package_releases WHERE id=? AND version=?")
            .bind(id)
            .bind(version)
            .fetch_optional(&mut *tx)
            .await?;
    if stored
        .as_deref()
        .ok_or_else(|| HubError::not_found("package release", id))?
        != reason
    {
        return Err(HubError::Conflict("ARCHIVE_REASON_CONFLICT".into()));
    }
    if inserted == 1 {
        sqlx::query("INSERT INTO audit_log(timestamp,actor,action,resource_type,resource_id,details) VALUES(?,NULL,'ARCHIVE','package',?,?)")
            .bind(crate::domain::models::now()).bind(id).bind(canonical(request)?).execute(&mut *tx).await?;
    }
    tx.commit().await?;
    Ok(())
}
