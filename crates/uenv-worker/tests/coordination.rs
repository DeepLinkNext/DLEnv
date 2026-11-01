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
    async fn report_preparation(&self, _: &Value) -> Result<()> {
        Ok(())
    }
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
    async fn report_result(&self, _: &Value, _: &Path, _: Arc<ContractSchema>) -> Result<bool> {
        Ok(self.accept.load(Ordering::SeqCst))
    }
}
struct Executor;
impl AttemptExecutor for Executor {
    fn recover(&self, _: &Value) -> Result<()> {
        Ok(())
    }
    fn execute(
        &self,
        _: &Value,
        _: Option<&uenv_worker::application::preparation_snapshot::PreparedSnapshot>,
        _: &mut LocalFileStore,
        _: &RpcCancellation,
    ) -> Result<Value> {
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
        while !service.heartbeat().unwrap()["active_leases"]
            .as_array()
            .unwrap()
            .is_empty()
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let reports = service.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["error"]["code"], "EPISODE_CANCELLED");
    // Completion preceded this wait: its notification must still be available.
    tokio::time::timeout(Duration::from_secs(1), coordinator.wait_for_results())
        .await
        .unwrap();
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
    assert!(
        tokio::time::timeout(Duration::from_millis(20), coordinator.wait_for_results())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn result_notification_wakes_a_waiting_reporter_only_after_persistence() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, dispatch) = setup(tmp.path());
    let reporter = coordinator.clone();
    let waiting = tokio::spawn(async move { reporter.wait_for_results().await });
    coordinator.dispatch(dispatch.clone()).await.unwrap();
    coordinator
        .cancel_episode(dispatch["plan"]["episode_id"].as_str().unwrap())
        .unwrap();
    tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(service.pending_reports().unwrap().len(), 1);
    server.accept.store(true, Ordering::SeqCst);
    coordinator.report_results().await.unwrap();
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

#[tokio::test]
async fn slow_outbox_delivery_is_bounded_without_duplicate_or_lost_acknowledgments() {
    struct GatedServer {
        permits: tokio::sync::Semaphore,
        calls: Mutex<Vec<String>>,
        reject_first: AtomicBool,
    }
    #[tonic::async_trait]
    impl WorkerServer for GatedServer {
        async fn report_preparation(&self, _: &Value) -> Result<()> {
            Ok(())
        }
        async fn download_inputs(&self, _: &Value, _: &Path) -> Result<()> {
            unreachable!()
        }
        async fn heartbeat(&self, _: &Value, _: &Value) -> Result<()> {
            Ok(())
        }
        async fn confirm_cleanup(&self, _: &Value) -> Result<bool> {
            Ok(true)
        }
        async fn report_result(
            &self,
            report: &Value,
            _: &Path,
            _: Arc<ContractSchema>,
        ) -> Result<bool> {
            let id = report["result"]["episode_id"].as_str().unwrap().to_owned();
            self.calls.lock().unwrap().push(id.clone());
            self.permits.acquire().await.unwrap().forget();
            Ok(!(id == "delivery-0" && self.reject_first.load(Ordering::SeqCst)))
        }
    }
    let tmp = tempfile::tempdir().unwrap();
    let (service, _, _, dispatch) = setup(tmp.path());
    for index in 0..8 {
        let mut next = dispatch.clone();
        next["plan"]["episode_id"] = json!(format!("delivery-{index}"));
        next["plan"] = seal_plan(&next["plan"]).unwrap();
        service
            .execute(
                &next,
                service.schema(),
                |_| Err(uenv_contracts::ControlError::new("CONTROL_FAILURE")),
                |_| Ok(()),
            )
            .unwrap();
    }
    assert_eq!(service.pending_reports().unwrap().len(), 8);
    let server = Arc::new(GatedServer {
        permits: tokio::sync::Semaphore::new(0),
        calls: Mutex::new(vec![]),
        reject_first: AtomicBool::new(true),
    });
    let coordinator = WorkerCoordinator::new(
        service.clone(),
        Arc::new(Executor),
        server.clone(),
        support::preparation(),
    );
    let first = coordinator.clone();
    let sending = tokio::spawn(async move { first.report_results().await });
    tokio::time::timeout(Duration::from_secs(3), async {
        while server.calls.lock().unwrap().len() < 4 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap_or_else(|e| {
        panic!(
            "{e:?}; calls={:?}; finished={}",
            server.calls.lock().unwrap(),
            sending.is_finished()
        )
    });
    assert_eq!(server.calls.lock().unwrap().len(), 4);
    assert_eq!(service.pending_reports().unwrap().len(), 8);
    // Only one stream is allowed to finish; it admits one replacement, not all.
    server.permits.add_permits(1);
    tokio::time::timeout(Duration::from_secs(3), async {
        while server.calls.lock().unwrap().len() < 5 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(server.calls.lock().unwrap().len(), 5);
    server.permits.add_permits(7);
    assert_eq!(
        sending.await.unwrap().unwrap_err().code,
        "RESULT_NOT_ACCEPTED"
    );
    let pending = service.pending_reports().unwrap();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0]["result"]["episode_id"], "delivery-0");
    assert_eq!(server.calls.lock().unwrap().len(), 8);
    server.reject_first.store(false, Ordering::SeqCst);
    let first = coordinator.clone();
    let retry = tokio::spawn(async move { first.report_results().await });
    let second = coordinator.clone();
    let duplicate = tokio::spawn(async move { second.report_results().await });
    server.permits.add_permits(1);
    tokio::time::timeout(Duration::from_secs(3), async {
        retry.await.unwrap().unwrap();
        duplicate.await.unwrap().unwrap();
    })
    .await
    .unwrap();
    assert!(service.pending_reports().unwrap().is_empty());
    assert_eq!(server.calls.lock().unwrap().len(), 9);
}

#[tokio::test]
async fn instance_state_rpc_projects_private_sessions_and_validates_the_contract() {
    use uenv_contracts::{protocol as pb, wire};
    use pb::worker_service_server::WorkerService;
    use uenv_worker::interfaces::worker_grpc::WorkerGrpc;
    let tmp = tempfile::tempdir().unwrap();
    let (_, coordinator, _, _) = setup(tmp.path());
    let schema = Arc::new(contract_schema());
    let rpc = WorkerGrpc::new(Arc::new(coordinator), schema.clone());
    let ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    let query = |attempt| tonic::Request::new(pb::InstanceRequest {
        episode_id: Some("instance-a".into()), attempt_id: Some(attempt),
    });
    assert_eq!(rpc.get_instance_state(query(1)).await.unwrap_err().code(), tonic::Code::NotFound);
    for state in ["pending", "ready", "closing", "closed", "error"] {
        let handle = if state == "error" { json!({"error":"OPEN_FAILED"}) }
            else { json!({"backend_session":"private-session", "private_data":"not-public"}) };
        ledger.save_instance_state("instance-a", 1, state, Some(&handle), 123).unwrap();
        let value = wire::to_json("InstanceState", &rpc.get_instance_state(query(1)).await.unwrap().into_inner(), &schema).unwrap();
        assert_eq!(value["episode_id"], "instance-a");
        assert_eq!(value["state"], state);
        assert_eq!(value["updated_at_ms"], 123);
        assert!(value.get("handle").is_none());
        assert!(!value.to_string().contains("private-session"));
        if state == "error" { assert_eq!(value["error"], "OPEN_FAILED"); }
        else { assert!(value.get("error").is_none()); }
        assert_eq!(rpc.get_instance_state(query(2)).await.unwrap_err().code(), tonic::Code::NotFound);
    }
    ledger.save_instance_state("instance-a", 1, "invalid-state", None, 124).unwrap();
    assert_eq!(rpc.get_instance_state(query(1)).await.unwrap_err().message(), "INVALID_CONTRACT:InstanceState");
}
