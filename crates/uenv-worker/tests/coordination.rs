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
        .unwrap()
        .with_checkpoint_store(
            uenv_worker::application::checkpoint::CheckpointStore::open(
                &path.join("checkpoints.db"),
                &path.join("files"),
            )
            .unwrap(),
        ),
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
async fn startup_recovery_serializes_existing_claims_and_keeps_cancel_and_reporting_live() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, first) = setup(tmp.path());
    let mut second = first.clone();
    second["plan"]["episode_id"] = json!("second-recovery");
    second["plan"] = seal_plan(&second["plan"]).unwrap();
    second["lease"] = uenv_server::application::lease::issue(
        "w1",
        1,
        second["plan"]["deadline_at_ms"].as_u64().unwrap(),
    )
    .unwrap();
    {
        let mut ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
        for dispatch in [&first, &second] {
            assert!(
                ledger
                    .claim(
                        dispatch,
                        service.schema(),
                        "w1",
                        1,
                        SystemClock.unix_time_ms(),
                        2
                    )
                    .unwrap()
            );
        }
    }
    coordinator
        .recover_interrupted(vec![
            (first.clone(), json!({})),
            (second.clone(), json!({})),
        ])
        .unwrap();
    coordinator.dispatch(first.clone()).await.unwrap();
    coordinator.pause_episode(first.clone()).await.unwrap();
    assert!(
        service
            .checkpoint_store()
            .unwrap()
            .pause_requested(
                first["plan"]["episode_id"].as_str().unwrap(),
                1,
                first["lease"]["lease_id"].as_str().unwrap()
            )
            .unwrap()
    );
    let mut unclaimed = first.clone();
    unclaimed["plan"]["episode_id"] = json!("new-during-recovery");
    unclaimed["plan"] = seal_plan(&unclaimed["plan"]).unwrap();
    unclaimed["admission_mode"] = json!("resources");
    unclaimed["scheduling_estimate"] = json!({"resources":first["plan"]["backend"]["resources"],"source":"request_spec","profile_version":0});
    assert_eq!(
        coordinator.dispatch(unclaimed).await.unwrap_err().code,
        "WORKER_RECOVERING"
    );
    tokio::time::timeout(Duration::from_secs(5), async {
        while server.downloads.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    coordinator.synchronize().await.unwrap();
    assert_eq!(server.heartbeat.lock().unwrap()["draining"], true);
    assert_eq!(server.downloads.load(Ordering::SeqCst), 1);
    coordinator.abort_dispatch(&first).unwrap();
    tokio::time::timeout(Duration::from_secs(5), async {
        while server.downloads.load(Ordering::SeqCst) < 2 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(service.pending_reports().unwrap().len(), 1);
    coordinator.abort_dispatch(&second).unwrap();
    tokio::time::timeout(Duration::from_secs(5), async {
        while !coordinator.is_serving().unwrap() {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    server.accept.store(true, Ordering::SeqCst);
    coordinator.report_results().await.unwrap();
    assert!(service.pending_reports().unwrap().is_empty());
    assert!(service.ready_to_stop().unwrap());
}

#[tokio::test]
async fn pause_rpc_before_dispatch_uses_one_admission_and_fenced_intent() {
    use uenv_contracts::protocol::worker_service_server::WorkerService;
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, dispatch) = setup(tmp.path());
    let rpc = uenv_worker::interfaces::worker_grpc::WorkerGrpc::new(
        Arc::new(coordinator.clone()),
        Arc::new(contract_schema()),
    );
    let request =
        uenv_contracts::wire::from_json("DispatchRequest", &dispatch, &contract_schema()).unwrap();
    rpc.pause_episode(tonic::Request::new(request))
        .await
        .unwrap();
    let id = dispatch["plan"]["episode_id"].as_str().unwrap().to_owned();
    assert!(
        service
            .checkpoint_store()
            .unwrap()
            .pause_requested(&id, 1, dispatch["lease"]["lease_id"].as_str().unwrap())
            .unwrap()
    );
    coordinator.dispatch(dispatch.clone()).await.unwrap();
    coordinator.pause_episode(dispatch.clone()).await.unwrap();
    tokio::time::timeout(Duration::from_secs(5), async {
        while server.downloads.load(Ordering::SeqCst) == 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert_eq!(server.downloads.load(Ordering::SeqCst), 1);
    coordinator.cancel_episode(&id).unwrap();
    tokio::time::timeout(Duration::from_secs(5), coordinator.wait_for_results())
        .await
        .unwrap();
    assert!(
        !service
            .checkpoint_store()
            .unwrap()
            .pause_requested(&id, 1, dispatch["lease"]["lease_id"].as_str().unwrap())
            .unwrap()
    );
    coordinator.pause_episode(dispatch.clone()).await.unwrap();
    assert!(
        !service
            .checkpoint_store()
            .unwrap()
            .pause_requested(&id, 1, dispatch["lease"]["lease_id"].as_str().unwrap())
            .unwrap()
    );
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
async fn abort_dispatch_cancels_a_claimed_agent_and_notifies_after_persistence() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, dispatch) = setup(tmp.path());
    let reporter = coordinator.clone();
    let waiting = tokio::spawn(async move { reporter.wait_for_results().await });
    coordinator.dispatch(dispatch.clone()).await.unwrap();
    coordinator.abort_dispatch(&dispatch).unwrap();
    coordinator.abort_dispatch(&dispatch).unwrap();
    tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(service.pending_reports().unwrap().len(), 1);
    assert!(
        !service
            .is_cancelled(dispatch["plan"]["episode_id"].as_str().unwrap())
            .unwrap()
    );
    server.accept.store(true, Ordering::SeqCst);
    coordinator.report_results().await.unwrap();
    assert!(service.pending_reports().unwrap().is_empty());
}

#[tokio::test]
async fn abort_dispatch_rpc_settles_unclaimed_and_claimed_instances_and_notifies() {
    use pb::worker_service_server::WorkerService;
    use uenv_contracts::{protocol as pb, wire};
    use uenv_worker::interfaces::worker_grpc::WorkerGrpc;
    for claimed in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let (service, coordinator, server, mut dispatch) = setup(tmp.path());
        let resources = dispatch["plan"]["backend"]["resources"].clone();
        dispatch["plan"] = seal_plan(&json!({
            "episode_id":"instance-abort","run_id":"instance-run","attempt_id":1,
            "purpose":"trajectory_collection","execution_kind":"instance_interaction",
            "seed":0,"required_capabilities":["local_instance.v1"],"internet_access":false,
            "tools":[],"deadline_at_ms":SystemClock.unix_time_ms()+60000,
            "scheduling_resources":resources,
            "limits":{"total_timeout_ms":60000,"finalize_reserve_ms":30000},
            "instance":{"image":"img:1","cluster_name":"dbox","ttl_seconds":60,
                "user":"alice","project":"p","credential_ref":"placeholder",
                "network_policy":"restricted","session_timeout_ms":60000,"resources":resources}
        }))
        .unwrap();
        let schema = Arc::new(contract_schema());
        if claimed {
            let mut ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
            assert!(
                ledger
                    .claim(&dispatch, &schema, "w1", 1, SystemClock.unix_time_ms(), 1)
                    .unwrap()
            );
            ledger
                .save_instance_state(
                    "instance-abort",
                    1,
                    "pending",
                    Some(&json!({"creation_state":"not_started"})),
                    SystemClock.unix_time_ms(),
                )
                .unwrap();
        }
        let rpc = WorkerGrpc::new(Arc::new(coordinator.clone()), schema.clone());
        for _ in 0..2 {
            let request = tonic::Request::new(
                wire::from_json("DispatchRequest", &dispatch, &schema).unwrap(),
            );
            assert_eq!(
                rpc.abort_dispatch(request)
                    .await
                    .unwrap()
                    .into_inner()
                    .accepted,
                Some(true)
            );
        }
        tokio::time::timeout(Duration::from_secs(1), coordinator.wait_for_results())
            .await
            .unwrap();
        let reports = service.pending_reports().unwrap();
        assert_eq!(reports.len(), 1);
        assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
        assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
        assert!(!service.is_cancelled("instance-abort").unwrap());
        if claimed {
            assert_eq!(
                service
                    .instance_state("instance-abort", 1)
                    .unwrap()
                    .unwrap()["state"],
                "error"
            );
        } else {
            assert!(
                service
                    .instance_state("instance-abort", 1)
                    .unwrap()
                    .is_none()
            );
        }
        coordinator.dispatch(dispatch).await.unwrap();
        assert_eq!(service.pending_reports().unwrap(), reports);
        assert_eq!(server.downloads.load(Ordering::SeqCst), 0);
    }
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
    use pb::worker_service_server::WorkerService;
    use uenv_contracts::{protocol as pb, wire};
    use uenv_worker::interfaces::worker_grpc::WorkerGrpc;
    let tmp = tempfile::tempdir().unwrap();
    let (_, coordinator, _, _) = setup(tmp.path());
    let schema = Arc::new(contract_schema());
    let rpc = WorkerGrpc::new(Arc::new(coordinator), schema.clone());
    let ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    let query = |attempt| {
        tonic::Request::new(pb::InstanceRequest {
            episode_id: Some("instance-a".into()),
            attempt_id: Some(attempt),
        })
    };
    assert_eq!(
        rpc.get_instance_state(query(1)).await.unwrap_err().code(),
        tonic::Code::NotFound
    );
    for state in ["pending", "ready", "closing", "closed", "error"] {
        let handle = if state == "error" {
            json!({"error":"OPEN_FAILED"})
        } else {
            json!({"backend_session":"private-session", "private_data":"not-public"})
        };
        ledger
            .save_instance_state("instance-a", 1, state, Some(&handle), 123)
            .unwrap();
        let value = wire::to_json(
            "InstanceState",
            &rpc.get_instance_state(query(1)).await.unwrap().into_inner(),
            &schema,
        )
        .unwrap();
        assert_eq!(value["episode_id"], "instance-a");
        assert_eq!(value["state"], state);
        assert_eq!(value["updated_at_ms"], 123);
        assert!(value.get("handle").is_none());
        assert!(!value.to_string().contains("private-session"));
        if state == "error" {
            assert_eq!(value["error"], "OPEN_FAILED");
        } else {
            assert!(value.get("error").is_none());
        }
        assert_eq!(
            rpc.get_instance_state(query(2)).await.unwrap_err().code(),
            tonic::Code::NotFound
        );
    }
    ledger
        .save_instance_state("instance-a", 1, "invalid-state", None, 124)
        .unwrap();
    assert_eq!(
        rpc.get_instance_state(query(1))
            .await
            .unwrap_err()
            .message(),
        "INVALID_CONTRACT:InstanceState"
    );
}

#[tokio::test]
async fn instance_operation_rpc_projects_all_states_without_private_digest() {
    use pb::worker_service_server::WorkerService;
    use uenv_contracts::{protocol as pb, wire};
    use uenv_worker::interfaces::worker_grpc::WorkerGrpc;
    let tmp = tempfile::tempdir().unwrap();
    let (_, coordinator, _, _) = setup(tmp.path());
    let schema = Arc::new(contract_schema());
    let rpc = WorkerGrpc::new(Arc::new(coordinator), schema.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let rpc_server = rpc.clone();
    let serving = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(pb::worker_service_server::WorkerServiceServer::new(
                rpc_server,
            ))
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    let query = |episode: &str, attempt, operation: &str| {
        tonic::Request::new(pb::InstanceOperationRequest {
            episode_id: Some(episode.into()),
            attempt_id: Some(attempt),
            operation_id: Some(operation.into()),
        })
    };
    assert_eq!(
        rpc.get_instance_operation(query("instance-a", 1, "operation-a"))
            .await
            .unwrap_err()
            .code(),
        tonic::Code::NotFound
    );
    for (state, response) in [
        ("in_progress", None),
        ("completed", Some(json!({"stdout":"hello","exit_code":0}))),
        ("known_error", Some(json!({"error":"EPISODE_CANCELLED"}))),
        ("unknown", None),
    ] {
        ledger
            .record_instance_operation(
                "instance-a",
                1,
                "operation-a",
                "private-payload-digest",
                state,
                response.as_ref(),
                123,
            )
            .unwrap();
        let value = wire::to_json(
            "InstanceOperation",
            &rpc.get_instance_operation(query("instance-a", 1, "operation-a"))
                .await
                .unwrap()
                .into_inner(),
            &schema,
        )
        .unwrap();
        assert_eq!(
            value,
            json!({"operation_id":"operation-a","state":state,
                                "response":response,"updated_at_ms":123})
        );
        // The public Server fallback uses this client for both gRPC and REST.
        let forwarded = uenv_server::infrastructure::worker_client::instance_operation(
            &endpoint,
            &json!({"episode_id":"instance-a","attempt_id":1,"operation_id":"operation-a"}),
            &schema,
        )
        .await
        .unwrap();
        assert_eq!(forwarded, value);
        assert!(!value.to_string().contains("private-payload-digest"));
        for (episode, attempt, operation) in [
            ("other-instance", 1, "operation-a"),
            ("instance-a", 2, "operation-a"),
            ("instance-a", 1, "other-operation"),
        ] {
            assert_eq!(
                rpc.get_instance_operation(query(episode, attempt, operation))
                    .await
                    .unwrap_err()
                    .code(),
                tonic::Code::NotFound
            );
        }
    }
    ledger
        .record_instance_operation(
            "instance-a",
            1,
            "operation-a",
            "private-payload-digest",
            "invalid-state",
            None,
            124,
        )
        .unwrap();
    assert_eq!(
        rpc.get_instance_operation(query("instance-a", 1, "operation-a"))
            .await
            .unwrap_err()
            .message(),
        "INVALID_CONTRACT:InstanceOperation"
    );
    serving.abort();
}

#[tokio::test]
async fn instance_pause_is_rejected_before_dispatch_admission() {
    let tmp = tempfile::tempdir().unwrap();
    let (service, coordinator, server, mut dispatch) = setup(tmp.path());
    dispatch["plan"]["execution_kind"] = json!("instance_interaction");
    assert_eq!(
        coordinator
            .pause_episode(dispatch.clone())
            .await
            .unwrap_err()
            .code,
        "CHECKPOINT_EXECUTION_UNSUPPORTED"
    );
    assert_eq!(service.heartbeat().unwrap()["active_leases"], json!([]));
    assert!(service.pending_reports().unwrap().is_empty());
    assert_eq!(server.downloads.load(Ordering::SeqCst), 0);
    assert!(
        !service
            .checkpoint_store()
            .unwrap()
            .pause_requested(
                dispatch["plan"]["episode_id"].as_str().unwrap(),
                1,
                dispatch["lease"]["lease_id"].as_str().unwrap()
            )
            .unwrap()
    );
}
