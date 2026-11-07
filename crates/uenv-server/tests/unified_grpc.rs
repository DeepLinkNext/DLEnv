use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::Arc;
use tonic::Request;
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::catalog::ComponentMetadata;
use uenv_contracts::ContractSchema;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;
use uenv_server::application::episode_service::EpisodeApplication;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;
use uenv_server::interfaces::episode_grpc::EpisodeGrpc;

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
    for (component, roles) in [
        (&p["dataset_package"], vec!["environment", "scorer"]),
        (&p["agent"]["implementation"], vec!["agent"]),
        (&p["backend"]["implementation"], vec!["backend"]),
    ] {
        let config: BTreeMap<String, String> = roles
            .iter()
            .filter(|role| matches!(**role, "agent" | "tool"))
            .map(|role| {
                let v = match *role {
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

                tool: None,

                requires_internet_access: false,

                requires_scoring_internet_access: false,
                supports_internet_access: false,
                resource_prior: None,
            })
            .unwrap();
    }
    let mut datasets = uenv_common::dataset_catalog::DatasetCatalog::default();
    datasets
        .insert(
            serde_json::from_value(fixture("dataset_release")).unwrap(),
            &schema,
        )
        .unwrap();
    Arc::new(
        EpisodeApplication::new(
            Arc::new(schema),
            catalog,
            datasets,
            vec![AgentToolProfile {
                agent: p["agent"]["implementation"].clone(),
                required_names: BTreeSet::new(),
            }],
            EpisodeRepository::open(db, 100).unwrap(),
            db.with_extension("files"),
        )
        .unwrap(),
    )
}

#[tokio::test]
async fn input_reuse_keeps_upload_integrity_and_input_provenance() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("input.db");
    let app = application(&db);
    let mut files = LocalFileStore::open(&db.with_extension("files")).unwrap();
    let bytes = vec![b'x'; 2 * 1024 * 1024];
    let reference = files.put_bytes(&bytes, "application/octet-stream").unwrap();
    let artifact: pb::ArtifactRef =
        wire::from_json("ArtifactRef", &reference, &app.schema).unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let service = EpisodeGrpc::new(app);
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(service.into_service())
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let mut client =
        pb::episode_service_client::EpisodeServiceClient::connect(format!("http://{address}"))
            .await
            .unwrap();
    let header = |check| pb::InputFileChunk {
        artifact_ref: Some(artifact.clone()),
        data: None,
        check_existing: check,
    };
    let data = |value| pb::InputFileChunk {
        artifact_ref: None,
        data: Some(value),
        check_existing: None,
    };
    // A stored result/unregistered object is not an uploaded input.
    let missing = client
        .upload_input_file(tokio_stream::iter(vec![header(Some(true))]))
        .await
        .unwrap_err();
    assert_eq!(missing.code(), tonic::Code::NotFound);
    assert_eq!(missing.message(), "INPUT_FILE_NOT_FOUND");
    let incomplete = client
        .upload_input_file(tokio_stream::iter(vec![header(None)]))
        .await
        .unwrap_err();
    assert_eq!(incomplete.message(), "ARTIFACT_INTEGRITY_MISMATCH");
    let mut upload = vec![header(None)];
    upload.extend(bytes.chunks(256 * 1024).map(|part| data(part.to_vec())));
    let mut client_a = client.clone();
    let mut client_b = client.clone();
    let (a, b) = tokio::join!(
        client_a.upload_input_file(tokio_stream::iter(upload.clone())),
        client_b.upload_input_file(tokio_stream::iter(upload.clone())),
    );
    assert_eq!(a.unwrap().into_inner(), artifact);
    assert_eq!(b.unwrap().into_inner(), artifact);
    assert_eq!(
        client
            .upload_input_file(tokio_stream::iter(vec![header(Some(true))]))
            .await
            .unwrap()
            .into_inner(),
        artifact
    );
    let malformed = client
        .upload_input_file(tokio_stream::iter(vec![header(Some(true)), data(vec![1])]))
        .await
        .unwrap_err();
    assert_eq!(malformed.code(), tonic::Code::InvalidArgument);
    // A normal upload still checks all bytes even if the object already exists.
    let malformed = client
        .upload_input_file(tokio_stream::iter(vec![header(None), data(vec![1])]))
        .await
        .unwrap_err();
    assert_eq!(malformed.message(), "ARTIFACT_INTEGRITY_MISMATCH");
    let digest = reference["digest"]
        .as_str()
        .unwrap()
        .strip_prefix("sha256:")
        .unwrap();
    let object = db
        .with_extension("files")
        .join("objects")
        .join(&digest[..2])
        .join(digest);
    std::fs::remove_file(&object).unwrap();
    assert_eq!(
        client
            .upload_input_file(tokio_stream::iter(vec![header(Some(true))]))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::NotFound
    );
    assert_eq!(
        client
            .upload_input_file(tokio_stream::iter(upload))
            .await
            .unwrap()
            .into_inner(),
        artifact
    );
    std::fs::write(&object, b"corrupted").unwrap();
    let corrupt = client
        .upload_input_file(tokio_stream::iter(vec![header(Some(true))]))
        .await
        .unwrap_err();
    assert_eq!(corrupt.message(), "INPUT_FILE_INTEGRITY_MISMATCH");
    server.abort();
}

#[tokio::test]
async fn grpc_without_credentials_is_idempotent_and_cancellation_is_durable() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("episodes.db");
    let app = application(&db);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let (stop, wait) = tokio::sync::oneshot::channel();
    let service = EpisodeGrpc::new(app.clone());
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(service.into_service())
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
    let a = client
        .submit_batch(Request::new(encoded.clone()))
        .await
        .unwrap()
        .into_inner();
    let b = client
        .submit_batch(Request::new(encoded))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(a, b);
    let page = pb::RunListRequest {
        limit: Some(1),
        offset: Some(0),
    };
    let first = client
        .list_runs(Request::new(page))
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
            .list_runs(Request::new(pb::RunListRequest {
                offset: Some(1),
                ..page
            }))
            .await
            .unwrap()
            .into_inner()
            .runs
            .is_empty()
    );
    assert_eq!(
        client
            .list_runs(Request::new(pb::RunListRequest {
                limit: Some(0),
                ..page
            }))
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
            .submit_batch(Request::new(conflict))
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
    for _ in 0..2 {
        assert_eq!(
            client
                .cancel_episode(Request::new(cancel.clone()))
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
        .read_results(Request::new(query))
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
        .read_results(&json!({"run_id":batch["run_spec"]["run_id"],"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert!(reopened.read_results(&json!({"run_id":batch["run_spec"]["run_id"],"after_sequence":rows[0]["sequence"],"limit":10})).unwrap().is_empty());
}

#[tokio::test]
async fn attempt_files_require_exact_lease_and_complete_bytes_before_result_ack() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    use uenv_server::application::control_plane::ControlPlane;
    use uenv_server::domain::placement_policy::PlacementStrategy;
    use uenv_server::interfaces::control_grpc::ControlGrpc;
    let dir = tempfile::tempdir().unwrap();
    let app = application(&dir.path().join("server.db"));
    let batch = fixture("batch_request");
    app.submit(&batch, 1000).unwrap();
    let plan = fixture("execution_plan");
    let worker = json!({"worker_id":"worker-a","endpoint":"http://127.0.0.1:19100","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let dispatch = app
        .dispatch(
            batch["episodes"][0]["episode_id"].as_str().unwrap(),
            &worker,
            1,
            1000,
            10000,
        )
        .unwrap();
    let mut source = LocalFileStore::open(&dir.path().join("worker-files")).unwrap();
    let bytes = vec![b'x'; 600_000];
    let reference = source
        .put_bytes(&bytes, "application/octet-stream")
        .unwrap();
    let query = json!({"episode_id":dispatch["plan"]["episode_id"],"attempt_id":1,"lease":dispatch["lease"],"artifact_ref":reference});
    assert!(app.begin_attempt_upload("worker-b", &query).is_err());
    let mut stale = query.clone();
    stale["lease"]["worker_id"] = json!("wrong");
    assert!(app.begin_attempt_upload("worker-a", &stale).is_err());
    assert!(app.open_attempt_input("worker-a", &query, 1001).is_err());
    assert!(app.open_attempt_input("worker-a", &query, 11000).is_err());
    let result = json!({"run_id":dispatch["plan"]["run_id"],"episode_id":query["episode_id"],"attempt_id":1,
        "dataset":dispatch["plan"]["task"]["dataset"],"sample_id":dispatch["plan"]["task"]["sample_id"],"execution_status":"failed","cleanup_status":"completed",
        "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},"started_at_ms":1000,"finished_at_ms":1001,
        "error":{"code":"TEST_FAILURE","phase":"agent","message":"test","retryable":false},
        "final_answer":[{"kind":"artifact","artifact":reference}]});
    let report = json!({"lease":dispatch["lease"],"result":result});
    assert!(app.accept_worker_result("worker-a", &report, 1002).is_err());
    let accept_headers = Arc::new(std::sync::Mutex::new(Vec::new()));
    let captured_headers = accept_headers.clone();
    let episode_service = tonic::service::interceptor::InterceptedService::new(
        EpisodeGrpc::new(app.clone()).into_service(),
        move |request: Request<()>| {
            captured_headers.lock().unwrap().push(
                request
                    .metadata()
                    .get("grpc-accept-encoding")
                    .and_then(|value| value.to_str().ok())
                    .unwrap_or("")
                    .to_string(),
            );
            Ok(request)
        },
    );
    let plane =
        ControlPlane::new(app.clone(), 1, PlacementStrategy::LeastLoaded, false, false, 0.15).unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let (stop, wait) = tokio::sync::oneshot::channel();
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(episode_service)
            .add_service(ControlGrpc(Arc::new(plane)).into_service())
            .serve_with_incoming_shutdown(
                tokio_stream::wrappers::TcpListenerStream::new(listener),
                async {
                    let _ = wait.await;
                },
            )
            .await
            .unwrap();
    });
    let mut client = pb::control_plane_service_client::ControlPlaneServiceClient::connect(format!(
        "http://{address}"
    ))
    .await
    .unwrap();
    let header: pb::AttemptFileRequest =
        wire::from_json("AttemptFileRequest", &query, &app.schema).unwrap();
    let header_chunk = pb::AttemptFileChunk {
        request: Some(header.clone()),
        data: None,
    };
    assert_eq!(
        client
            .upload_result_file(Request::new(tokio_stream::iter(vec![header_chunk.clone()])))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::InvalidArgument
    );
    let mut corrupted = vec![header_chunk.clone()];
    corrupted.extend(bytes.chunks(256 * 1024).map(|part| pb::AttemptFileChunk {
        request: None,
        data: Some(vec![b'y'; part.len()]),
    }));
    for (label, chunks) in [
        ("digest mismatch", corrupted),
        (
            "truncated",
            vec![
                header_chunk.clone(),
                pb::AttemptFileChunk {
                    request: None,
                    data: Some(vec![b'x'; 3]),
                },
            ],
        ),
        (
            "repeated header",
            vec![header_chunk.clone(), header_chunk.clone()],
        ),
        (
            "oversized chunk",
            vec![
                header_chunk.clone(),
                pb::AttemptFileChunk {
                    request: None,
                    data: Some(vec![b'x'; 262145]),
                },
            ],
        ),
    ] {
        let mut req = Request::new(tokio_stream::iter(chunks));
        req.metadata_mut().insert_bin(
            "x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes(b"worker-a"),
        );
        assert!(client.upload_result_file(req).await.is_err(), "{label}");
        assert!(app.accept_worker_result("worker-a", &report, 1002).is_err());
    }
    // Both a fresh transfer and a duplicate complete transfer are valid.
    for _ in 0..2 {
        let mut chunks = vec![header_chunk.clone()];
        chunks.extend(bytes.chunks(256 * 1024).map(|part| pb::AttemptFileChunk {
            request: None,
            data: Some(part.to_vec()),
        }));
        let mut req = Request::new(tokio_stream::iter(chunks));
        req.metadata_mut().insert_bin(
            "x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes(b"worker-a"),
        );
        assert_eq!(
            client
                .upload_result_file(req)
                .await
                .unwrap()
                .into_inner()
                .accepted,
            Some(true)
        );
    }
    app.accept_worker_result("worker-a", &report, 1002).unwrap();
    app.accept_worker_result("worker-a", &report, 1003).unwrap();
    let file_query =
        json!({"episode_id":query["episode_id"],"attempt_id":1,"artifact_ref":reference});
    let mut returned = vec![];
    app.open_result_file_at(&file_query, 1003)
        .unwrap()
        .read_to_end(&mut returned)
        .unwrap();
    assert_eq!(returned, bytes);
    let mut missing_attempt = file_query.clone();
    missing_attempt["attempt_id"] = json!(99);
    assert!(app.open_result_file_at(&missing_attempt, 1003).is_err());
    // The production service negotiates gzip; legacy identity clients still receive
    // the same complete bytes, and both paths keep exact-attempt authorization.
    let endpoint = format!("http://{address}");
    let download: pb::ResultFileRequest =
        wire::from_json("ResultFileRequest", &file_query, &app.schema).unwrap();
    let absent: pb::ResultFileRequest =
        wire::from_json("ResultFileRequest", &missing_attempt, &app.schema).unwrap();
    for compressed in [false, true] {
        let mut reader =
            pb::episode_service_client::EpisodeServiceClient::connect(endpoint.clone())
                .await
                .unwrap();
        if compressed {
            reader = reader.accept_compressed(tonic::codec::CompressionEncoding::Gzip);
        }
        let response = reader.read_result_file(download.clone()).await.unwrap();
        assert_eq!(
            response
                .metadata()
                .get("grpc-encoding")
                .map(|value| value.to_str().unwrap()),
            compressed.then_some("gzip")
        );
        let mut stream = response.into_inner();
        let mut decoded = Vec::new();
        while let Some(chunk) = stream.message().await.unwrap() {
            decoded.extend_from_slice(&chunk.data.unwrap());
        }
        assert_eq!(decoded, bytes);
        assert_eq!(
            reader
                .read_result_file(absent.clone())
                .await
                .unwrap()
                .into_inner()
                .message()
                .await
                .unwrap_err()
                .code(),
            tonic::Code::NotFound
        );
    }
    if let Ok(python) = std::env::var("UENV_TEST_PYTHON") {
        let sdk_result = result.to_string();
        let sdk_reference = reference.to_string();
        let sdk_endpoint = endpoint.clone();
        let output = tokio::task::spawn_blocking(move || {
            std::process::Command::new(python)
                .args([
                    "-B",
                    "-c",
                    r#"
import hashlib, json, sys
from uenv.bridge.client import UEnvClient
result, ref = json.loads(sys.argv[2]), json.loads(sys.argv[3])
with UEnvClient(sys.argv[1], rpc_timeout=30) as client:
    data = client.read_result_file(result, ref)
    assert len(data) == ref['size_bytes']
    assert hashlib.sha256(data).hexdigest() == ref['digest'].removeprefix('sha256:')
    bad = dict(ref, digest='sha256:'+'0'*64)
    try:
        client.read_result_file(result, bad)
    except Exception:
        pass
    else:
        raise AssertionError('unauthorized digest accepted')
print(json.dumps({'installed_sdk_read_bytes':len(data), 'original_deadline':30,
                  'digest_verified':True, 'unauthorized_reference_rejected':True}))
"#,
                    &sdk_endpoint,
                    &sdk_result,
                    &sdk_reference,
                ])
                .output()
                .unwrap()
        })
        .await
        .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let proof: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(proof["installed_sdk_read_bytes"], bytes.len());
        assert_eq!(proof["digest_verified"], true);
        assert!(
            accept_headers
                .lock()
                .unwrap()
                .last()
                .unwrap()
                .split(',')
                .any(|encoding| encoding.trim() == "gzip")
        );
        println!("installed SDK native compression and gzip acceptance: {proof}");
    }
    // Result uploads do not become valid submitted inputs without an input upload.
    let db = rusqlite::Connection::open(dir.path().join("server.db")).unwrap();
    assert_eq!(
        db.query_row("SELECT count(*) FROM input_files", [], |r| r
            .get::<_, u64>(0))
            .unwrap(),
        0
    );
    stop.send(()).unwrap();
    server.await.unwrap();
}

#[tokio::test]
async fn worker_registers_without_preprovisioned_credentials() {
    use uenv_server::application::control_plane::ControlPlane;
    use uenv_server::domain::placement_policy::PlacementStrategy;
    use uenv_server::interfaces::control_grpc::ControlGrpc;
    let dir = tempfile::tempdir().unwrap();
    let app = application(&dir.path().join("server.db"));
    let plane = Arc::new(
        ControlPlane::new(app.clone(), 1, PlacementStrategy::LeastLoaded, false, false, 0.15).unwrap(),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let rpc = ControlGrpc(plane.clone());
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(rpc.into_service())
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let mut client = pb::control_plane_service_client::ControlPlaneServiceClient::connect(format!(
        "http://{address}"
    ))
    .await
    .unwrap();
    let plan = fixture("execution_plan");
    let registration = json!({"worker_id":"新节点-worker","instance_id":"boot-1","preparation_slots":1,"endpoint":"http://127.0.0.1:19110","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],
        "components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
        "resource_capacity":plan["backend"]["resources"]});
    for (id, expected) in [
        ("different-worker", Some(tonic::Code::PermissionDenied)),
        ("新节点-worker", None),
    ] {
        let message = wire::from_json("WorkerRegistration", &registration, &app.schema).unwrap();
        let mut request = Request::new(message);
        request.metadata_mut().insert_bin(
            "x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes(id.as_bytes()),
        );
        let result = client.register_worker(request).await;
        match expected {
            Some(code) => assert_eq!(result.unwrap_err().code(), code),
            None => assert_eq!(result.unwrap().into_inner().accepted, Some(true)),
        }
    }
    assert_eq!(
        plane.registry.snapshots().unwrap()[0]["registration"]["worker_id"],
        "新节点-worker"
    );
    // Startup warmup shares the management preparation owner but can target
    // only the caller. The existing multi-Worker management RPC is separate.
    let selection = uenv_common::preparation::selection(&plan).unwrap().unwrap();
    for (ids, expected) in [
        (json!(["other-worker"]), Some(tonic::Code::PermissionDenied)),
        (json!(["新节点-worker", "other-worker"]), Some(tonic::Code::PermissionDenied)),
        (json!(["新节点-worker"]), None),
        (json!(["新节点-worker"]), None),
    ] {
        let value = json!({"intent_id":"own-startup", "worker_ids":ids, "selections":[selection.clone()]});
        let mut request = Request::new(wire::from_json("ResourceWarmupRequest", &value, &app.schema).unwrap());
        request.metadata_mut().insert_bin("x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes("新节点-worker".as_bytes()));
        let result = client.warm_resources(request).await;
        match expected {
            Some(code) => assert_eq!(result.unwrap_err().code(), code),
            None => assert_eq!(result.unwrap().into_inner().intent_id.as_deref(), Some("own-startup")),
        }
    }
    server.abort();
}

#[tokio::test]
async fn model_permit_grpc_uses_worker_identity_locked_plan_and_shared_capacity() {
    use uenv_common::ports::Clock;
    use uenv_server::application::control_plane::ControlPlane;
    use uenv_server::domain::model_service::{ModelEndpoint, ModelServicePool};
    use uenv_server::domain::placement_policy::PlacementStrategy;
    use uenv_server::interfaces::control_grpc::ControlGrpc;

    let dir = tempfile::tempdir().unwrap();
    let model = fixture("batch_request")["run_spec"]["model"].clone();
    let service_id = "grpc-shared-models";
    let mut batch = fixture("batch_request");
    batch["run_spec"]["model"]["model_service_id"] = json!(service_id);
    let app = Arc::new(
        Arc::try_unwrap(application(&dir.path().join("server.db")))
            .ok()
            .unwrap()
            .with_model_services(vec![ModelServicePool {
                service_id: service_id.into(),
                endpoints: vec![ModelEndpoint {
                    endpoint: model["endpoint"].as_str().unwrap().into(),
                    model_id: model["model_id"].as_str().unwrap().into(),
                }],
                max_concurrent_requests: Some(2),
                exploration_safety_limit: Some(1),
            }])
            .unwrap(),
    );
    let now = uenv_common::ports::SystemClock.unix_time_ms();
    app.submit(&batch, now).unwrap();
    let plan = fixture("execution_plan");
    let worker = json!({"worker_id":"worker-a","endpoint":"http://127.0.0.1:19110","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],
        "components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
        "resource_capacity":plan["backend"]["resources"]});
    let episode_id = batch["episodes"][0]["episode_id"].as_str().unwrap();
    let dispatch = app.dispatch(episode_id, &worker, 1, now, 120_000).unwrap();

    let plane = Arc::new(
        ControlPlane::new(app.clone(), 1, PlacementStrategy::LeastLoaded, false, false, 0.15).unwrap(),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let service = ControlGrpc(plane);
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(service.into_service())
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let mut client = pb::control_plane_service_client::ControlPlaneServiceClient::connect(format!(
        "http://{address}"
    ))
    .await
    .unwrap();
    let make_request = |request_id: &str| {
        json!({
            "service_id":service_id,
            "episode_id":episode_id,
            "attempt_id":1,
            "lease":dispatch["lease"],
            "request_id":request_id,
            "request_timeout_ms":30_000
        })
    };
    let call = |value: &Value| {
        let message = wire::from_json("ModelPermitRequest", value, &app.schema).unwrap();
        let mut request = Request::new(message);
        request.metadata_mut().insert_bin(
            "x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes(b"worker-a"),
        );
        request
    };
    let granted_request = make_request("generation-a");
    let granted = client
        .acquire_model_permit(call(&granted_request))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(granted.granted, Some(true));
    let permit_id = granted.permit_id.unwrap();
    assert!(!permit_id.is_empty());

    let denied = client
        .acquire_model_permit(call(&make_request("generation-b")))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(denied.granted, Some(false));

    let release = json!({
        "service_id":service_id,
        "episode_id":episode_id,
        "attempt_id":1,
        "lease":dispatch["lease"],
        "request_id":"generation-a",
        "permit_id":permit_id,
        "outcome":"completed"
    });
    let message = wire::from_json("ModelPermitRelease", &release, &app.schema).unwrap();
    let mut request = Request::new(message);
    request.metadata_mut().insert_bin(
        "x-uenv-worker-id-bin",
        tonic::metadata::MetadataValue::from_bytes(b"worker-a"),
    );
    assert_eq!(
        client
            .release_model_permit(request)
            .await
            .unwrap()
            .into_inner()
            .accepted,
        Some(true)
    );
    server.abort();
}

#[test]
fn episode_result_remains_readable_after_trajectory_retention_expires() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;

    let dir = tempfile::tempdir().unwrap();
    let db_path = dir.path().join("retention.db");
    let app = application(&db_path);
    let mut batch = fixture("batch_request");
    batch["run_spec"]["trajectory_retention_days"] = json!(1);
    app.submit(&batch, 1_000).unwrap();
    let plan = fixture("execution_plan");
    let episode_id = batch["episodes"][0]["episode_id"].as_str().unwrap();
    let worker = json!({"worker_id":"worker-a","endpoint":"http://127.0.0.1:19100","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],
        "components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
        "resource_capacity":plan["backend"]["resources"]});
    let dispatch = app.dispatch(episode_id, &worker, 1, 1_000, 10_000).unwrap();
    let identity = &dispatch["plan"];
    let mut files = LocalFileStore::open(&db_path.with_extension("files")).unwrap();
    let manifest = json!({
        "schema_version":"vnext.3",
        "run_id":identity["run_id"],
        "episode_id":identity["episode_id"],
        "attempt_id":1,
        "sample_id":identity["task"]["sample_id"],
        "dataset":identity["task"]["dataset"],
        "event_segments":[],
        "event_count":0,
        "trajectory_status":"final_partial",
        "created_at_ms":1_001
    });
    app.schema.validate("TrajectoryManifest", &manifest).unwrap();
    let trajectory_ref = files.put_json(&manifest).unwrap();
    let file_query = json!({"episode_id":episode_id,"attempt_id":1,"lease":dispatch["lease"],"artifact_ref":trajectory_ref});
    let mut upload = app.begin_attempt_upload("worker-a", &file_query).unwrap();
    let mut reader = files.open_reader(&trajectory_ref).unwrap();
    let mut bytes = Vec::new();
    std::io::Read::read_to_end(&mut reader, &mut bytes).unwrap();
    for chunk in bytes.chunks(256 * 1024) {
        upload.write_chunk(chunk).unwrap();
    }
    app.finish_attempt_upload("worker-a", &file_query, upload).unwrap();

    let result = json!({
        "run_id":identity["run_id"],"episode_id":episode_id,"attempt_id":1,
        "dataset":identity["task"]["dataset"],"sample_id":identity["task"]["sample_id"],
        "execution_status":"failed","cleanup_status":"completed",
        "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},
        "trajectory_ref":trajectory_ref,
        "started_at_ms":1_000,"finished_at_ms":1_002,
        "error":{"code":"TEST_FAILURE","phase":"agent","message":"retention fixture","retryable":false}
    });
    app.accept_worker_result("worker-a", &json!({"lease":dispatch["lease"],"result":result}), 1_003).unwrap();

    let file_query = json!({"episode_id":episode_id,"attempt_id":1,"artifact_ref":trajectory_ref});
    let expiry = 1_003 + 86_400_000;
    assert!(app.open_result_file_at(&file_query, expiry - 1).is_ok());
    let expired = app.open_result_file_at(&file_query, expiry).err().unwrap();
    assert_eq!(expired.code, "TRAJECTORY_EXPIRED");

    let rows = app.read_results(&json!({"run_id":identity["run_id"],"episode_id":episode_id,"limit":10})).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["execution_status"], "failed");
    assert_eq!(rows[0]["result"]["trajectory_ref"], trajectory_ref);
    assert_eq!(rows[0]["result"]["error"]["code"], "TEST_FAILURE");
}
