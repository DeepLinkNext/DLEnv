use serde_json::Value;
use serde_json::json;
use std::path::Path;
use std::sync::Arc;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_runtime::event_spool::EventSpool;
use uenv_server::domain::ports::EpisodeRepository as _;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;
use uenv_worker::infrastructure::repository::WorkerLedger;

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
fn files_and_spool_survive_reopen_and_preserve_sequence_gaps() {
    let temp = tempfile::tempdir().unwrap();
    let mut store = LocalFileStore::open(temp.path()).unwrap();
    let reference = store.put_bytes(b"actual bytes", "text/plain").unwrap();
    drop(store);
    let store = LocalFileStore::open(temp.path()).unwrap();
    assert_eq!(store.read(&reference).unwrap(), b"actual bytes");
    let mut wrong = reference.clone();
    wrong["digest"] = json!(format!("sha256:{}", "0".repeat(64)));
    assert!(store.read(&wrong).is_err());
    let plan = fixture("execution_plan");
    let root = temp.path().join("spool");
    let mut spool = EventSpool::open(&root, &plan).unwrap();
    let event = |sequence| json!({"sequence":sequence,"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"]});
    spool.reserve(0).unwrap();
    spool.append(&event(0)).unwrap();
    spool.reserve(1).unwrap(); // Process died after reservation, before event.
    spool.reserve(2).unwrap();
    spool.append(&event(2)).unwrap();
    assert!(spool.append(&event(3)).is_err());
    let mut wrong = event(2);
    wrong["episode_id"] = json!("other");
    assert!(spool.append(&wrong).is_err());
    drop(spool);
    let (events, next) = EventSpool::open(&root, &plan).unwrap().recover().unwrap();
    assert_eq!(next, 3);
    assert_eq!(events, vec![event(0), event(2)]);
}

#[test]
fn submit_is_atomic_and_worker_claim_is_durable_and_fenced() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let path = temp.path().join("server.db");
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let mut server = EpisodeRepository::open(&path, 10).unwrap();
    let receipt = server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    drop(server);
    let mut server = EpisodeRepository::open(&path, 10).unwrap();
    assert_eq!(
        server
            .submit(&batch, &schema, &|_, _| panic!(
                "must not re-resolve a replay"
            ))
            .unwrap(),
        receipt
    );
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],
        "datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
        "resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;

    let dispatch = server
        .dispatch(plan["episode_id"].as_str().unwrap(), &worker, 1, now, 1000)
        .unwrap();
    let ledger_path = temp.path().join("worker.db");
    let mut ledger = WorkerLedger::open(&ledger_path).unwrap();
    assert!(
        ledger
            .claim(&dispatch, &schema, "w1", 1, now + 1, 1)
            .unwrap()
    );
    drop(ledger);
    let mut ledger = WorkerLedger::open(&ledger_path).unwrap();
    assert!(
        !ledger
            .claim(&dispatch, &schema, "w1", 1, now + 2, 1)
            .unwrap()
    );
    let mut forged = dispatch.clone();
    forged["remaining_timeout_ms"] = json!(999);
    assert!(ledger.claim(&forged, &schema, "w1", 1, now + 2, 1).is_err());
    assert!(
        ledger
            .claim(&dispatch, &schema, "another-worker", 1, now + 2, 1)
            .is_err()
    );
    assert!(
        ledger
            .claim(&dispatch, &schema, "w1", 2, now + 2, 1)
            .is_err()
    );
}

#[test]
fn negotiated_resource_admission_preserves_lease_checks_and_legacy_slots() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let dispatch = |id: &str, mode: Option<&str>| {
        let mut next = plan.clone();
        next["episode_id"] = json!(id);
        let next = uenv_common::validation::seal_plan(&next).unwrap();
        let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
        let mut d = json!({"plan":next,"lease":lease,"remaining_timeout_ms":1000,
            "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},
            "scheduling_estimate":{"resources":plan["backend"]["resources"],"source":"platform_default","profile_version":0}});
        if let Some(mode) = mode {
            d["admission_mode"] = json!(mode);
        }
        d
    };
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert!(
        ledger
            .claim(&dispatch("first", None), &schema, "w1", 1, now, 1)
            .unwrap()
    );
    let legacy = dispatch("legacy", None);
    assert_eq!(
        ledger
            .claim(&legacy, &schema, "w1", 1, now, 1)
            .unwrap_err()
            .code,
        "WORKER_CAPACITY_EXCEEDED"
    );
    let dynamic = dispatch("dynamic", Some("resources"));
    assert!(
        ledger
            .claim(&dynamic, &schema, "wrong-worker", 1, now, 1)
            .is_err()
    );
    assert!(ledger.claim(&dynamic, &schema, "w1", 2, now, 1).is_err());
    let mut missing = dynamic.clone();
    missing
        .as_object_mut()
        .unwrap()
        .remove("scheduling_estimate");
    assert_eq!(
        ledger
            .claim(&missing, &schema, "w1", 1, now, 1)
            .unwrap_err()
            .code,
        "MISSING_SCHEDULING_ESTIMATE"
    );
    assert!(ledger.claim(&dynamic, &schema, "w1", 1, now, 1).unwrap());
    assert!(!ledger.claim(&dynamic, &schema, "w1", 1, now, 1).unwrap());
}

#[test]
fn restart_recovers_partial_evidence_then_replays_outbox_without_model_calls() {
    use uenv_worker::application::recovery::recover_interrupted;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");

    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let dispatch =
        json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,"consumed_usage":usage});
    let path = temp.path().join("worker.db");
    let mut ledger = WorkerLedger::open(&path).unwrap();
    ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let root =
        uenv_worker::application::recovery::spool_directory(&temp.path().join("files")).unwrap();
    let mut spool = EventSpool::open(&root, &plan).unwrap();
    spool.reserve(0).unwrap(); // No fabricated event for the interrupted write.
    spool
        .reserve_usage(&json!({"generation_count":1,"tool_call_count":0,"output_token_count":100}))
        .unwrap();
    drop(ledger);
    drop(spool);
    let mut ledger = WorkerLedger::open(&path).unwrap();
    let mut cleanups = 0;
    assert_eq!(
        recover_interrupted(
            &mut ledger,
            &schema,
            &mut files,
            &uenv_worker::application::recovery::spool_directory(&temp.path().join("files"))
                .unwrap(),
            now + 10,
            &std::collections::BTreeSet::new(),
            |saved| {
                assert_eq!(saved, &plan);
                cleanups += 1;
                Ok(())
            }
        )
        .unwrap(),
        1
    );
    assert_eq!(cleanups, 1);
    assert!(ledger.unfinished().unwrap().is_empty());
    let reports = ledger.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["usage"]["generation_count"], 1);
    let manifest: Value =
        serde_json::from_slice(&files.read(&reports[0]["result"]["trajectory_ref"]).unwrap())
            .unwrap();
    assert_eq!(manifest["trajectory_status"], "final_partial");
    let mut forged = reports[0].clone();
    forged["lease"]["worker_id"] = json!("wrong");
    assert!(ledger.acknowledge(&forged).is_err());
    // No acknowledgement after a disconnected send: restart must retain the report.
    drop(ledger);
    let mut ledger = WorkerLedger::open(&path).unwrap();
    assert_eq!(ledger.pending_reports().unwrap(), reports);
    ledger.acknowledge(&reports[0]).unwrap();
    assert!(ledger.pending_reports().unwrap().is_empty());
}

#[test]
fn failure_recovery_does_not_finish_another_active_episode() {
    use uenv_contracts::digest;
    use uenv_runtime::ControlError;
    use uenv_worker::application::recovery::recover_claimed_attempt;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let first = fixture("execution_plan");
    let mut second = first.clone();
    second["episode_id"] = json!("episode-concurrent");
    second.as_object_mut().unwrap().remove("plan_digest");
    second["plan_digest"] = json!(digest(&second).unwrap());
    let now = first["deadline_at_ms"].as_u64().unwrap() - 1000;
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});

    let dispatch = |plan: &Value| json!({"plan":plan,"lease":uenv_server::application::lease::issue("w1", 1, now+1000).unwrap(),"remaining_timeout_ms":1000,"consumed_usage":usage});
    let a = dispatch(&first);
    let b = dispatch(&second);
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    for d in [&a, &b] {
        assert!(ledger.claim(d, &schema, "w1", 1, now, 2).unwrap());
    }
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let result = recover_claimed_attempt(
        &schema,
        &mut files,
        &uenv_worker::application::recovery::spool_directory(&temp.path().join("files")).unwrap(),
        &a,
        now + 1,
        ControlError::retryable("MODEL_DISCONNECTED"),
        |plan| {
            assert_eq!(plan, &first);
            Ok(())
        },
    )
    .unwrap();
    ledger.finish(&result, &schema).unwrap();
    assert_eq!(result["error"]["retryable"], true);
    assert_eq!(ledger.unfinished().unwrap(), vec![b]);
    assert_eq!(ledger.pending_reports().unwrap().len(), 1);
}

#[test]
fn late_owned_report_survives_cancel_race_and_outbox_replay() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;

    let dispatch = server.dispatch(id, &worker, 1, now, 100).unwrap();
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert!(ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap());
    let result = json!({"run_id":run,"episode_id":id,"attempt_id":1,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"timeout","cleanup_status":"completed","finished_at_ms":now+200,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":5}});
    ledger.finish(&result, &schema).unwrap();
    let report = ledger.pending_reports().unwrap().remove(0);
    server
        .cancel_episode(
            &json!({"episode_id":id,"request_id":"cancel-race","reason":"stop"}),
            now + 150,
        )
        .unwrap();
    assert!(
        server
            .verify_report_worker("wrong-worker", &report)
            .is_err()
    );
    server.verify_report_worker("w1", &report).unwrap();
    server.accept_result(&report, &schema, now + 201).unwrap();
    // The Worker retries its immutable candidate, not Server's derived cancellation.
    server.accept_result(&report, &schema, now + 300).unwrap();
    ledger.acknowledge(&report).unwrap();
    assert!(ledger.pending_reports().unwrap().is_empty());
    let rows = server
        .result_events(&json!({"run_id":run,"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["execution_status"], "cancelled");
    assert_eq!(rows[0]["result"]["usage"], result["usage"]);
    let mut forged = report;
    forged["lease"]["worker_id"] = json!("forged");
    assert!(server.accept_result(&forged, &schema, now + 301).is_err());
}

#[test]
fn late_report_heals_cancelled_episode_missing_result() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    let path = temp.path().join("server.db");
    let mut server = EpisodeRepository::open(&path, 10).unwrap();
    server
        .submit(&fixture("batch_request"), &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let dispatch = server.dispatch(id, &worker, 1, now, 100).unwrap();
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert!(ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap());
    let result = json!({"run_id":run,"episode_id":id,"attempt_id":1,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":now+200,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":5}});
    ledger.finish(&result, &schema).unwrap();
    let report = ledger.pending_reports().unwrap().remove(0);
    drop(server);
    // Reproduce the observed anomaly: terminal cancel without a stored result.
    {
        let db = rusqlite::Connection::open(&path).unwrap();
        db.execute(
            "UPDATE episodes SET state='cancelled', result=NULL WHERE episode_id=?",
            [id],
        )
        .unwrap();
    }
    let mut server = EpisodeRepository::open(&path, 10).unwrap();
    server.accept_result(&report, &schema, now + 201).unwrap();
    server.accept_result(&report, &schema, now + 300).unwrap();
    let rows = server
        .result_events(&json!({"run_id":run,"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["execution_status"], "cancelled");
    assert_eq!(rows[0]["result"]["usage"], result["usage"]);
    assert!(server.assigned("w1").unwrap().is_empty());
}

#[test]
fn instance_open_prepare_failure_finishes_and_releases_server_reservation() {
    use uenv_common::ports::{Clock, SystemClock};
    use uenv_worker::application::episode_service::WorkerEpisodeService;
    let temp = tempfile::tempdir().unwrap();
    let schema = Arc::new(schema());
    let instance = json!({
        "image":"img:1", "cluster_name":"dbox", "ttl_seconds":600,
        "user":"alice", "project":"p", "credential_ref":"credential",
        "network_policy":"restricted", "session_timeout_ms":600000,
        "resources":{"cpu_cores":1,"memory_bytes":1073741824,"process_limit":64,"disk_bytes":1073741824}
    });
    let limits = json!({"total_timeout_ms":600000,"finalize_reserve_ms":30000});
    let now = SystemClock.unix_time_ms();
    let plan = uenv_common::validation::seal_plan(&json!({
        "episode_id":"instance-open-fail","run_id":"instance-run","attempt_id":1,
        "purpose":"trajectory_collection","execution_kind":"instance_interaction",
        "seed":0,"instance":instance,"limits":limits,"tools":[],
        "required_capabilities":["local_instance.v1"],"internet_access":false,
        "deadline_at_ms": now + 600_000,"scheduling_resources":instance["resources"]
    }))
    .unwrap();
    let lease = uenv_server::application::lease::issue("w1", 1, now + 600_000).unwrap();
    let dispatch = json!({"plan":plan,"lease":lease,"remaining_timeout_ms":600000,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let registration = json!({
        "worker_id":"w1","endpoint":"http://127.0.0.1:19100","capacity":1,
        "capabilities":["local_instance.v1"],"datasets":[],"components":[],
        "resource_capacity":instance["resources"]
    });
    let ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    // Local provider without docker config → permanent prepare failure.
    let service = WorkerEpisodeService::new(
        schema.clone(),
        registration,
        1,
        ledger,
        temp.path().join("files"),
    )
    .unwrap();
    let result = service
        .execute(
            &dispatch,
            &schema,
            |_files| unreachable!("instance open must not reach agent execution"),
            |_| Ok(()),
        )
        .unwrap()
        .expect("prepare failure must finish");
    assert_eq!(result["execution_status"], "failed");
    assert_eq!(result["cleanup_status"], "completed");
    assert_eq!(
        result["error"]["code"],
        "LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED"
    );
    assert!(service.pending_reports().unwrap().len() == 1);

    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    let batch = json!({
        "run_spec":{"schema_version":"vnext.3","run_id":"instance-run",
            "purpose":"trajectory_collection","execution_kind":"instance_interaction",
            "instance":instance,"limits":limits,"trajectory_retention_days":7,
            "retry":{"max_attempts":1,"initial_backoff_ms":500,"max_backoff_ms":5000}},
        "batch_id":"instance-batch","episodes":[{"episode_id":"instance-open-fail",
            "request_id":"instance-request","batch_id":"instance-batch","sample_index":0,"seed":0}]
    });
    server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:19100",
        "capacity":1,"capabilities":["local_instance.v1"],"datasets":[],"components":[],
        "resource_capacity":instance["resources"]});
    server.register_worker(&worker).unwrap();
    let report = service.pending_reports().unwrap().remove(0);
    {
        let db = rusqlite::Connection::open(temp.path().join("server.db")).unwrap();
        db.execute(
            "INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload) VALUES(?,?,?,?)",
            rusqlite::params!["instance-open-fail", 1i64, "w1", dispatch.to_string()],
        )
        .unwrap();
        db.execute(
            "UPDATE episodes SET state='dispatched', lease=?, worker_id=? WHERE episode_id=?",
            rusqlite::params![lease.to_string(), "w1", "instance-open-fail"],
        )
        .unwrap();
    }
    server.accept_result(&report, &schema, now + 20).unwrap();
    let released: Option<u64> = {
        let db = rusqlite::Connection::open(temp.path().join("server.db")).unwrap();
        db.query_row(
            "SELECT released_at_ms FROM dispatches WHERE episode_id=?",
            ["instance-open-fail"],
            |row| row.get(0),
        )
        .unwrap()
    };
    assert!(released.is_some(), "prepare failure must release capacity");
    assert!(
        service.heartbeat().unwrap()["available_slots"]
            .as_u64()
            .unwrap()
            >= 1
    );
}

#[test]
fn instance_restart_without_handle_completes_cleanup_and_releases_capacity() {
    use uenv_worker::application::recovery::recover_interrupted;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let instance = json!({
        "image":"img:1", "cluster_name":"dbox", "ttl_seconds":600,
        "user":"alice", "project":"p", "credential_ref":"credential",
        "network_policy":"restricted", "session_timeout_ms":600000,
        "resources":{"cpu_cores":1,"memory_bytes":1073741824,"process_limit":64,"disk_bytes":1073741824}
    });
    let limits = json!({"total_timeout_ms":600000,"finalize_reserve_ms":30000});
    let plan = uenv_common::validation::seal_plan(&json!({
        "episode_id":"instance-restart","run_id":"instance-run","attempt_id":1,
        "purpose":"trajectory_collection","execution_kind":"instance_interaction",
        "seed":0,"instance":instance,"limits":limits,"tools":[],
        "required_capabilities":["local_instance.v1"],"internet_access":false,
        "deadline_at_ms":1_600_000,"scheduling_resources":instance["resources"]
    }))
    .unwrap();
    let now = 1_599_000u64;
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let dispatch = json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert!(ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap());
    // No durable handle: restart must not leave pending cleanup that wedges slots.
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    assert_eq!(
        recover_interrupted(
            &mut ledger,
            &schema,
            &mut files,
            &uenv_worker::application::recovery::spool_directory(&temp.path().join("files"))
                .unwrap(),
            now + 10,
            &std::collections::BTreeSet::new(),
            |_| Ok(()),
        )
        .unwrap(),
        1
    );
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["cleanup_status"], "completed");
    assert_eq!(report["result"]["error"]["code"], "WORKER_RESTART");
    assert!(ledger.instance_orphan_retries().unwrap().is_empty());
    // completed cleanup is what Server accept_result uses to release capacity;
    // the abort/close paths already cover that release contract end-to-end.
}

#[test]
fn instance_restart_with_handle_keeps_pending_orphan_for_retry() {
    use uenv_worker::application::recovery::recover_interrupted;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let instance = json!({
        "image":"img:1", "cluster_name":"dbox", "ttl_seconds":600,
        "user":"alice", "project":"p", "credential_ref":"credential",
        "network_policy":"restricted", "session_timeout_ms":600000,
        "resources":{"cpu_cores":1,"memory_bytes":1073741824,"process_limit":64,"disk_bytes":1073741824}
    });
    let limits = json!({"total_timeout_ms":600000,"finalize_reserve_ms":30000});
    let plan = uenv_common::validation::seal_plan(&json!({
        "episode_id":"instance-orphan","run_id":"instance-run","attempt_id":1,
        "purpose":"trajectory_collection","execution_kind":"instance_interaction",
        "seed":0,"instance":instance,"limits":limits,"tools":[],
        "required_capabilities":["local_instance.v1"],"internet_access":false,
        "deadline_at_ms":1_600_000,"scheduling_resources":instance["resources"]
    }))
    .unwrap();
    let now = 1_599_000u64;
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let dispatch = json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert!(ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap());
    let handle = json!({"env_id":"env-1","url":"docker://abc123","container_id":"abc123","provider":"local_docker"});
    ledger
        .save_instance_state("instance-orphan", 1, "ready", Some(&handle), now)
        .unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    assert_eq!(
        recover_interrupted(
            &mut ledger,
            &schema,
            &mut files,
            &uenv_worker::application::recovery::spool_directory(&temp.path().join("files"))
                .unwrap(),
            now + 10,
            &std::collections::BTreeSet::new(),
            |_| Ok(()),
        )
        .unwrap(),
        1
    );
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["cleanup_status"], "pending");
    let retries = ledger.instance_orphan_retries().unwrap();
    assert_eq!(retries.len(), 1);
    assert_eq!(retries[0].1, handle);
}

#[test]
fn prepared_completion_survives_crash_on_either_side_of_terminal_write() {
    use uenv_runtime::runtime::TrajectoryWriter;
    use uenv_worker::application::recovery::recover_interrupted;
    for terminal_written in [false, true] {
        let temp = tempfile::tempdir().unwrap();
        let schema = schema();
        let plan = fixture("execution_plan");
        let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;

        let usage = json!({"generation_count":1,"tool_call_count":0,"output_token_count":1});
        let initial = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
        let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
        let dispatch =
            json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,"consumed_usage":initial});
        let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
        ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap();
        let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
        let root = uenv_worker::application::recovery::spool_directory(&temp.path().join("files"))
            .unwrap();
        let spool = EventSpool::open(&root, &plan).unwrap();
        let result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":1,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"timeout","cleanup_status":"completed","finished_at_ms":now+10,"usage":usage});
        spool.prepare_result(&result, true).unwrap();
        if terminal_written {
            let mut trace = TrajectoryWriter::recover_partial(&plan, &schema, &root).unwrap();
            trace
                .record(
                    "terminal",
                    json!({"execution_status":"timeout","usage":usage}),
                    now + 10,
                )
                .unwrap();
        }
        recover_interrupted(
            &mut ledger,
            &schema,
            &mut files,
            &uenv_worker::application::recovery::spool_directory(&temp.path().join("files"))
                .unwrap(),
            now + 20,
            &std::collections::BTreeSet::new(),
            |_| Ok(()),
        )
        .unwrap();
        let recovered = ledger.pending_reports().unwrap().remove(0)["result"].clone();
        assert_eq!(recovered["execution_status"], "timeout");
        assert_eq!(recovered["finished_at_ms"], now + 10);
        assert_eq!(recovered["usage"], usage);
        assert!(recovered.get("error").is_none());
        let events = EventSpool::open(&root, &plan).unwrap().recover().unwrap().0;
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["kind"], "terminal");
    }
}

#[test]
fn cleanup_retry_is_durable_bounded_and_never_rewrites_result() {
    use uenv_runtime::ControlError;
    use uenv_worker::application::recovery::{recover_exhausted_cleanup, recover_interrupted};
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");

    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let make = |plan: &Value| json!({"plan":plan,"lease":uenv_server::application::lease::issue("w1", 1, now+1000).unwrap(),"remaining_timeout_ms":1000,"consumed_usage":usage});
    let path = temp.path().join("worker.db");
    let mut ledger = WorkerLedger::open(&path).unwrap();
    ledger
        .claim(&make(&plan), &schema, "w1", 1, now, 1)
        .unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    recover_interrupted(
        &mut ledger,
        &schema,
        &mut files,
        &uenv_worker::application::recovery::spool_directory(&temp.path().join("files")).unwrap(),
        now + 10,
        &std::collections::BTreeSet::new(),
        |_| Err(ControlError::new("TEST_CLEANUP_FAILED")),
    )
    .unwrap();
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["cleanup_status"], "failed");
    let mut next = plan.clone();
    next["episode_id"] = json!("another-episode");
    let mut unsigned = next.clone();
    unsigned.as_object_mut().unwrap().remove("plan_digest");
    next["plan_digest"] = json!(uenv_contracts::digest(&unsigned).unwrap());
    assert_eq!(
        ledger
            .claim(&make(&next), &schema, "w1", 1, now + 11, 1)
            .unwrap_err()
            .code,
        "WORKER_CLEANUP_PENDING"
    );
    assert_eq!(
        recover_exhausted_cleanup(&mut ledger, plan["episode_id"].as_str().unwrap(), |_| {
            panic!("automatic retries are not exhausted")
        })
        .unwrap_err()
        .code,
        "EXHAUSTED_CLEANUP_NOT_FOUND"
    );
    for expected in 0..3 {
        assert_eq!(ledger.unresolved_cleanup().unwrap()[0].1, expected);
        ledger.begin_cleanup(&plan).unwrap();
    }
    ledger.begin_cleanup(&plan).unwrap();
    drop(ledger);
    let mut ledger = WorkerLedger::open(&path).unwrap();
    assert_eq!(ledger.unresolved_cleanup().unwrap()[0].1, 3);
    assert_eq!(ledger.pending_reports().unwrap(), vec![report.clone()]);
    assert_eq!(
        recover_exhausted_cleanup(&mut ledger, "another-episode", |_| {
            panic!("must not recover an unrelated episode")
        })
        .unwrap_err()
        .code,
        "EXHAUSTED_CLEANUP_NOT_FOUND"
    );
    assert_eq!(
        recover_exhausted_cleanup(&mut ledger, plan["episode_id"].as_str().unwrap(), |_| {
            Err(ControlError::new("TEST_CLEANUP_FAILED"))
        })
        .unwrap_err()
        .code,
        "TEST_CLEANUP_FAILED"
    );
    assert_eq!(ledger.unresolved_cleanup().unwrap()[0].1, 3);
    let mut calls = 0;
    let receipt =
        recover_exhausted_cleanup(&mut ledger, plan["episode_id"].as_str().unwrap(), |saved| {
            assert_eq!(saved, &plan);
            calls += 1;
            Ok(())
        })
        .unwrap();
    assert_eq!(calls, 1);
    assert_eq!(receipt["cleanup_completed"], true);
    assert!(ledger.unresolved_cleanup().unwrap().is_empty());
    assert_eq!(ledger.pending_reports().unwrap(), vec![report]);
    assert!(
        ledger
            .claim(&make(&next), &schema, "w1", 1, now + 12, 1)
            .unwrap()
    );
}

#[test]
fn budget_rejected_dispatch_can_be_cancelled_without_executing() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let dispatch = json!({"plan":plan,"lease":lease,
        "remaining_timeout_ms":plan["limits"]["total_timeout_ms"].as_u64().unwrap()+13,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    assert_eq!(
        ledger
            .claim(&dispatch, &schema, "w1", 1, now, 1)
            .unwrap_err()
            .code,
        "DISPATCH_BUDGET_INCREASED"
    );
    assert!(
        ledger
            .abort_unclaimed(&dispatch, &schema, "other", 1, now)
            .is_err()
    );
    assert!(
        ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 2, now)
            .is_err()
    );
    assert!(
        ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now)
            .unwrap()
    );
    assert!(
        !ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now)
            .unwrap()
    );
    assert!(ledger.unfinished().unwrap().is_empty());
    let reports = ledger.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
    assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
    assert!(reports[0]["result"].get("trajectory_ref").is_none());
}

#[test]
fn abort_before_claim_reports_once_and_releases_only_after_server_acceptance() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let p = fixture("execution_plan");
    let now = p["deadline_at_ms"].as_u64().unwrap() - 1000;

    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit(&fixture("batch_request"), &schema, &|_, _| Ok(p.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":p["required_capabilities"],"datasets":[p["resolved_dataset"]],"components":[p["dataset_package"],p["agent"]["implementation"],p["backend"]["implementation"]],"resource_capacity":p["backend"]["resources"]});
    let dispatch = server
        .dispatch(p["episode_id"].as_str().unwrap(), &worker, 1, now, 100)
        .unwrap();
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    let mut forged = dispatch.clone();
    forged["lease"]["worker_id"] = json!("a".repeat(64));
    assert!(
        ledger
            .abort_unclaimed(&forged, &schema, "w1", 1, now + 200)
            .is_err()
    );
    assert!(
        ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now + 200)
            .unwrap()
    );
    assert!(
        !ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now + 201)
            .unwrap()
    );
    assert!(ledger.unfinished().unwrap().is_empty());
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["execution_status"], "timeout");
    assert!(report["result"].get("trajectory_ref").is_none());
    server.verify_report_worker("w1", &report).unwrap();
    server.accept_result(&report, &schema, now + 202).unwrap();
    server.accept_result(&report, &schema, now + 203).unwrap();
    ledger.acknowledge(&report).unwrap();
    assert!(ledger.pending_reports().unwrap().is_empty());
}

#[test]
fn late_attempt_abort_does_not_cancel_another_attempt() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let p = fixture("execution_plan");
    let now = p["deadline_at_ms"].as_u64().unwrap() - 1000;

    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let d = json!({"plan":p,"lease":lease,"remaining_timeout_ms":1000,"consumed_usage":usage});
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    ledger.claim(&d, &schema, "w1", 1, now, 1).unwrap();
    assert!(
        !ledger
            .abort_unclaimed(&d, &schema, "w1", 1, now + 1)
            .unwrap()
    );
    let id = p["episode_id"].as_str().unwrap();
    assert!(ledger.is_attempt_cancelled(id, 1).unwrap());
    assert!(!ledger.is_attempt_cancelled(id, 2).unwrap());
    assert!(!ledger.is_cancelled(id).unwrap());
}

#[test]
fn dispatched_deadline_is_terminal_but_retains_cleanup_and_accepts_late_evidence() {
    for cancel in [false, true] {
        let temp = tempfile::tempdir().unwrap();
        let schema = schema();
        let plan = fixture("execution_plan");
        let deadline = plan["deadline_at_ms"].as_u64().unwrap();
        let path = temp.path().join("server.db");
        let mut server = EpisodeRepository::open(&path, 10).unwrap();
        server
            .submit(&fixture("batch_request"), &schema, &|_, _| Ok(plan.clone()))
            .unwrap();
        let worker = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:1","capacity":1,
            "capabilities":plan["required_capabilities"],
            "datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
            "resource_capacity":plan["backend"]["resources"]});
        server.register_worker(&worker).unwrap();

        let dispatch = server
            .dispatch(
                plan["episode_id"].as_str().unwrap(),
                &worker,
                1,
                deadline - 1000,
                1000,
            )
            .unwrap();
        if cancel {
            server
                .cancel_run(plan["run_id"].as_str().unwrap(), deadline - 500)
                .unwrap();
        }
        assert_eq!(
            server.next_scheduling_wakeup(deadline - 1).unwrap(),
            Some(deadline)
        );
        assert_eq!(server.expire_deadlines(deadline).unwrap(), 1);
        assert_eq!(server.expire_deadlines(deadline + 1).unwrap(), 0);
        let terminal = server
            .results(plan["run_id"].as_str().unwrap())
            .unwrap()
            .remove(0);
        schema.validate("EpisodeResult", &terminal).unwrap();
        assert_eq!(
            terminal["execution_status"],
            if cancel { "cancelled" } else { "timeout" }
        );
        assert_eq!(terminal["cleanup_status"], "pending");
        assert_eq!(
            server.workers().unwrap()[0]["reservations"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
        drop(server);
        let mut server = EpisodeRepository::open(&path, 10).unwrap();
        assert!(server.assigned("w1").unwrap()[0].1); // replay abort, never execute again
        let mut worker = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
        worker
            .abort_unclaimed(&dispatch, &schema, "w1", 1, deadline + 10)
            .unwrap();
        let report = worker.pending_reports().unwrap().remove(0);
        server
            .accept_result(&report, &schema, deadline + 11)
            .unwrap();
        server
            .accept_result(&report, &schema, deadline + 12)
            .unwrap();
        assert!(server.is_report_accepted(&report).unwrap());
        assert!(server.assigned("w1").unwrap().is_empty());
        assert!(
            server.workers().unwrap()[0]["reservations"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        assert_eq!(
            server.results(plan["run_id"].as_str().unwrap()).unwrap(),
            vec![terminal]
        );
        assert_eq!(
            server
                .result_events(&json!({"run_id":plan["run_id"],"limit":10}))
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            server
                .attempt_result(plan["episode_id"].as_str().unwrap(), 1)
                .unwrap(),
            report["result"]
        );
    }
}

#[test]
fn drain_waits_for_execution_result_cleanup_and_spool_acknowledgements() {
    use uenv_worker::application::recovery::recover_claimed_attempt;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;

    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let lease = uenv_server::application::lease::issue("w1", 1, now + 1000).unwrap();
    let dispatch =
        json!({"plan":plan,"lease":lease,"remaining_timeout_ms":1000,"consumed_usage":usage});
    let path = temp.path().join("worker.db");
    let mut ledger = WorkerLedger::open(&path).unwrap();
    ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap();
    assert!(!ledger.ready_to_stop().unwrap());
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let recovered = recover_claimed_attempt(
        &schema,
        &mut files,
        &uenv_worker::application::recovery::spool_directory(&temp.path().join("files")).unwrap(),
        &dispatch,
        now + 1,
        uenv_contracts::ControlError::new("MODEL_DISCONNECTED"),
        |_| Err(uenv_contracts::ControlError::new("CLEANUP_FAILED")),
    )
    .unwrap();
    assert!(!ledger.ready_to_stop().unwrap());
    ledger.finish(&recovered, &schema).unwrap();
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["cleanup_status"], "failed");
    ledger.acknowledge(&report).unwrap();
    assert!(!ledger.ready_to_stop().unwrap());
    ledger.begin_cleanup(&plan).unwrap();
    ledger.complete_cleanup(&plan).unwrap();
    assert!(!ledger.ready_to_stop().unwrap());
    let cleanup = ledger.pending_cleanups().unwrap().remove(0);
    ledger.acknowledge_cleanup(&cleanup).unwrap();
    assert!(!ledger.ready_to_stop().unwrap());
    ledger.mark_spool_cleared(&plan).unwrap();
    assert!(ledger.ready_to_stop().unwrap());
}

#[test]
fn exhausted_cleanup_recovery_refuses_live_attempts() {
    use uenv_worker::application::recovery::recover_exhausted_cleanup;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let dispatch = json!({"plan":plan,
        "lease":uenv_server::application::lease::issue("w1", 1, now+1000).unwrap(),
        "remaining_timeout_ms":1000,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    ledger.claim(&dispatch, &schema, "w1", 1, now, 1).unwrap();
    assert_eq!(
        recover_exhausted_cleanup(&mut ledger, plan["episode_id"].as_str().unwrap(), |_| {
            panic!("a live Worker must not be recovered")
        })
        .unwrap_err()
        .code,
        "WORKER_RECOVERY_BUSY"
    );
    assert_eq!(ledger.unfinished().unwrap(), vec![dispatch]);
}

#[test]
fn instance_abort_before_claim_reports_and_releases_without_dataset_identity() {
    for expired in [false, true] {
        let temp = tempfile::tempdir().unwrap();
        let schema = ContractSchema::bundled();
        let instance = json!({
            "image":"img:1", "cluster_name":"dbox", "ttl_seconds":600,
            "user":"alice", "project":"p", "credential_ref":"credential",
            "network_policy":"restricted", "session_timeout_ms":600000,
            "resources":{"cpu_cores":1,"memory_bytes":1073741824,"process_limit":64,"disk_bytes":1073741824}
        });
        let limits = json!({"total_timeout_ms":600000,"finalize_reserve_ms":30000});
        let batch = json!({
            "run_spec":{"schema_version":"vnext.3","run_id":"instance-run",
                "purpose":"trajectory_collection","execution_kind":"instance_interaction",
                "instance":instance,"limits":limits,"trajectory_retention_days":7,
                "retry":{"max_attempts":1,"initial_backoff_ms":500,"max_backoff_ms":5000}},
            "batch_id":"instance-batch","episodes":[{"episode_id":"instance-episode",
                "request_id":"instance-request","batch_id":"instance-batch","sample_index":0,"seed":0}]
        });
        let plan = uenv_common::validation::seal_plan(&json!({
            "episode_id":"instance-episode","run_id":"instance-run","attempt_id":1,
            "purpose":"trajectory_collection","execution_kind":"instance_interaction",
            "seed":0,"instance":instance,"limits":limits,"tools":[],
            "required_capabilities":[],"internet_access":false,"deadline_at_ms":1600000,
            "scheduling_resources":instance["resources"]
        }))
        .unwrap();
        let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
        server
            .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
            .unwrap();
        let worker = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:19100",
            "capacity":1,"capabilities":[],"datasets":[],"components":[],
            "resource_capacity":instance["resources"]});
        server.register_worker(&worker).unwrap();
        server
            .heartbeat_worker(
                &json!({"worker_id":"w1","timestamp_ms":1599000,
            "available_slots":1,"preparation_ready":true,"active_leases":[],"draining":false}),
                1599000,
            )
            .unwrap();
        server
            .reserve_waiting(
                uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
                false,
                false,
                0.15,
                1,
                1599000,
                100,
            )
            .unwrap();
        let dispatch = server.assigned("w1").unwrap().remove(0).0;
        let now = if expired { 1599200 } else { 1599001 };
        let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
        assert!(
            ledger
                .abort_unclaimed(&dispatch, &schema, "w1", 1, now)
                .unwrap()
        );
        assert!(
            !ledger
                .abort_unclaimed(&dispatch, &schema, "w1", 1, now + 1)
                .unwrap()
        );
        assert!(ledger.unfinished().unwrap().is_empty());
        let report = ledger.pending_reports().unwrap().remove(0);
        let result = &report["result"];
        assert_eq!(result["execution_kind"], "instance_interaction");
        assert_eq!(
            result["execution_status"],
            if expired { "timeout" } else { "cancelled" }
        );
        assert_eq!(result["cleanup_status"], "completed");
        assert!(result.get("dataset").is_none() && result.get("sample_id").is_none());
        schema.validate("EpisodeResult", result).unwrap();
        server.verify_report_worker("w1", &report).unwrap();
        server.accept_result(&report, &schema, now + 2).unwrap();
        server.accept_result(&report, &schema, now + 3).unwrap();
        ledger.acknowledge(&report).unwrap();
        assert!(ledger.pending_reports().unwrap().is_empty());
        let db = rusqlite::Connection::open(temp.path().join("server.db")).unwrap();
        let released: Option<u64> = db
            .query_row(
                "SELECT released_at_ms FROM dispatches WHERE episode_id=?",
                ["instance-episode"],
                |row| row.get(0),
            )
            .unwrap();
        assert!(
            released.is_some(),
            "accepted cleanup must release the original reservation"
        );
    }
}

#[test]
fn legacy_profile_dispatch_roundtrips_and_aborts_with_original_lease() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let p = fixture("execution_plan");
    let now = p["deadline_at_ms"].as_u64().unwrap() - 1000;

    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    server
        .submit(&fixture("batch_request"), &schema, &|_, _| Ok(p.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":p["required_capabilities"],"datasets":[p["resolved_dataset"]],"components":[p["dataset_package"],p["agent"]["implementation"],p["backend"]["implementation"]],"resource_capacity":p["backend"]["resources"]});
    let mut dispatch = server
        .dispatch(p["episode_id"].as_str().unwrap(), &worker, 1, now, 100)
        .unwrap();
    dispatch["scheduling_estimate"] = json!({"resources":p["backend"]["resources"],
        "source":"online_profile_provisional","profile_version":1});
    let wire: uenv_contracts::protocol::DispatchRequest =
        uenv_contracts::wire::from_json("DispatchRequest", &dispatch, &schema).unwrap();
    assert_eq!(
        uenv_contracts::wire::to_json("DispatchRequest", &wire, &schema).unwrap(),
        dispatch
    );
    let mut unknown = dispatch.clone();
    unknown["scheduling_estimate"]["source"] = json!("unrecognized_source");
    assert!(
        uenv_contracts::wire::from_json::<uenv_contracts::protocol::DispatchRequest>(
            "DispatchRequest",
            &unknown,
            &schema
        )
        .is_err()
    );
    let mut ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    let mut forged = dispatch.clone();
    forged["lease"]["worker_id"] = json!("a".repeat(64));
    assert!(
        ledger
            .abort_unclaimed(&forged, &schema, "w1", 1, now + 200)
            .is_err()
    );
    assert!(
        ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now + 200)
            .unwrap()
    );
    assert!(
        !ledger
            .abort_unclaimed(&dispatch, &schema, "w1", 1, now + 201)
            .unwrap()
    );
    assert!(ledger.unfinished().unwrap().is_empty());
    let report = ledger.pending_reports().unwrap().remove(0);
    assert_eq!(report["result"]["execution_status"], "timeout");
    assert!(report["result"].get("trajectory_ref").is_none());
    server.verify_report_worker("w1", &report).unwrap();
    server.accept_result(&report, &schema, now + 202).unwrap();
    server.accept_result(&report, &schema, now + 203).unwrap();
    ledger.acknowledge(&report).unwrap();
    assert!(ledger.pending_reports().unwrap().is_empty());
}

#[test]
fn completed_preparation_replays_without_repeating_or_accepting_stale_work() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("preparation-outbox.db");
    let ledger = WorkerLedger::open(&path).unwrap();
    let request = json!({"preparation_id":"fixed-content","worker_id":"w","worker_instance":"boot","generation":2});
    let mut report = request.clone();
    report["state"] = json!("failed");
    report["error_code"] = json!("NATIVE_PROFILE_NOT_VERIFIED");
    ledger.save_preparation(&request, &report).unwrap();
    ledger.acknowledge_preparation(&report).unwrap();
    drop(ledger);
    let ledger = WorkerLedger::open(&path).unwrap();
    assert!(ledger.replay_preparation(&request).unwrap());
    assert_eq!(ledger.preparation_reports().unwrap(), vec![report]);
    let mut stale = request.clone();
    stale["generation"] = json!(1);
    assert!(ledger.replay_preparation(&stale).unwrap());
    let mut newer = request;
    newer["generation"] = json!(3);
    assert!(!ledger.replay_preparation(&newer).unwrap());
}

#[test]
fn paused_ack_releases_source_ledger_but_preserves_a_concurrent_resume() {
    use uenv_common::ports::{Clock, SystemClock};
    use uenv_worker::application::{
        checkpoint::CheckpointStore, episode_service::WorkerEpisodeService,
    };
    for resume_first in [false, true] {
        let temp = tempfile::tempdir().unwrap();
        let schema = Arc::new(schema());
        let now = SystemClock.unix_time_ms();
        let mut plan = fixture("execution_plan");
        plan["deadline_at_ms"] = json!(now + 120_000);
        let plan = uenv_common::validation::seal_plan(&plan).unwrap();
        let id = plan["episode_id"].as_str().unwrap();
        let epoch = format!("{id}:a1");
        let files = temp.path().join("files");
        let ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
        let store = CheckpointStore::open(&temp.path().join("worker.db"), &files).unwrap();
        let registration = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:19100","capacity":1,
            "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],
            "components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
            "resource_capacity":plan["backend"]["resources"]});
        let service = Arc::new(
            WorkerEpisodeService::new(schema.clone(), registration, 1, ledger, files)
                .unwrap()
                .with_checkpoint_store(store.clone()),
        );
        let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
        let dispatch = |plan: &Value| json!({"plan":plan,"lease":uenv_server::application::lease::issue("w1",1,now+120_000).unwrap(),"remaining_timeout_ms":120000,"consumed_usage":usage});
        let manifest=store.sink(id,&epoch,1,"fixture-lease").commit_checkpoint(&json!({"version":uenv_runtime::checkpoint::CHECKPOINT_STATE_VERSION,
            "episode_id":id,"epoch":epoch,"attempt_id":1,"plan_digest":uenv_runtime::checkpoint::plan_digest(&plan).unwrap(),
            "next_operation_seq":0,"next_generation_index":0,"usage":usage,"seed":0,"current_observation":{},"pending_operation":null}),None).unwrap();
        let paused = json!({"run_id":plan["run_id"],"episode_id":id,"attempt_id":1,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],
            "execution_status":"paused","cleanup_status":"completed","finished_at_ms":now,"usage":usage,"checkpoint":manifest});
        service
            .execute(&dispatch(&plan), &schema, |_| Ok(paused), |_| Ok(()))
            .unwrap();
        let report = service.pending_reports().unwrap().remove(0);
        let candidate = store.resume_candidate(id).unwrap().unwrap();
        // A failed/absent acknowledgement cannot release local recovery state.
        let mut forged = report.clone();
        forged["lease"]["worker_id"] = json!("wrong");
        assert!(service.acknowledge(&forged).is_err());
        assert!(store.resume_candidate(id).unwrap().is_some());
        if resume_first {
            let mut next = plan.clone();
            next["attempt_id"] = json!(2);
            next["checkpoint_resume"] =
                json!({"manifest":candidate.manifest,"state":candidate.state});
            let next = uenv_common::validation::seal_plan(&next).unwrap();
            let next_dispatch = dispatch(&next);
            let (entered, wait_entered) = std::sync::mpsc::channel();
            let (release, wait_release) = std::sync::mpsc::channel();
            let worker = service.clone();
            let cp = store.clone();
            let schemas = schema.clone();
            let running = std::thread::spawn(move || {
                worker.execute(&next_dispatch,&schemas,|_|{
                cp.import_resume(&next).unwrap();
                entered.send(()).unwrap();
                wait_release.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
                Ok(json!({"run_id":next["run_id"],"episode_id":next["episode_id"],"attempt_id":2,
                    "dataset":next["task"]["dataset"],"sample_id":next["task"]["sample_id"],
                    "execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":now,"usage":next_dispatch["consumed_usage"]}))
            },|_|Ok(()))
            });
            wait_entered
                .recv_timeout(std::time::Duration::from_secs(5))
                .unwrap();
            service.acknowledge(&report).unwrap();
            assert!(
                store.resume_candidate(id).unwrap().is_some(),
                "ack must not erase an admitted resume"
            );
            release.send(()).unwrap();
            running.join().unwrap().unwrap();
            assert!(store.resume_candidate(id).unwrap().is_none());
        } else {
            service.acknowledge(&report).unwrap();
            assert!(store.resume_candidate(id).unwrap().is_none());
            assert!(service.pending_reports().unwrap().is_empty());
        }
    }
}

#[test]
fn local_resource_rejection_rolls_back_claim_and_idempotent_replay_skips_readmission() {
    let tmp = tempfile::tempdir().unwrap();
    let schema = schema();
    let plan = fixture("execution_plan");
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
    let make = |id: &str| {
        let mut next = plan.clone();
        next["episode_id"] = json!(id);
        let next = uenv_common::validation::seal_plan(&next).unwrap();
        json!({"plan":next,"lease":uenv_server::application::lease::issue("w1",1,now+1000).unwrap(),"remaining_timeout_ms":1000,
            "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},"admission_mode":"resources",
            "scheduling_estimate":{"resources":plan["backend"]["resources"],"source":"platform_default","profile_version":0}})
    };
    let mut ledger = WorkerLedger::open(&tmp.path().join("worker.db")).unwrap();
    let first = make("first");
    let second = make("second");
    assert!(
        ledger
            .claim_checked(&first, &schema, "w1", 1, now, 1, |active| {
                assert!(active.is_empty());
                Ok(())
            })
            .unwrap()
    );
    let error = ledger
        .claim_checked(&second, &schema, "w1", 1, now, 1, |active| {
            assert_eq!(active.len(), 1);
            assert_eq!(active[0], first);
            Err(uenv_contracts::ControlError::new(
                "WORKER_RESOURCE_REJECTED",
            ))
        })
        .unwrap_err();
    assert_eq!(error.code, "WORKER_RESOURCE_REJECTED");
    assert_eq!(ledger.unfinished().unwrap().len(), 1);
    assert!(
        !ledger
            .claim_checked(&first, &schema, "w1", 1, now, 1, |_| panic!(
                "replay must not be re-admitted"
            ))
            .unwrap()
    );
    assert!(
        ledger
            .claim_checked(&second, &schema, "w1", 1, now, 1, |_| Ok(()))
            .unwrap()
    );
}
