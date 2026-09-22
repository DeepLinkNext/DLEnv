mod support;
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::Duration,
};
use uenv_common::{
    ports::{Clock, SystemClock},
    storage::LocalFileStore,
    validation::seal_plan,
};
use uenv_contracts::{ContractSchema, Result};
use uenv_runtime::rpc::RpcCancellation;
use uenv_worker::{
    application::{
        coordinator::WorkerCoordinator,
        episode_service::WorkerEpisodeService,
        ports::{AttemptExecutor, WorkerServer},
    },
    infrastructure::repository::WorkerLedger,
};

#[derive(Default)]
struct Server {
    downloads: AtomicUsize,
    accept: AtomicBool,
    heartbeat_fails: AtomicBool,
    heartbeat: Mutex<Value>,
}
#[tonic::async_trait]
impl WorkerServer for Server {
    async fn download_inputs(&self, _: &Value, _: &Path) -> Result<()> {
        self.downloads.fetch_add(1, Ordering::SeqCst);
        std::future::pending().await
    }
    async fn heartbeat(&self, _: &Value, heartbeat: &Value) -> Result<()> {
        if self.heartbeat_fails.load(Ordering::SeqCst) {
            return Err(uenv_contracts::ControlError::new("SERVER_UNAVAILABLE"));
        }
        *self.heartbeat.lock().unwrap() = heartbeat.clone();
        Ok(())
    }
    async fn confirm_cleanup(&self, _: &Value) -> Result<bool> {
        Ok(true)
    }
    async fn report_result(&self, _: &Value, _: &Path) -> Result<bool> {
        Ok(self.accept.load(Ordering::SeqCst))
    }
}
struct Executor;
impl AttemptExecutor for Executor {
    fn recover(&self, _: &Value) -> Result<()> {
        Ok(())
    }
    fn execute(&self, _: &Value, _: &mut LocalFileStore, _: &RpcCancellation) -> Result<Value> {
        panic!("cancelled input transfer must not start an executor")
    }
}
fn setup(
    path: &Path,
) -> (
    Arc<WorkerEpisodeService>,
    WorkerCoordinator,
    Arc<Server>,
    Value,
) {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let schema = contract_schema();
    let mut plan: Value = serde_json::from_slice(
        &std::fs::read(root.join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"))
            .unwrap(),
    )
    .unwrap();
    plan["deadline_at_ms"] = json!(SystemClock.unix_time_ms() + 60000);
    let plan = seal_plan(&plan).unwrap();
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});

    let lease =
        uenv_server::application::lease::issue("w1", 1, plan["deadline_at_ms"].as_u64().unwrap())
            .unwrap();
    let dispatch =
        json!({"plan":plan,"lease":lease,"remaining_timeout_ms":60000,"consumed_usage":usage});
    let registration = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:1","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let service = Arc::new(
        WorkerEpisodeService::new(
            Arc::new(schema),
            registration,
            1,
            WorkerLedger::open(&path.join("worker.db")).unwrap(),
            path.join("files"),
        )
        .unwrap(),
    );
    let server = Arc::new(Server::default());
    let coordinator = WorkerCoordinator::new(
        service.clone(),
        Arc::new(Executor),
        server.clone(),
        support::preparation(),
    );
    (service, coordinator, server, dispatch)
}
#[tokio::test]
async fn readiness_tracks_server_registration_failure_and_recovery() {
    let tmp = tempfile::tempdir().unwrap();
    let (_, coordinator, server, _) = setup(tmp.path());
    assert!(!coordinator.is_serving().unwrap());
    coordinator.synchronize().await.unwrap();
    assert!(coordinator.is_serving().unwrap());
    server.heartbeat_fails.store(true, Ordering::SeqCst);
    assert!(coordinator.synchronize().await.is_err());
    assert!(!coordinator.is_serving().unwrap());
    server.heartbeat_fails.store(false, Ordering::SeqCst);
    coordinator.synchronize().await.unwrap();
    assert!(coordinator.is_serving().unwrap());
    coordinator.begin_drain();
    assert!(!coordinator.is_serving().unwrap());
}

#[tokio::test]
async fn durable_ack_duplicate_cancel_and_drain_share_one_application_lifecycle() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, dispatch) = setup(tmp.path());
    coordinator.dispatch(dispatch.clone()).await.unwrap();
    assert_eq!(
        service.heartbeat().unwrap()["active_leases"],
        json!([dispatch["lease"]["lease_id"]])
    );
    coordinator.dispatch(dispatch.clone()).await.unwrap();
    tokio::time::timeout(Duration::from_secs(2), async {
        while server.downloads.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(server.downloads.load(Ordering::SeqCst), 1);
    assert_eq!(
        coordinator.drain(&json!("other")).unwrap_err().code,
        "WORKER_IDENTITY_MISMATCH"
    );
    assert!(!coordinator.is_serving().unwrap());
    coordinator.synchronize().await.unwrap();
    assert!(coordinator.is_serving().unwrap());
    assert!(!coordinator.drain(&json!("w1")).unwrap());
    assert_eq!(
        coordinator
            .dispatch(dispatch.clone())
            .await
            .unwrap_err()
            .code,
        "WORKER_DRAINING"
    );
    coordinator
        .cancel_episode(dispatch["plan"]["episode_id"].as_str().unwrap())
        .unwrap();
    tokio::time::timeout(Duration::from_secs(5), async {
        while !service.heartbeat().unwrap()["active_leases"].as_array().unwrap().is_empty() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let reports = service.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["error"]["code"], "EPISODE_CANCELLED");
    assert_eq!(
        coordinator.report_results().await.unwrap_err().code,
        "RESULT_NOT_ACCEPTED"
    );
    assert_eq!(service.pending_reports().unwrap(), reports);
    assert!(!coordinator.drain(&json!("w1")).unwrap());
    server.accept.store(true, Ordering::SeqCst);
    coordinator.report_results().await.unwrap();
    coordinator.synchronize().await.unwrap();
    assert!(service.pending_reports().unwrap().is_empty());
    assert_eq!(server.heartbeat.lock().unwrap()["draining"], true);
    assert!(coordinator.drain(&json!("w1")).unwrap());
}
#[tokio::test]
async fn rejected_claim_never_acknowledges_or_downloads_inputs() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, mut dispatch) = setup(tmp.path());
    dispatch["lease"]["worker_id"] = json!("invalid");
    let error = coordinator.dispatch(dispatch).await.unwrap_err();
    assert_eq!(error.code, "WORKER_IDENTITY_MISMATCH");
    assert_eq!(server.downloads.load(Ordering::SeqCst), 0);
    assert!(coordinator.is_drained().unwrap());
    assert!(service.pending_reports().unwrap().is_empty());
}

fn contract_schema() -> ContractSchema {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut schema = ContractSchema::bundled();
    for entry in
        std::fs::read_dir(root.join("tests/fixtures/contracts/packages/gsm8k/schemas")).unwrap()
    {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(entry.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    schema
}

#[tokio::test]
async fn worker_rpc_needs_no_token_and_keeps_assignment_checks() {
    use uenv_contracts::{protocol as pb, wire};
    use uenv_worker::interfaces::worker_grpc::WorkerGrpc;
    let tmp = tempfile::tempdir().unwrap();
    let (_, coordinator, _, dispatch) = setup(tmp.path());
    let schema = Arc::new(contract_schema());
    let rpc = WorkerGrpc::new(Arc::new(coordinator), schema.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(pb::worker_service_server::WorkerServiceServer::new(rpc))
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let mut client =
        pb::worker_service_client::WorkerServiceClient::connect(format!("http://{address}"))
            .await
            .unwrap();
    let mut wrong = dispatch.clone();
    wrong["lease"]["worker_id"] = json!("other-worker");
    assert_eq!(
        client
            .abort_dispatch(tonic::Request::new(
                wire::from_json("DispatchRequest", &wrong, &schema).unwrap()
            ))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::PermissionDenied
    );
    // No Authorization metadata, and no shared key in the Worker or lease.
    assert_eq!(
        client
            .abort_dispatch(tonic::Request::new(
                wire::from_json("DispatchRequest", &dispatch, &schema).unwrap()
            ))
            .await
            .unwrap()
            .into_inner()
            .accepted,
        Some(true)
    );
    assert_eq!(
        client
            .drain_worker(tonic::Request::new(pb::WorkerDrainRequest {
                worker_id: Some("other-worker".into())
            }))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::PermissionDenied
    );
    server.abort();
}
