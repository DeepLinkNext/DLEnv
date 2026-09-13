//! Actual unified HTTP router: health, authentication, upload ownership and token administration.
use serde_json::Value;
use serde_json::json;
use uenv_hub::build_unified_state;
use uenv_hub::config::Config;
use uenv_hub::interfaces::registry_http;

#[tokio::test]
async fn unified_auth_upload_and_admin_keep_the_existing_security_boundary() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = Config::default();
    config.database.url = "sqlite::memory:".into();
    config.database.max_connections = 1;
    config.packages.artifact_dir = directory.path().to_string_lossy().into();
    config.auth.bootstrap_admin_token = Some("test-unified-admin-secret".into());
    config.rate_limit.enabled = false;
    let state = build_unified_state(config).await.unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let origin = format!("http://{}", listener.local_addr().unwrap());
    let task = tokio::spawn(async move {
        axum::serve(listener, registry_http::router(state))
            .await
            .unwrap();
    });
    let client = reqwest::Client::new();
    assert_eq!(
        client
            .get(format!("{origin}/healthz"))
            .send()
            .await
            .unwrap()
            .status(),
        200
    );
    let unauth = client
        .post(format!("{origin}/api/v1/data/resolve"))
        .json(&json!({}))
        .send()
        .await
        .unwrap();
    assert_eq!(unauth.status(), 401);
    for old in ["/api/v1/envs", "/api/v1/episode-stacks"] {
        assert_eq!(
            client
                .get(format!("{origin}{old}"))
                .send()
                .await
                .unwrap()
                .status(),
            404
        );
    }
    let response = client.post(format!("{origin}/api/v1/admin/tokens"))
        .bearer_auth("test-unified-admin-secret")
        .json(&json!({"name":"reader","role":"reader","namespaces":["datasets"],"owner":null,"expires_at":null}))
        .send().await.unwrap();
    assert_eq!(response.status(), 201);
    let token: Value = response.json().await.unwrap();
    let hash = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    let denied = client
        .put(format!("{origin}/api/v1/files/{hash}"))
        .bearer_auth(token["token"].as_str().unwrap())
        .body("")
        .send()
        .await
        .unwrap();
    assert_eq!(denied.status(), 403);
    let uploaded = client
        .put(format!("{origin}/api/v1/files/{hash}"))
        .bearer_auth("test-unified-admin-secret")
        .body("")
        .send()
        .await
        .unwrap();
    assert_eq!(uploaded.status(), 200);
    let revoked = client
        .delete(format!("{origin}/api/v1/admin/tokens/{}", token["id"]))
        .bearer_auth("test-unified-admin-secret")
        .send()
        .await
        .unwrap();
    assert_eq!(revoked.status(), 204);
    assert_eq!(
        client
            .post(format!("{origin}/api/v1/data/resolve"))
            .bearer_auth(token["token"].as_str().unwrap())
            .json(&json!({}))
            .send()
            .await
            .unwrap()
            .status(),
        401
    );
    let audit: Value = client
        .get(format!("{origin}/api/v1/admin/audit-log"))
        .bearer_auth("test-unified-admin-secret")
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(audit.as_array().unwrap().len(), 2);
    task.abort();
}
