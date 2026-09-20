use serde_json::Value;
use serde_json::json;
use std::path::Path;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_server::domain::ports::EpisodeRepository as _;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;

fn schema() -> ContractSchema {
    let mut schema = ContractSchema::bundled();
    let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/contracts/packages/gsm8k/schemas");
    for file in std::fs::read_dir(dir).unwrap() {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(file.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    schema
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

#[test]
fn full_validation_rejects_nested_wrong_types_and_unknown_business_fields() {
    let schema = schema();
    let batch = fixture("batch_request");
    schema.validate("BatchRequest", &batch).unwrap();
    let mut invalid = batch.clone();
    invalid["run_spec"]["limits"]["max_generations"] = json!("1");
    assert!(schema.validate("BatchRequest", &invalid).is_err());
    invalid = batch;
    invalid["episodes"][0]["task"]["input"]["data"]["hidden_override"] = json!(true);
    assert!(schema.validate("BatchRequest", &invalid).is_err());
}

#[test]
fn result_transaction_uses_stored_retry_and_fences_delayed_first_attempt() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let mut batch = fixture("batch_request");
    batch["run_spec"]["retry"]["max_attempts"] = json!(2);
    let plan = fixture("execution_plan");
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit("alice", &batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let key = [1u8; 32];
    let first = server.dispatch(id, &worker, &key, 1, now, 5000).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"partial"})).unwrap();
    let result = json!({"run_id":run,"episode_id":id,"task_id":plan["task"]["task_id"],"attempt_id":1,"execution_status":"failed", "cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":1},"error":{"code":"MODEL_DISCONNECTED","phase":"model","message":"disconnected","retryable":true}});
    let report = json!({"lease":first["lease"],"result":result});
    server.accept_result(&report, &schema, now + 2).unwrap();
    let expiry = server.trajectory_expires_at("alice", id, 1).unwrap();
    assert_eq!(
        expiry,
        now + 2
            + batch["run_spec"]["trajectory_retention_days"]
                .as_u64()
                .unwrap()
                * 86_400_000
    );
    assert!(server.trajectory_expires_at("bob", id, 1).is_err());
    assert!(server.is_report_accepted(&report).unwrap());
    assert!(server.results("alice", run).unwrap().is_empty());
    assert_eq!(
        server.statuses("alice", run).unwrap(),
        vec![(id.to_string(), "queued".to_string())]
    );
    assert_eq!(
        server
            .dispatch(id, &worker, &key, 1, now + 100, 5000)
            .unwrap_err()
            .code,
        "RETRY_BACKOFF_ACTIVE"
    );
    let second = server
        .dispatch(id, &worker, &key, 1, now + 502, 5000)
        .unwrap();
    assert_eq!(second["plan"]["attempt_id"], 2);
    assert_eq!(second["plan"]["deadline_at_ms"], plan["deadline_at_ms"]);
    assert_eq!(second["consumed_usage"], report["result"]["usage"]);
    // A lost first ACK can be recovered even after its lease expired.
    server.accept_result(&report, &schema, now + 9000).unwrap();
    assert_eq!(
        server.trajectory_expires_at("alice", id, 1).unwrap(),
        expiry
    );
    let mut changed = report;
    changed["result"]["error"]["code"] = json!("different");
    assert!(server.accept_result(&changed, &schema, now + 9000).is_err());
    assert!(server.is_report_accepted(&changed).is_err());
    assert!(server.results("alice", run).unwrap().is_empty());
}

#[test]
fn cancelling_a_queued_retry_preserves_consumed_usage_and_emits_once() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let mut batch = fixture("batch_request");
    batch["run_spec"]["retry"]["max_attempts"] = json!(2);
    let plan = fixture("execution_plan");
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit("alice", &batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let dispatch = server
        .dispatch(id, &worker, &[1u8; 32], 1, now, 5000)
        .unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"partial"})).unwrap();
    let usage = json!({"generation_count":1,"tool_call_count":0,"output_token_count":7});
    let result = json!({"run_id":run,"episode_id":id,"task_id":plan["task"]["task_id"],"attempt_id":1,"execution_status":"failed","cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":usage,"error":{"code":"MODEL_DISCONNECTED","phase":"model","message":"disconnected","retryable":true}});
    server
        .accept_result(
            &json!({"lease":dispatch["lease"],"result":result}),
            &schema,
            now + 2,
        )
        .unwrap();
    let request = json!({"episode_id":id,"request_id":"cancel-1","reason":"test"});
    server.cancel_episode("alice", &request, now + 3).unwrap();
    server.cancel_run("alice", run, now + 4).unwrap();
    let rows = server
        .result_events("alice", &json!({"run_id":run,"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["usage"], usage);
    assert_eq!(rows[0]["result"]["execution_status"], "cancelled");
    assert!(rows[0]["result"].get("trajectory_ref").is_none());
    schema.validate("ResultEvent", &rows[0]).unwrap();
}

#[test]
fn queued_timeout_is_terminal_once_without_fake_execution() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit("alice", &batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    server.expire_deadlines(deadline - 1).unwrap();
    assert!(
        server
            .results("alice", plan["run_id"].as_str().unwrap())
            .unwrap()
            .is_empty()
    );
    server.expire_deadlines(deadline).unwrap();
    server.expire_deadlines(deadline + 100).unwrap();
    let rows = server
        .result_events("alice", &json!({"run_id":plan["run_id"],"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["execution_status"], "timeout");
    assert_eq!(rows[0]["result"]["usage"]["generation_count"], 0);
    assert!(rows[0]["result"].get("trajectory_ref").is_none());
    schema.validate("ResultEvent", &rows[0]).unwrap();
}

#[test]
fn queued_deadline_has_its_own_wakeup_independent_of_fallback() {
    let temp = tempfile::tempdir().unwrap();
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    let plan = fixture("execution_plan");
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    assert_eq!(server.next_scheduling_wakeup(deadline - 100).unwrap(), None);
    server
        .submit("alice", &fixture("batch_request"), &schema(), &|_, _| {
            Ok(plan.clone())
        })
        .unwrap();
    assert_eq!(
        server.next_scheduling_wakeup(deadline - 100).unwrap(),
        Some(deadline)
    );
    server.expire_deadlines(deadline).unwrap();
    assert_eq!(server.next_scheduling_wakeup(deadline).unwrap(), None);
}

#[test]
fn submission_preflight_is_read_only_and_preserves_prior_plans() {
    let root = tempfile::tempdir().unwrap();
    let mut repository = EpisodeRepository::open(&root.path().join("server.db"), 10).unwrap();
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let (receipt, plans) = repository
        .submission_snapshot("alice", &batch, &schema)
        .unwrap();
    assert!(receipt.is_none() && plans.is_empty());
    assert!(repository.queued(0, 10).unwrap().is_empty());
    let receipt = repository
        .submit("alice", &batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    assert_eq!(
        repository
            .submission_snapshot("alice", &batch, &schema)
            .unwrap()
            .0,
        Some(receipt)
    );
    assert!(
        repository
            .submission_snapshot("bob", &batch, &schema)
            .is_err()
    );
    let mut next = batch.clone();
    next["batch_id"] = json!("next-batch");
    assert_eq!(
        repository
            .submission_snapshot("alice", &next, &schema)
            .unwrap_err()
            .code,
        "BATCH_ID_MISMATCH"
    );
}

#[test]
fn run_cancellation_is_durable_fences_new_batches_and_keeps_replay() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("run.db");
    let mut repository = EpisodeRepository::open(&path, 10).unwrap();
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let run_id = batch["run_spec"]["run_id"].as_str().unwrap();
    let receipt = repository
        .submit("alice", &batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    assert_eq!(
        repository.run_status("alice", run_id).unwrap()["counts"],
        json!([{"state":"queued","episode_count":1}])
    );
    assert!(repository.run_status("bob", run_id).is_err());
    assert!(repository.cancel_run("bob", run_id, 1).is_err());
    let mut next = batch.clone();
    next["batch_id"] = json!("next-batch");
    next["episodes"][0]["batch_id"] = json!("next-batch");
    next["episodes"][0]["episode_id"] = json!("next-episode");
    next["episodes"][0]["request_id"] = json!("next-request");
    repository
        .submission_snapshot("alice", &next, &schema)
        .unwrap();
    repository.cancel_run("alice", run_id, 2).unwrap();
    repository.cancel_run("alice", run_id, 3).unwrap();
    // Cancellation wins even if preflight completed before the command.
    assert_eq!(
        repository
            .submit("alice", &next, &schema, &|_, _| panic!("must not resolve"))
            .unwrap_err()
            .code,
        "RUN_CANCELLED"
    );
    assert_eq!(
        repository
            .submission_snapshot("alice", &next, &schema)
            .unwrap_err()
            .code,
        "RUN_CANCELLED"
    );
    assert_eq!(
        repository
            .submit("alice", &batch, &schema, &|_, _| panic!("must not resolve"))
            .unwrap(),
        receipt
    );
    let status = repository.run_status("alice", run_id).unwrap();
    schema.validate("RunStatus", &status).unwrap();
    assert_eq!(status["cancellation_requested"], true);
    assert_eq!(
        status["counts"],
        json!([{"state":"cancelled","episode_count":1}])
    );
    drop(repository);
    let repository = EpisodeRepository::open(&path, 10).unwrap();
    assert_eq!(repository.run_status("alice", run_id).unwrap(), status);
}
