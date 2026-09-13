use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::Arc;
use tonic::Request;
use tonic::Status;
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::catalog::ComponentMetadata;
use uenv_common::catalog::RuntimeKind;
use uenv_contracts::ContractSchema;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;
use uenv_server::application::episode_service::EpisodeApplication;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;
use uenv_server::interfaces::episode_grpc::EpisodeGrpc;
use uenv_server::interfaces::episode_grpc::PrincipalResolver;

struct TestIdentity;
impl PrincipalResolver for TestIdentity {
    fn resolve(&self, m: &tonic::metadata::MetadataMap) -> Result<String, Status> {
        match m.get("authorization").and_then(|v| v.to_str().ok()) {
            Some("Bearer test-alice") => Ok("alice".into()),
            Some("Bearer test-bob") => Ok("bob".into()),
            _ => Err(Status::unauthenticated("AUTHENTICATION_REQUIRED")),
        }
    }
}
fn request<T>(message: T, who: &str) -> Request<T> {
    let mut r = Request::new(message);
    r.metadata_mut().insert(
        "authorization",
        format!("Bearer test-{who}").parse().unwrap(),
    );
    r
}
fn fixture(name: &str) -> Value {
    serde_json::from_slice(
        &std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(format!(
            "../../tests/fixtures/contracts/episodes/gsm8k/{name}.json"
        )))
        .unwrap(),
    )
    .unwrap()
}
fn application(db: &Path) -> Arc<EpisodeApplication> {
    let p = fixture("execution_plan");
    let mut schema = ContractSchema::bundled();
    for f in std::fs::read_dir(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/contracts/packages/gsm8k/schemas"),
    )
    .unwrap()
    {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(f.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    let mut catalog = ComponentCatalog::default();
    for (component, roles, runtime_kind) in [
        (&p["dataset_package"], vec!["environment", "scorer"], None),
        (&p["agent"]["implementation"], vec!["agent"], None),
        (
            &p["backend"]["implementation"],
            vec!["backend"],
            Some(RuntimeKind::Process),
        ),
    ] {
        let config: BTreeMap<String, String> = roles
            .iter()
            .map(|role| {
                let v = match *role {
                    "environment" => &p["environment"],
                    "scorer" => &p["scoring"]["config"],
                    other => &p[other]["config"],
                };
                ((*role).into(), v["schema_ref"].as_str().unwrap().into())
            })
            .collect();
        catalog
            .insert(ComponentMetadata {
                component: component.clone(),
                roles: roles.into_iter().map(String::from).collect(),
                role_config_schemas: config,
                required_capabilities: BTreeSet::new(),
                task_schemas: [p["task"]["input"]["schema_ref"].as_str().unwrap().into()].into(),
                private_schemas: [p["private_data"]["schema_ref"].as_str().unwrap().into()].into(),
                native_profiles: ["example-only".into()].into(),
                tool: None,
                default_runtime: None,
                requires_internet_access: false,
                runtime_kind,
                supports_internet_access: false,
            })
            .unwrap();
    }
    Arc::new(
        EpisodeApplication::new(
            Arc::new(schema),
            catalog,
            vec![AgentToolProfile {
                agent: p["agent"]["implementation"].clone(),
                required_names: BTreeSet::new(),
            }],
            EpisodeRepository::open(db, 100).unwrap(),
            Arc::new(|_| panic!("process backend must not resolve an image")),
            db.with_extension("files"),
        )
        .unwrap(),
    )
}

#[tokio::test]
async fn grpc_batch_is_authenticated_idempotent_and_cancellation_is_durable() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("episodes.db");
    let app = application(&db);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let (stop, wait) = tokio::sync::oneshot::channel();
    let service = EpisodeGrpc::new(app.clone(), Arc::new(TestIdentity));
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(pb::episode_service_server::EpisodeServiceServer::new(
                service,
            ))
            .serve_with_incoming_shutdown(
                tokio_stream::wrappers::TcpListenerStream::new(listener),
                async {
                    let _ = wait.await;
                },
            )
            .await
            .unwrap()
    });
    let mut client =
        pb::episode_service_client::EpisodeServiceClient::connect(format!("http://{address}"))
            .await
            .unwrap();
    let batch = fixture("batch_request");
    let encoded: pb::BatchRequest = wire::from_json("BatchRequest", &batch, &app.schema).unwrap();
    assert_eq!(
        client
            .submit_batch(Request::new(encoded.clone()))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::Unauthenticated
    );
    let a = client
        .submit_batch(request(encoded.clone(), "alice"))
        .await
        .unwrap()
        .into_inner();
    let b = client
        .submit_batch(request(encoded, "alice"))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(a, b);
    let page = pb::RunListRequest {
        limit: Some(1),
        offset: Some(0),
    };
    assert_eq!(
        client
            .list_runs(Request::new(page))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::Unauthenticated
    );
    let first = client
        .list_runs(request(page, "alice"))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(first.runs.len(), 1);
    assert_eq!(
        first.runs[0].run_id.as_deref(),
        batch["run_spec"]["run_id"].as_str()
    );
    assert_eq!(first.next_offset, None);
    assert!(
        client
            .list_runs(request(page, "bob"))
            .await
            .unwrap()
            .into_inner()
            .runs
            .is_empty()
    );
    assert!(
        client
            .list_runs(request(
                pb::RunListRequest {
                    offset: Some(1),
                    ..page
                },
                "alice"
            ))
            .await
            .unwrap()
            .into_inner()
            .runs
            .is_empty()
    );
    assert_eq!(
        client
            .list_runs(request(
                pb::RunListRequest {
                    limit: Some(0),
                    ..page
                },
                "alice"
            ))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::InvalidArgument
    );
    let mut conflict = batch.clone();
    conflict["run_spec"]["limits"]["max_generations"] = json!(2);
    let conflict = wire::from_json("BatchRequest", &conflict, &app.schema).unwrap();
    assert_eq!(
        client
            .submit_batch(request(conflict, "alice"))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::InvalidArgument
    );
    let cancel = pb::CancelRequest {
        request_id: Some("cancel-1".into()),
        episode_id: Some(a.episode_ids[0].clone()),
        reason: Some("test".into()),
    };
    assert_eq!(
        client
            .cancel_episode(request(cancel.clone(), "bob"))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::PermissionDenied
    );
    for _ in 0..2 {
        assert_eq!(
            client
                .cancel_episode(request(cancel.clone(), "alice"))
                .await
                .unwrap()
                .into_inner()
                .accepted,
            Some(true)
        );
    }
    let query = pb::CursorRequest {
        run_id: Some(batch["run_spec"]["run_id"].as_str().unwrap().into()),
        limit: Some(10),
        ..Default::default()
    };
    let mut results = client
        .read_results(request(query, "alice"))
        .await
        .unwrap()
        .into_inner();
    let event = results.message().await.unwrap().unwrap();
    assert_eq!(
        event.result.unwrap().execution_status.as_deref(),
        Some("cancelled")
    );
    assert!(results.message().await.unwrap().is_none());
    stop.send(()).unwrap();
    server.await.unwrap();
    drop(client);
    drop(app);
    let reopened = application(&db);
    let rows = reopened
        .read_results(
            "alice",
            &json!({"run_id":batch["run_spec"]["run_id"],"limit":10}),
        )
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert!(reopened.read_results("alice",&json!({"run_id":batch["run_spec"]["run_id"],"after_sequence":rows[0]["sequence"],"limit":10})).unwrap().is_empty());
}
