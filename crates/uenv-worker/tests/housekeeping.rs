mod support;
use serde_json::Value;
use serde_json::json;
use std::path::Path;
use std::sync::Arc;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::Result;
use uenv_runtime::event_spool::EventSpool;
use uenv_runtime::rpc::RpcCancellation;
use uenv_worker::application::coordinator::WorkerCoordinator;
use uenv_worker::application::episode_service::WorkerEpisodeService;
use uenv_worker::application::ports::AttemptExecutor;
use uenv_worker::infrastructure::control_plane::ControlPlaneClient;
use uenv_worker::infrastructure::repository::WorkerLedger;
struct NoExecution;
impl AttemptExecutor for NoExecution {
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
        panic!("no task execution")
    }
}
#[tokio::test]
async fn acknowledged_spool_cleanup_error_does_not_prevent_server_connection() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut schema = ContractSchema::bundled();
    for file in
        std::fs::read_dir(root.join("tests/fixtures/contracts/packages/gsm8k/schemas")).unwrap()
    {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(file.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    let plan: Value = serde_json::from_slice(
        &std::fs::read(root.join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"))
            .unwrap(),
    )
    .unwrap();
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});

    let lease = uenv_server::application::lease::issue("w1", 1, deadline).unwrap();
    let dispatch =
        json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,"consumed_usage":usage});
    let registration = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:1","capacity":1,"capabilities":plan["required_capabilities"],
        "datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let tmp = tempfile::tempdir().unwrap();
    let mut ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    ledger
        .abort_unclaimed(&dispatch, &schema, "w1", 1, deadline + 1)
        .unwrap();
    ledger
        .acknowledge(&ledger.pending_reports().unwrap()[0])
        .unwrap();
    let path = tmp.path().join("files");
    let _files = LocalFileStore::open(&path).unwrap();
    let spool_root = uenv_worker::application::recovery::spool_directory(&path).unwrap();
    drop(EventSpool::open(&spool_root, &plan).unwrap());
    let directory = std::fs::read_dir(&spool_root)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    std::fs::write(directory.join("unexpected-entry"), b"keep for diagnosis").unwrap();
    let schema = Arc::new(schema);
    let service =
        Arc::new(WorkerEpisodeService::new(schema.clone(), registration, 1, ledger, path).unwrap());
    let grpc = WorkerCoordinator::new(
        service,
        Arc::new(NoExecution),
        Arc::new(ControlPlaneClient::new(
            "http://[".into(),
            "w1".into(),
            schema,
        )),
        support::preparation(),
    );
    // Invalid URI is rejected after housekeeping, proving housekeeping no longer short-circuits synchronization.
    for _ in 0..2 {
        let error = grpc.synchronize().await.unwrap_err();
        assert_eq!(error.code, "INVALID_SERVER_ENDPOINT");
    }
    assert!(directory.join("unexpected-entry").exists());
}
