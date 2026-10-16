//! SQLite connection pool, PRAGMA tuning, migrations and health checks.
//!
//! Connection settings:
//!   * `journal_mode = WAL`     — better read concurrency
//!   * `synchronous = FULL`   — acknowledged publications survive a power failure
//!   * `foreign_keys = ON`      — enforce referential integrity
//!   * pool max_connections = 16

use crate::domain::error::Result;
use sqlx::ConnectOptions;
use sqlx::SqlitePool;
use sqlx::migrate::{Migrate, MigrateError};
use sqlx::sqlite::SqliteConnectOptions;
use sqlx::sqlite::SqlitePoolOptions;
use sqlx::sqlite::SqliteSynchronous;
use std::str::FromStr;
use std::time::Duration;

// Only checksums of retired migrations are retained, never their executable SQL.
// SQLx uses SHA-384 of the exact UTF-8 file bytes. Versions 1-5 remain in an
// existing database's migration history and must still pass integrity checks.
const RETIRED_CHECKSUMS: [&str; 5] = [
    "773bb7499818af7f452ab46a1adf4201b4721fceb8e113db980cf58134e1db7b4019c032ca6ece81019d1a9f24be38ca",
    "c2064bb4703e3e22d9e1cc61f45d7d2cfe4e3b4e9a83d7658fd951b9f6aa76b8ea93e149241a2dc8aefc6814396f35ab",
    "734b66dffdcb6f925fc909ae879d36861bca31f1ab4c6274a4634838ec51cc1c4ff7d276c0f5b4ae34f56e934643e9d0",
    "0f1b0cdaffc26387a9fb794550709b5c84e8ce0058fa8ed6dac94a4a34e6a966c5901527b28e2ee37de55e936fda5f66",
    "dc12889d507f47a034683f0b7d1bb01a7037c6a5f8e2c3e68303795e5f08dca0ec5d7bbb83e66db72c28c2abd194127b",
];

async fn migrate(pool: &SqlitePool) -> std::result::Result<(), MigrateError> {
    let mut connection = pool.acquire().await?;
    connection.ensure_migrations_table().await?;
    if let Some(version) = connection.dirty_version().await? {
        return Err(MigrateError::Dirty(version));
    }
    let mut migrator = sqlx::migrate!("./migrations");
    for applied in connection.list_applied_migrations().await? {
        if (1..=5).contains(&applied.version) {
            if hex::encode(&applied.checksum) != RETIRED_CHECKSUMS[(applied.version - 1) as usize] {
                return Err(MigrateError::VersionMismatch(applied.version));
            }
        } else if !migrator.version_exists(applied.version) {
            return Err(MigrateError::VersionMissing(applied.version));
        }
    }
    // Missing sources have already been restricted to verified retired versions.
    // SQLx still validates every current migration checksum and applies it in a transaction.
    migrator.set_ignore_missing(true);
    migrator.run(&mut *connection).await
}

/// Options controlling pool construction.
#[derive(Debug, Clone)]
pub struct DbConfig {
    /// e.g. `sqlite://data/uenv-hub.db` or `sqlite::memory:`.
    pub url: String,
    pub max_connections: u32,
    pub create_if_missing: bool,
}

impl Default for DbConfig {
    fn default() -> Self {
        Self {
            url: "sqlite://uenv-hub.db".to_string(),
            max_connections: 16,
            create_if_missing: true,
        }
    }
}

/// Build a connection pool with the project's PRAGMA settings applied to every
/// connection, then run migrations.
pub async fn connect(cfg: &DbConfig) -> Result<SqlitePool> {
    let connect_options = SqliteConnectOptions::from_str(&cfg.url)?
        .create_if_missing(cfg.create_if_missing)
        .journal_mode(sqlx::sqlite::SqliteJournalMode::Wal)
        .synchronous(SqliteSynchronous::Full)
        .foreign_keys(true)
        .busy_timeout(Duration::from_secs(5))
        .log_statements(tracing::log::LevelFilter::Debug);

    let pool = SqlitePoolOptions::new()
        .max_connections(cfg.max_connections)
        .acquire_timeout(Duration::from_secs(10))
        .connect_with(connect_options)
        .await?;

    if let Err(error) = migrate(&pool).await {
        pool.close().await;
        return Err(sqlx::Error::from(error).into());
    }

    Ok(pool)
}

/// Lightweight liveness probe: `SELECT 1` round-trips to the DB.
pub async fn health_check(pool: &SqlitePool) -> Result<()> {
    sqlx::query("SELECT 1").execute(pool).await?;
    Ok(())
}

/// Run `VACUUM INTO` to produce a consistent backup file (L8).
pub async fn backup_to(pool: &SqlitePool, dest_path: &str) -> Result<()> {
    // VACUUM INTO requires the destination not to exist.
    let query = format!("VACUUM INTO '{}'", dest_path.replace('\'', "''"));
    sqlx::query(&query).execute(pool).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn in_memory_pool_migrates_and_is_healthy() {
        let cfg = DbConfig {
            url: "sqlite::memory:".into(),
            max_connections: 1,
            create_if_missing: true,
        };
        let pool = connect(&cfg).await.unwrap();
        health_check(&pool).await.unwrap();
    }

    async fn tables(pool: &SqlitePool) -> Vec<String> {
        sqlx::query_scalar("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name != '_sqlx_migrations' ORDER BY name")
            .fetch_all(pool).await.unwrap()
    }

    async fn empty_pool() -> SqlitePool {
        SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn split_migration_removes_only_combined_data_and_its_samples() {
        let pool = empty_pool().await;
        {
            let mut connection = pool.acquire().await.unwrap();
            connection.ensure_migrations_table().await.unwrap();
            for migration in sqlx::migrate!("./migrations")
                .iter()
                .filter(|m| m.version < 9)
            {
                connection.apply(migration).await.unwrap();
            }
        }
        for (revision, split) in [("old", "all"), ("current", "test")] {
            let body = serde_json::json!({"release_format":"dataset.v1",
                "dataset":{"id":"same","revision":revision,"split":split,"subset":""},
                "dataset_package":{"id":"code","version":revision}})
            .to_string();
            sqlx::query("INSERT INTO unified_releases VALUES('data','same',?,?)")
                .bind(revision)
                .bind(body)
                .execute(&pool)
                .await
                .unwrap();
            sqlx::query("INSERT INTO unified_samples VALUES('same',?,'one',0,'shared-blob',0,1)")
                .bind(revision)
                .execute(&pool)
                .await
                .unwrap();
        }
        sqlx::query("INSERT INTO unified_releases VALUES('package','code','old','{}')")
            .execute(&pool)
            .await
            .unwrap();
        migrate(&pool).await.unwrap();
        migrate(&pool).await.unwrap();
        let releases: Vec<(String, String)> =
            sqlx::query_as("SELECT kind,revision FROM unified_releases ORDER BY kind")
                .fetch_all(&pool)
                .await
                .unwrap();
        assert_eq!(
            releases,
            vec![
                ("data".into(), "current".into()),
                ("package".into(), "old".into())
            ]
        );
        let samples: Vec<String> = sqlx::query_scalar("SELECT revision FROM unified_samples")
            .fetch_all(&pool)
            .await
            .unwrap();
        assert_eq!(samples, vec!["current"]);
        let indexes: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM sqlite_master WHERE name='data_package_one_to_one'",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!(indexes, 0);
    }

    async fn record_retired(pool: &SqlitePool, count: usize) {
        let mut connection = pool.acquire().await.unwrap();
        connection.ensure_migrations_table().await.unwrap();
        for (index, checksum) in RETIRED_CHECKSUMS.iter().take(count).enumerate() {
            sqlx::query("INSERT INTO _sqlx_migrations(version, description, success, checksum, execution_time) VALUES(?, 'retired', true, ?, 0)")
                .bind(index as i64 + 1).bind(hex::decode(checksum).unwrap())
                .execute(&mut *connection).await.unwrap();
        }
    }

    #[tokio::test]
    async fn fresh_database_has_only_current_tables_and_reopens() {
        let directory = tempfile::tempdir().unwrap();
        let cfg = DbConfig {
            url: format!("sqlite://{}", directory.path().join("hub.db").display()),
            max_connections: 1,
            create_if_missing: true,
        };
        let pool = connect(&cfg).await.unwrap();
        assert_eq!(
            tables(&pool).await,
            [
                "archived_data_publications",
                "archived_package_releases",
                "audit_log",
                "data_publications",
                "hub_storage_identity",
                "image_storage",
                "unified_registry_images",
                "unified_releases",
                "unified_samples",
                "unified_uploads"
            ]
        );
        let versions: Vec<i64> =
            sqlx::query_scalar("SELECT version FROM _sqlx_migrations ORDER BY version")
                .fetch_all(&pool)
                .await
                .unwrap();
        assert_eq!(versions, [6, 7, 8, 9, 10, 11, 12, 13, 14, 15]);
        pool.close().await;
        let reopened = connect(&cfg).await.unwrap();
        health_check(&reopened).await.unwrap();
        reopened.close().await;
    }

    #[tokio::test]
    async fn upgrades_each_retired_version_and_preserves_current_rows() {
        for count in 1..=5 {
            let pool = empty_pool().await;
            // Set up current table shapes without recording migration 6. The old
            // table fixtures below exercise removal and foreign-key ordering.
            sqlx::raw_sql(include_str!("../../migrations/0006_current_schema.sql"))
                .execute(&pool)
                .await
                .unwrap();
            sqlx::raw_sql(r#"
                CREATE TABLE envs(id INTEGER PRIMARY KEY);
                CREATE TABLE env_versions(id INTEGER PRIMARY KEY, env_id INTEGER REFERENCES envs(id));
                CREATE TABLE env_images(id INTEGER PRIMARY KEY, version_id INTEGER REFERENCES env_versions(id));
                CREATE TABLE env_configs(id INTEGER PRIMARY KEY, version_id INTEGER REFERENCES env_versions(id));
                CREATE TABLE env_tags(env_id INTEGER REFERENCES envs(id));
                CREATE TABLE env_templates(id INTEGER PRIMARY KEY);
                CREATE TABLE env_packages(id INTEGER PRIMARY KEY);
                CREATE TABLE env_package_versions(id INTEGER PRIMARY KEY, package_db_id INTEGER REFERENCES env_packages(id));
                CREATE TABLE env_package_artifacts(version_id INTEGER REFERENCES env_package_versions(id));
                CREATE TABLE episode_stacks(id INTEGER PRIMARY KEY);
                CREATE TABLE episode_stack_versions(stack_db_id INTEGER REFERENCES episode_stacks(id));
                INSERT INTO envs VALUES(1);
                INSERT INTO env_versions VALUES(2,1);
                INSERT INTO env_images VALUES(3,2);
                INSERT INTO env_packages VALUES(1);
                INSERT INTO env_package_versions VALUES(2,1);
                INSERT INTO env_package_artifacts VALUES(2);
                INSERT INTO episode_stacks VALUES(1);
                INSERT INTO episode_stack_versions VALUES(1);
                INSERT INTO api_tokens(id, token_hash, token_prefix, name, role, created_at) VALUES(7,'hash','prefix','publisher','publisher',123);
                INSERT INTO audit_log(id, timestamp, action, resource_type, details) VALUES(9,123,'PUBLISH','package','{"kept":true}');
                INSERT INTO unified_uploads VALUES(7,'sha256:example',123);
                INSERT INTO unified_releases VALUES('package','datasets/test','v1','{"kept":true}');
                INSERT INTO unified_samples VALUES('datasets/test','r1','sample1',0,'sha256:example',0,123);
            "#).execute(&pool).await.unwrap();
            record_retired(&pool, count).await;
            let queries = [
                "SELECT details FROM audit_log WHERE id=9",
                "SELECT digest FROM unified_uploads WHERE digest='sha256:example'",
                "SELECT body FROM unified_releases WHERE id='datasets/test'",
                "SELECT blob FROM unified_samples WHERE sample_id='sample1'",
            ];
            let mut before = Vec::<String>::new();
            for query in queries {
                before.push(sqlx::query_scalar(query).fetch_one(&pool).await.unwrap());
            }
            migrate(&pool).await.unwrap();
            migrate(&pool).await.unwrap();
            assert_eq!(tables(&pool).await.len(), 10);
            for (query, expected) in queries.into_iter().zip(before) {
                let actual: String = sqlx::query_scalar(query).fetch_one(&pool).await.unwrap();
                assert_eq!(actual, expected);
            }
            let violations = sqlx::query("PRAGMA foreign_key_check")
                .fetch_all(&pool)
                .await
                .unwrap();
            assert!(violations.is_empty());
        }
    }

    #[tokio::test]
    async fn rejects_altered_retired_current_unknown_and_dirty_history() {
        for mode in ["retired", "current", "unknown", "dirty"] {
            let pool = empty_pool().await;
            record_retired(&pool, 5).await;
            match mode {
                "retired" => {
                    sqlx::query("UPDATE _sqlx_migrations SET checksum=x'00' WHERE version=3")
                        .execute(&pool)
                        .await
                        .unwrap();
                }
                "current" => {
                    migrate(&pool).await.unwrap();
                    sqlx::query("UPDATE _sqlx_migrations SET checksum=x'00' WHERE version=6")
                        .execute(&pool)
                        .await
                        .unwrap();
                }
                "unknown" => {
                    sqlx::query("UPDATE _sqlx_migrations SET version=999 WHERE version=5")
                        .execute(&pool)
                        .await
                        .unwrap();
                }
                _ => {
                    sqlx::query("UPDATE _sqlx_migrations SET success=false WHERE version=5")
                        .execute(&pool)
                        .await
                        .unwrap();
                }
            }
            let error = migrate(&pool).await.unwrap_err();
            match mode {
                "retired" => assert!(matches!(error, MigrateError::VersionMismatch(3))),
                "current" => assert!(matches!(error, MigrateError::VersionMismatch(6))),
                "unknown" => assert!(matches!(error, MigrateError::VersionMissing(999))),
                _ => assert!(matches!(error, MigrateError::Dirty(5))),
            }
            if mode != "current" {
                assert!(tables(&pool).await.is_empty());
            }
        }
    }

    #[tokio::test]
    async fn failed_cleanup_rolls_back_all_schema_changes() {
        let pool = empty_pool().await;
        record_retired(&pool, 5).await;
        sqlx::raw_sql("CREATE TABLE episode_stacks(id INTEGER); INSERT INTO episode_stacks VALUES(7); CREATE VIEW envs AS SELECT 1 AS id;")
            .execute(&pool).await.unwrap();
        assert!(migrate(&pool).await.is_err());
        assert_eq!(tables(&pool).await, ["episode_stacks"]);
        let value: i64 = sqlx::query_scalar("SELECT id FROM episode_stacks")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(value, 7);
        let count: i64 =
            sqlx::query_scalar("SELECT COUNT(*) FROM _sqlx_migrations WHERE version=6")
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(count, 0);
    }
}
