mod support;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::Arc;
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::catalog::ComponentMetadata;
use uenv_contracts::ContractSchema;
use uenv_server::application::episode_service::EpisodeApplication;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;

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

fn worker(p: &Value) -> Value {
    json!({"worker_id":"review-w1","endpoint":"http://127.0.0.1:1","capacity":2,"capabilities":p["required_capabilities"],"datasets":[p["resolved_dataset"]],"components":[p["dataset_package"],p["agent"]["implementation"],p["backend"]["implementation"]],"resource_capacity":{"cpu_cores":8,"memory_bytes":8589934592u64,"disk_bytes":8589934592u64,"process_limit":512}})
}
fn failed(p: &Value, now: u64) -> Value {
    json!({"run_id":p["run_id"],"episode_id":p["episode_id"],"dataset":p["task"]["dataset"],"sample_id":p["task"]["sample_id"],"attempt_id":p["attempt_id"],"execution_status":"failed","cleanup_status":"completed","finished_at_ms":now,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},"error":{"code":"REVIEW_FAILURE","phase":"agent","message":"review","retryable":false}})
}
#[test]
fn server_requires_attempt_file_provenance() {
    use uenv_common::ports::FileStore;
    let tmp = tempfile::tempdir().unwrap();
    let db = tmp.path().join("server.db");
    let app = application(&db);
    let now = 1_800_000_000_100;
    let batch = fixture("batch_request");
    app.submit(&batch, now).unwrap();
    let registration = worker(&fixture("execution_plan"));
    let d = app
        .dispatch(
            batch["episodes"][0]["episode_id"].as_str().unwrap(),
            &registration,
            1,
            now,
            300000,
        )
        .unwrap();
    let mut files =
        uenv_common::storage::LocalFileStore::open(&db.with_extension("files")).unwrap();
    let foreign = files
        .put_bytes(b"OTHER EPISODE PRIVATE DATA", "text/plain")
        .unwrap();
    let mut trace =
        uenv_runtime::runtime::TrajectoryWriter::from_plan(&d["plan"], &app.schema).unwrap();
    trace.record("observation",json!({"content":[{"kind":"artifact","artifact":foreign}],"terminated":false,"episode_truncated":false}),now).unwrap();
    let mut result = failed(&d["plan"], now);
    trace
        .record(
            "terminal",
            json!({"execution_status":"failed","usage":result["usage"],"error":result["error"]}),
            now,
        )
        .unwrap();
    result["trajectory_ref"] = trace.seal(now, &mut files).unwrap();
    // Upload the real trajectory files, but never the foreign payload file.
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    for reference in std::iter::once(&result["trajectory_ref"])
        .chain(manifest["event_segments"].as_array().unwrap())
    {
        let query = json!({"episode_id":result["episode_id"],"attempt_id":1,"lease":d["lease"],"artifact_ref":reference});
        let mut upload = app.begin_attempt_upload("review-w1", &query).unwrap();
        upload.write_chunk(&files.read(reference).unwrap()).unwrap();
        app.finish_attempt_upload("review-w1", &query, upload)
            .unwrap();
    }
    let report = json!({"result":result,"lease":d["lease"]});
    assert_eq!(
        app.accept_worker_result("review-w1", &report, now)
            .unwrap_err()
            .code,
        "RESULT_FILE_ACCESS_DENIED"
    );
    // Simulate a historical result accepted before this guard existed. Reads still deny it.
    uenv_server::domain::ports::EpisodeRepository::accept_result(
        &mut EpisodeRepository::open(&db, 10).unwrap(),
        &report,
        &app.schema,
        now,
    )
    .unwrap();
    let query = json!({"episode_id":result["episode_id"],"attempt_id":1,"artifact_ref":foreign});
    assert!(app.open_result_file_at(&query, now + 1).is_err());
}

#[tokio::test]
async fn missing_result_file_does_not_block_other_reports() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    use uenv_worker::{
        application::episode_service::WorkerEpisodeService,
        application::{coordinator::WorkerCoordinator, ports::AttemptExecutor},
        infrastructure::control_plane::ControlPlaneClient,
        infrastructure::repository::WorkerLedger,
    };
    struct Never;
    impl AttemptExecutor for Never {
        fn execute(
            &self,
            _: &Value,
            _: Option<&uenv_worker::application::preparation_snapshot::PreparedSnapshot>,
            _: &mut LocalFileStore,
            _: &uenv_runtime::rpc::RpcCancellation,
        ) -> uenv_contracts::Result<Value> {
            unreachable!()
        }
    }
    let tmp = tempfile::tempdir().unwrap();
    let db = tmp.path().join("server.db");
    let app = application(&db);
    let now = 1_800_000_000_100;
    let mut batch = fixture("batch_request");
    let mut second = batch["episodes"][0].clone();
    second["episode_id"] = json!("review-second");
    second["request_id"] = json!("review-second-request");
    second["sample_index"] = json!(1);
    batch["episodes"].as_array_mut().unwrap().push(second);
    app.submit(&batch, now).unwrap();
    let registration = worker(&fixture("execution_plan"));
    let mut ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    let worker_files = tmp.path().join("worker-files");
    let mut files = LocalFileStore::open(&worker_files).unwrap();
    let reference = files.put_bytes(b"will be lost", "text/plain").unwrap();
    for (index, episode) in batch["episodes"].as_array().unwrap().iter().enumerate() {
        let d = app
            .dispatch(
                episode["episode_id"].as_str().unwrap(),
                &registration,
                1,
                now,
                300000,
            )
            .unwrap();
        ledger
            .claim(&d, &app.schema, "review-w1", 1, now, 2)
            .unwrap();
        let mut result = failed(&d["plan"], now);
        if index == 0 {
            result["final_answer"] = json!([{"kind":"artifact","artifact":reference}]);
        }
        ledger.finish(&result, &app.schema).unwrap();
    }
    let hex = reference["digest"]
        .as_str()
        .unwrap()
        .strip_prefix("sha256:")
        .unwrap();
    std::fs::remove_file(worker_files.join("objects").join(&hex[..2]).join(hex)).unwrap();
    let control = uenv_server::application::control_plane::ControlPlane::new(
        app.clone(),
        1,
        uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
        false,
        false,
        0.15,
    )
    .unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(
                uenv_server::interfaces::control_grpc::ControlGrpc(Arc::new(control))
                    .into_service(),
            )
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener)),
    );
    let service = Arc::new(
        WorkerEpisodeService::new(app.schema.clone(), registration, 1, ledger, worker_files)
            .unwrap(),
    );
    let grpc = WorkerCoordinator::new(
        service.clone(),
        Arc::new(Never),
        Arc::new(ControlPlaneClient::new(
            format!("http://{addr}"),
            "review-w1".into(),
            app.schema.clone(),
        )),
        support::preparation(),
    );
    for _ in 0..2 {
        assert!(grpc.report_results().await.is_err());
    }
    assert_eq!(service.pending_reports().unwrap().len(), 1);
    let results = app
        .read_results(&json!({"run_id":batch["run_spec"]["run_id"],"after_sequence":0,"limit":100}))
        .unwrap();
    assert_eq!(results.len(), 1);
    assert_eq!(results[0]["result"]["episode_id"], "review-second");
    server.abort();
}

#[test]
fn failure_cleanup_keeps_heartbeat_and_cancellation_responsive() {
    use uenv_common::ports::{Clock, SystemClock};
    use uenv_worker::{
        application::episode_service::WorkerEpisodeService,
        infrastructure::repository::WorkerLedger,
    };
    let tmp = tempfile::tempdir().unwrap();
    let app = application(&tmp.path().join("unused.db"));
    let now = SystemClock.unix_time_ms();
    let mut p = fixture("execution_plan");
    p["deadline_at_ms"] = json!(now + 300000);
    p = uenv_common::validation::seal_plan(&p).unwrap();
    let registration = worker(&p);
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let lease = uenv_server::application::lease::issue("review-w1", 1, now + 300000).unwrap();
    let d = json!({"plan":p,"lease":lease,"remaining_timeout_ms":300000,"consumed_usage":usage});
    let service = Arc::new(
        WorkerEpisodeService::new(
            app.schema.clone(),
            registration,
            1,
            WorkerLedger::open(&tmp.path().join("worker.db")).unwrap(),
            tmp.path().join("files"),
        )
        .unwrap(),
    );
    let (started, waiting) = std::sync::mpsc::channel();
    let (release, gate) = std::sync::mpsc::channel();
    let worker = service.clone();
    let executing = std::thread::spawn(move || {
        worker.execute(
            &d,
            &app.schema,
            |_| Err(uenv_contracts::ControlError::new("REVIEW_FAILURE")),
            |_| {
                started.send(()).unwrap();
                gate.recv().unwrap();
                Ok(())
            },
        )
    });
    waiting
        .recv_timeout(std::time::Duration::from_secs(2))
        .unwrap();
    let (finished, heartbeat) = std::sync::mpsc::channel();
    let reader = service.clone();
    let reading = std::thread::spawn(move || {
        finished
            .send((reader.heartbeat(), reader.request_cancel("episode-gsm8k")))
            .unwrap();
    });
    let response = heartbeat.recv_timeout(std::time::Duration::from_secs(2));
    release.send(()).unwrap();
    executing.join().unwrap().unwrap();
    reading.join().unwrap();
    let (heartbeat, cancellation) = response.unwrap();
    heartbeat.unwrap();
    cancellation.unwrap();
    assert!(service.is_cancelled("episode-gsm8k").unwrap());
    assert_eq!(service.pending_reports().unwrap().len(), 1);
}

#[tokio::test]
async fn compressed_parallel_result_files_preserve_large_and_empty_content() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    use uenv_worker::infrastructure::file_client;

    let tmp = tempfile::tempdir().unwrap();
    let db = tmp.path().join("server.db");
    let app = application(&db);
    let now = 1_800_000_000_100;
    let batch = fixture("batch_request");
    app.submit(&batch, now).unwrap();
    let registration = worker(&fixture("execution_plan"));
    let dispatch = app
        .dispatch(
            batch["episodes"][0]["episode_id"].as_str().unwrap(),
            &registration,
            1,
            now,
            300000,
        )
        .unwrap();
    let root = tmp.path().join("worker-files");
    let mut files = LocalFileStore::open(&root).unwrap();
    let payloads = [
        vec![b'a'; 12 * 1024 * 1024],
        vec![b'b'; 7 * 1024 * 1024],
        vec![],
    ];
    let references: Vec<Value> = payloads
        .iter()
        .map(|bytes| files.put_bytes(bytes, "application/octet-stream").unwrap())
        .collect();
    let mut result = failed(&dispatch["plan"], now);
    result["final_answer"] = json!(
        references
            .iter()
            .map(|reference| json!({"kind":"artifact", "artifact":reference}))
            .collect::<Vec<_>>()
    );
    let report = json!({"result":result,"lease":dispatch["lease"]});
    let control = uenv_server::application::control_plane::ControlPlane::new(
        app.clone(),
        1,
        uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
        false,
        false,
        0.15,
    )
    .unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(
        tonic::transport::Server::builder()
            .add_service(
                uenv_server::interfaces::control_grpc::ControlGrpc(Arc::new(control))
                    .into_service(),
            )
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener)),
    );
    let mut client = file_client::connect(&format!("http://{address}"))
        .await
        .unwrap();
    // Include replay: transfer completion remains idempotent before result ACK.
    for _ in 0..2 {
        file_client::upload_result_files(
            &mut client,
            "review-w1",
            root.clone(),
            &report,
            app.schema.clone(),
        )
        .await
        .unwrap();
    }
    app.accept_worker_result("review-w1", &report, now + 1)
        .unwrap();
    for (reference, expected) in references.iter().zip(&payloads) {
        let query =
            json!({"episode_id":result["episode_id"],"attempt_id":1,"artifact_ref":reference});
        let mut reader = app.open_result_file_at(&query, now + 2).unwrap();
        let mut actual = Vec::new();
        std::io::Read::read_to_end(&mut reader, &mut actual).unwrap();
        assert_eq!(&actual, expected);
    }
    server.abort();
}
