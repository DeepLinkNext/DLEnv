//! HTTP-level tests for the REST façade: authentication and ownership come
//! from the same service-credential/principal path as gRPC, and lifecycle
//! calls land on the same application services. State reads cover queued and
//! dispatched attempts before and after Worker reports, on both REST and gRPC.

use serde_json::{Value, json};
use std::sync::Arc;
use uenv_contracts::ContractSchema;
use uenv_server::application::episode_service::EpisodeApplication;
use uenv_server::config::{RestDefaults, RestSettings};
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository;

#[path = "support/instance_forwarding.rs"]
mod instance_forwarding;

const OWNER_TOKEN: &str = "owner-token-0123456789-abcdefghijklmnop";
const OTHER_TOKEN: &str = "other-token-0123456789-abcdefghijklmnop";

struct Harness {
    base: String,
    application: Arc<EpisodeApplication>,
    _temp: tempfile::TempDir,
}

async fn harness() -> Harness {
    let temp = tempfile::tempdir().unwrap();
    // Service credentials: two episode-scope principals. File mode must be
    // owner-only or the shared loader rejects it.
    let credentials = temp.path().join("credentials.json");
    std::fs::write(
        &credentials,
        json!({
            "incoming": [
                {"token": OWNER_TOKEN, "scopes": ["server.episode"], "principal_id": "owner-a"},
                {"token": OTHER_TOKEN, "scopes": ["server.episode"], "principal_id": "other-b"}
            ],
            "outgoing": {}
        })
        .to_string(),
    )
    .unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&credentials, std::fs::Permissions::from_mode(0o600)).unwrap();
    }
    // SAFETY: this test binary owns the process environment.
    unsafe { std::env::set_var("UENV_SERVICE_AUTH_FILE", &credentials) };

    let repository =
        SqliteEpisodeRepository::open_with_instance_capacity(&temp.path().join("server.db"), 16, 4)
            .unwrap();
    let application = Arc::new(
        EpisodeApplication::new(
            Arc::new(ContractSchema::bundled()),
            Default::default(),
            Default::default(),
            vec![],
            repository,
            temp.path().join("files"),
        )
        .unwrap(),
    );
    let settings = RestSettings {
        listen: "127.0.0.1:0".parse().unwrap(),
        tls: false,
        public_base_url: Some("http://rest.test".to_owned()),
        defaults: RestDefaults {
            project: Some("demo-project".to_owned()),
            credential_ref: Some("demo-credential".to_owned()),
            network_policy: Some("restricted".to_owned()),
            resources: uenv_server::config::RestInstanceResources {
                cpu_cores: Some(1),
                memory_bytes: Some(1073741824),
                process_limit: Some(64),
                disk_bytes: Some(1073741824),
            },
            ..Default::default()
        },
        instance_image_map: None,
    };
    let router = uenv_server::interfaces::rest_facade::router(application.clone(), &settings, true);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, router).await.unwrap();
    });
    Harness {
        base: format!("http://{address}"),
        application,
        _temp: temp,
    }
}

fn client() -> reqwest::Client {
    reqwest::Client::new()
}

async fn body(response: reqwest::Response) -> Value {
    response.json().await.unwrap()
}

#[tokio::test]
async fn rest_facade_enforces_auth_ownership_and_pending_semantics() {
    let harness = harness().await;
    let http = client();
    let create = json!({
        "env": "img:1", "user": "alice", "cluster_name": "dbox", "ttl_seconds": 600
    });

    // Missing and invalid credentials are rejected before any state change.
    let response = http
        .post(format!("{}/envs", harness.base))
        .json(&create)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 401);
    let response = http
        .post(format!("{}/envs", harness.base))
        .header("authorization", "Bearer wrong-token-0123456789-abcdefgh")
        .json(&create)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 401);

    // Gateway-shaped create: env_id is the full episode_id, defaults applied.
    let response = http
        .post(format!("{}/envs", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&create)
        .send()
        .await
        .unwrap();
    let status = response.status();
    let created = body(response).await;
    assert_eq!(status, 200, "create failed: {created}");
    let env = &created["env"];
    let env_id = env["env_id"].as_str().unwrap().to_owned();
    assert_eq!(env_id.len(), 36, "env_id must be the untruncated episode_id");
    assert_eq!(env["uenv_episode_id"], env_id);
    assert_eq!(env["status"], "pending");
    assert_eq!(env["image"], "img:1");
    assert_eq!(env["project"], "demo-project");
    assert_eq!(
        env["url"],
        // TEMPORARY(2026-11-02): userinfo carries env_id for root `/health` aliases.
        format!("http://{env_id}@rest.test/instances/{env_id}/")
    );
    assert_eq!(env["host"], "rest.test");
    assert!(env["created_at"].as_f64().unwrap() > 0.0);
    assert_eq!(
        env["expires_at"].as_f64().unwrap() - env["created_at"].as_f64().unwrap(),
        600.0
    );

    // Owner reads pending state; another principal is denied; unknown is 404.
    let response = http
        .get(format!("{}/envs/{env_id}", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    // GET matches create / ubox provider: `{ok, env}` with status under env.
    let got = body(response).await;
    assert_eq!(got["ok"], true);
    assert_eq!(got["env"]["status"], "pending");
    assert_eq!(got["env"]["env_id"], env_id);
    let response = http
        .get(format!("{}/envs/{env_id}", harness.base))
        .bearer_auth(OTHER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 403);
    assert_eq!(body(response).await["message"], "RUN_ACCESS_DENIED");
    let missing = uuid::Uuid::new_v4();
    let response = http
        .get(format!("{}/envs/{missing}", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 404);
    assert_eq!(body(response).await["message"], "EPISODE_NOT_FOUND");

    // Payload validation precedes interaction; pending instances refuse work.
    let response = http
        .post(format!("{}/instances/{env_id}/exec", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 422);
    let response = http
        .post(format!("{}/instances/{env_id}/exec", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({"command": "echo hi"}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 409);
    assert_eq!(
        body(response).await["message"],
        "INSTANCE_NOT_READY:pending"
    );
    let response = http
        .post(format!("{}/instances/{env_id}/upload", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({"target_path": "/tmp/x"}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 422);
    let response = http
        .get(format!(
            "{}/instances/{env_id}/operations/op-1",
            harness.base
        ))
        .bearer_auth(OWNER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 404);

    // Create validation errors keep the shell's 422 vocabulary.
    let response = http
        .post(format!("{}/envs", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({"user": "a", "cluster_name": "dbox", "ttl_seconds": 60}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 422);
    assert_eq!(body(response).await["message"], "env is required");

    // Native RunSpec shape is accepted unchanged; non-instance runs are not.
    let response = http
        .post(format!("{}/envs", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({
            "run_spec": {
                "schema_version": "vnext.3",
                "run_id": uuid::Uuid::new_v4().to_string(),
                "purpose": "trajectory_collection",
                "execution_kind": "instance_interaction",
                "instance": {
                    "image": "img:2", "cluster_name": "pbox", "ttl_seconds": 120,
                    "user": "bob", "project": "p", "credential_ref": "c",
                    "network_policy": "restricted", "session_timeout_ms": 120000,
                    "resources": {"cpu_cores": 1, "memory_bytes": 1073741824, "process_limit": 64, "disk_bytes": 1073741824}
                },
                "limits": {"total_timeout_ms": 120000, "finalize_reserve_ms": 30000},
                "retry": {"max_attempts": 1, "initial_backoff_ms": 500, "max_backoff_ms": 5000},
                "trajectory_retention_days": 7
            }
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    let response = http
        .post(format!("{}/envs", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .json(&json!({"run_spec": {"execution_kind": "agent_episode"}}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 422);

    // Deleting a queued instance records cancellation; other principals
    // cannot delete it at all.
    let response = http
        .delete(format!("{}/envs/{env_id}", harness.base))
        .bearer_auth(OTHER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 403);
    let response = http
        .delete(format!("{}/envs/{env_id}", harness.base))
        .bearer_auth(OWNER_TOKEN)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(body(response).await["deleted"], true);
    dispatched_state_uses_reports_on_both_transports(&harness).await;
    instance_forwarding::verify(&harness).await;
}

#[test]
fn instance_submit_skips_model_and_dataset_resolution() {
    // Regression: with deployment metadata configured, submitting an
    // instance-interaction batch used to fail on the missing model endpoint
    // and the missing per-episode dataset reference, neither of which an
    // instance run carries. This goes through submit_as directly because it
    // guards the shared gRPC submission path, not only the REST façade.
    let temp = tempfile::tempdir().unwrap();
    let repository =
        SqliteEpisodeRepository::open_with_instance_capacity(&temp.path().join("server.db"), 16, 4)
            .unwrap();
    let metadata: uenv_common::catalog_loader::MetadataSource = serde_json::from_value(json!({
        "python": "/usr/bin/python3",
        "hub": {"endpoint": "http://127.0.0.1:1", "cache": temp.path().join("metadata")}
    }))
    .unwrap();
    let application = EpisodeApplication::new(
        Arc::new(ContractSchema::bundled()),
        Default::default(),
        Default::default(),
        vec![],
        repository,
        temp.path().join("files"),
    )
    .unwrap()
    .with_metadata(metadata);
    let run_id = uuid::Uuid::new_v4().to_string();
    let batch_id = uuid::Uuid::new_v4().to_string();
    let episode_id = uuid::Uuid::new_v4().to_string();
    let batch = json!({
        "run_spec": {
            "schema_version": "vnext.3",
            "run_id": run_id,
            "purpose": "trajectory_collection",
            "execution_kind": "instance_interaction",
            "instance": {
                "image": "img:1", "cluster_name": "dbox", "ttl_seconds": 600,
                "user": "alice", "project": "p", "credential_ref": "c",
                "network_policy": "restricted", "session_timeout_ms": 600000,
                "resources": {"cpu_cores": 1, "memory_bytes": 1073741824, "process_limit": 64, "disk_bytes": 1073741824}
            },
            "limits": {"total_timeout_ms": 600000, "finalize_reserve_ms": 30000},
            "retry": {"max_attempts": 1, "initial_backoff_ms": 500, "max_backoff_ms": 5000},
            "trajectory_retention_days": 7
        },
        "batch_id": batch_id,
        "episodes": [{
            "request_id": uuid::Uuid::new_v4().to_string(),
            "episode_id": episode_id,
            "batch_id": batch_id,
            "sample_index": 0,
            "seed": 0
        }]
    });
    let receipt = application
        .submit_as(&batch, 1_000, "owner-a")
        .expect("instance submission must not resolve model or datasets");
    assert_eq!(receipt["episode_ids"], json!([episode_id]));
    // Exercise the sealed plan at the metadata-enabled dispatch boundary too.
    // Instances carry no package-owned schemas; neither dispatch nor abort may
    // try to resolve the absent Agent, Backend or Dataset identities.
    let db = rusqlite::Connection::open(temp.path().join("server.db")).unwrap();
    let raw: String = db.query_row("SELECT plan FROM episodes WHERE episode_id=?", [&episode_id], |row| row.get(0)).unwrap();
    let plan: Value = serde_json::from_str(&raw).unwrap();
    for (cancelled, pause) in [(false, false), (true, false), (false, true)] {
        let dispatch_schema = application.dispatch_schema(&[(json!({"plan":plan}), cancelled, pause)])
            .expect("instance dispatch/cleanup must use the platform contract without Hub metadata");
        dispatch_schema.validate("ExecutionPlan", &plan).unwrap();
        let mut invalid = plan.clone();
        invalid["instance"].as_object_mut().unwrap().remove("image");
        assert!(dispatch_schema.validate("ExecutionPlan", &invalid).is_err());
    }
    let agent: Value = serde_json::from_slice(&std::fs::read(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/contracts/episodes/gsm8k/execution_plan.json")
    ).unwrap()).unwrap();
    assert!(application.dispatch_schema(&[(json!({"plan":agent}), false, false)]).is_err(),
        "agent episodes must still resolve their package metadata");
    // Only the submitting principal owns the instance afterwards.
    application
        .authorize_episode_owner(&episode_id, "owner-a")
        .unwrap();
    assert!(application
        .authorize_episode_owner(&episode_id, "other-b")
        .is_err());
}

#[test]
fn rest_settings_parse_and_validate() {
    let yaml = "listen: '127.0.0.1:19100'\ndatabase: /tmp/server.db\nfiles: /tmp/files\nmetadata: {python: /usr/bin/python3, hub: {endpoint: http://127.0.0.1:19120, cache: /tmp/metadata}}\nepoch: 1\nqueue_capacity: 100\ntls: null\nrest:\n  listen: '127.0.0.1:19101'\n  defaults:\n    project: demo\n";
    let config: uenv_server::config::DeploymentSettings = serde_yaml::from_str(yaml).unwrap();
    config.validate_unified().unwrap();
    let rest = config.rest.unwrap();
    assert_eq!(rest.defaults.project.as_deref(), Some("demo"));
    assert!(!rest.tls);

    let bad_tls = yaml.replace("tls: null", "tls: null\n").replace(
        "  listen: '127.0.0.1:19101'\n",
        "  listen: '127.0.0.1:19101'\n  tls: true\n",
    );
    let config: uenv_server::config::DeploymentSettings =
        serde_yaml::from_str(&bad_tls).unwrap();
    assert!(config.validate_unified().is_err());

    let clash = yaml.replace("'127.0.0.1:19101'", "'127.0.0.1:19100'");
    let config: uenv_server::config::DeploymentSettings =
        serde_yaml::from_str(&clash).unwrap();
    assert!(config.validate_unified().is_err());
}

async fn dispatched_state_uses_reports_on_both_transports(harness: &Harness) {
    use uenv_common::ports::{Clock, SystemClock};
    use uenv_contracts::{protocol as pb, wire};
    use uenv_server::interfaces::episode_grpc::EpisodeGrpc;
    let http = client();
    let created = body(http.post(format!("{}/envs", harness.base)).bearer_auth(OWNER_TOKEN)
        .json(&json!({"env":"img:1","user":"alice","cluster_name":"dbox","ttl_seconds":600}))
        .send().await.unwrap()).await;
    let episode = created["env"]["env_id"].as_str().unwrap();
    // No Worker listens here: a startup read must not race its private RPC.
    let worker = json!({"worker_id":"state-worker","endpoint":"http://127.0.0.1:1","capacity":2,
        "capabilities":["local_instance.v1"],"datasets":[],"components":[],
        "resource_capacity":{"cpu_cores":2,"memory_bytes":2147483648u64,"disk_bytes":2147483648u64,"process_limit":128}});
    let now = SystemClock.unix_time_ms();
    use uenv_server::domain::ports::EpisodeRepository as _;
    use uenv_server::domain::placement_policy::PlacementStrategy;
    let mut repository = SqliteEpisodeRepository::open_with_instance_capacity(&harness._temp.path().join("server.db"), 16, 4).unwrap();
    repository.register_worker(&worker).unwrap();
    repository.heartbeat_worker(&json!({"worker_id":"state-worker","available_slots":2,"active_leases":[],"draining":false,"preparation_ready":true,"timestamp_ms":now}), now).unwrap();
    repository.reserve_waiting(PlacementStrategy::LeastLoaded, false, true, 0.15, 1, now, 600000).unwrap();
    let dispatch = repository.assigned("state-worker").unwrap().into_iter()
        .map(|entry| entry.0).find(|entry| entry["plan"]["episode_id"] == episode).unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let service = EpisodeGrpc::new(harness.application.clone());
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder().add_service(service.into_service())
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener)).await.unwrap();
    });
    let mut grpc = pb::episode_service_client::EpisodeServiceClient::connect(format!("http://{address}")).await.unwrap();
    let query = |token: &str, id: &str| {
        let mut request = tonic::Request::new(pb::InstanceQuery {episode_id:Some(id.into())});
        request.metadata_mut().insert("authorization", format!("Bearer {token}").parse().unwrap());
        request
    };
    for (index, state) in ["pending", "ready", "error", "closed"].into_iter().enumerate() {
        if index > 0 {
            let mut report = json!({"episode_id":episode,"attempt_id":1,"lease":dispatch["lease"],"state":state,"updated_at_ms":now+index as u64});
            if state == "error" { report["error"] = json!("OPEN_FAILED"); }
            assert!(harness.application.report_instance_state("wrong-worker", &report, now+index as u64).is_err());
            harness.application.report_instance_state("state-worker", &report, now+index as u64).unwrap();
        }
        let value = wire::to_json("InstanceState", &grpc.get_instance_state(query(OWNER_TOKEN, episode)).await.unwrap().into_inner(), &harness.application.schema).unwrap();
        assert_eq!(value["state"], state);
        assert_eq!(value["episode_id"], episode);
        if state == "error" { assert_eq!(value["error"], "OPEN_FAILED"); }
        let response = http.get(format!("{}/envs/{episode}", harness.base)).bearer_auth(OWNER_TOKEN).send().await.unwrap();
        assert_eq!(response.status(), 200);
        let body = body(response).await;
        assert_eq!(body["env"]["uenv_state"]["state"], state);
        assert_eq!(body["env"]["status"], if state == "closed" { "deleted" } else { state });
        assert_eq!(grpc.get_instance_state(query(OTHER_TOKEN, episode)).await.unwrap_err().code(), tonic::Code::PermissionDenied);
    }
    assert!(grpc.get_instance_state(query(OWNER_TOKEN, "missing-episode")).await.is_err());
    server.abort();
}
