//! Authentication and audit integration tests using the real SQLite migrations.
use uenv_contracts::hub_http::Role;
use uenv_hub::SqliteStore;
use uenv_hub::domain::models::NewAuditEntry;
use uenv_hub::domain::models::NewToken;
use uenv_hub::infrastructure::db::DbConfig;
use uenv_hub::infrastructure::db::connect;
async fn store() -> SqliteStore {
    let cfg = DbConfig {
        url: "sqlite::memory:".into(),
        max_connections: 1,
        create_if_missing: true,
    };
    SqliteStore::new(connect(&cfg).await.unwrap())
}

#[tokio::test]
async fn token_lifecycle() {
    let s = store().await;
    let created = s
        .create_token(NewToken {
            name: "ci".into(),
            owner: Some("alice".into()),
            role: Role::Publisher,
            namespaces: vec!["default".into()],
            expires_at: None,
        })
        .await
        .unwrap();

    let principal = s.authenticate(&created.token).await.unwrap();
    assert!(principal.is_some());
    let principal = principal.unwrap();
    assert_eq!(principal.role, Role::Publisher);

    s.revoke_token(created.id).await.unwrap();
    assert!(s.authenticate(&created.token).await.unwrap().is_none());
}

#[tokio::test]
async fn audit_history_is_persistent_and_paginated() {
    let s = store().await;
    for name in ["first", "second"] {
        s.record_audit(NewAuditEntry {
            actor: Some(name.into()),
            action: "PUBLISH".into(),
            resource_type: "package".into(),
            ..Default::default()
        })
        .await
        .unwrap();
    }
    let first = s.query_audit(1, 1).await.unwrap();
    let second = s.query_audit(2, 1).await.unwrap();
    assert_eq!(first[0].actor.as_deref(), Some("second"));
    assert_eq!(second[0].actor.as_deref(), Some("first"));
}
