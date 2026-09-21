//! Real HTTP without credentials retains schema and file integrity checks.
use serde_json::{Value, json};
use uenv_hub::{build_unified_state, config::Config, interfaces::registry_http};
#[tokio::test]
async fn shared_http_validates_inputs_and_removes_token_management() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = Config::default();
    config.database.url = "sqlite::memory:".into();
    config.database.max_connections = 1;
    config.packages.artifact_dir = directory.path().to_string_lossy().into();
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
    assert_eq!(
        client
            .post(format!("{origin}/api/v1/data/resolve"))
            .json(&json!({}))
            .send()
            .await
            .unwrap()
            .status(),
        422
    );
    for old in [
        "/api/v1/admin/tokens",
        "/api/v1/admin/readers/reconcile",
        "/api/v1/admin/tokens/1",
    ] {
        assert_eq!(
            client
                .post(format!("{origin}{old}"))
                .json(&json!({}))
                .send()
                .await
                .unwrap()
                .status(),
            404
        );
    }
    let hash = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    assert_eq!(
        client
            .put(format!("{origin}/api/v1/files/{hash}"))
            .body("changed")
            .send()
            .await
            .unwrap()
            .status(),
        422
    );
    let uploaded = client
        .put(format!("{origin}/api/v1/files/{hash}"))
        .body("")
        .send()
        .await
        .unwrap();
    assert_eq!(uploaded.status(), 200);
    let reference: Value = uploaded.json().await.unwrap();
    assert_eq!(reference["digest"], hash);
    assert_eq!(reference["size_bytes"], 0);
    let audit: Value = client
        .get(format!("{origin}/api/v1/admin/audit-log"))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(audit, json!([]));
    task.abort();
}

#[tokio::test]
async fn trusted_proxy_clients_have_independent_limits() {
    use std::net::SocketAddr;
    for trust_proxy in [false, true] {
        let directory = tempfile::tempdir().unwrap();
        let mut config = Config::default();
        config.database.url = "sqlite::memory:".into();
        config.database.max_connections = 1;
        config.packages.artifact_dir = directory.path().to_string_lossy().into();
        config.rate_limit.requests_per_second = 1;
        config.rate_limit.burst = 1;
        if trust_proxy {
            config.rate_limit.trusted_proxies = vec!["127.0.0.1".parse().unwrap()];
        }
        let state = build_unified_state(config).await.unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let origin = format!("http://{}", listener.local_addr().unwrap());
        let task = tokio::spawn(async move {
            axum::serve(
                listener,
                registry_http::router(state).into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await
            .unwrap();
        });
        let client = reqwest::Client::new();
        for (ip, expected) in [
            ("192.0.2.1", 200),
            ("192.0.2.2", if trust_proxy { 200 } else { 429 }),
            ("192.0.2.1", 429),
        ] {
            let status = client
                .get(format!("{origin}/api/v1/admin/audit-log"))
                .header("X-Forwarded-For", ip)
                .send()
                .await
                .unwrap()
                .status();
            assert_eq!(status, expected, "trust_proxy={trust_proxy}, client={ip}");
        }
        task.abort();
        let _ = task.await;
    }
}
