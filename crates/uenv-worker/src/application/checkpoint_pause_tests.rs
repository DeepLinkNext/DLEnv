use super::*;
use crate::application::checkpoint::CheckpointStore;
use serde_json::json;

fn setup() -> (tempfile::TempDir, Arc<WorkerEpisodeService>, Value) {
    let temp = tempfile::tempdir().unwrap();
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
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
    let mut plan: Value = serde_json::from_slice(
        &std::fs::read(root.join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"))
            .unwrap(),
    )
    .unwrap();
    plan["deadline_at_ms"] = json!(SystemClock.unix_time_ms() + 120_000);
    let plan = uenv_common::validation::seal_plan(&plan).unwrap();
    let registration = json!({"worker_id":"w1","endpoint":"http://127.0.0.1:19110","capacity":1,
        "capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],
        "components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
        "resource_capacity":plan["backend"]["resources"]});
    let usage = json!({"generation_count":0,"tool_call_count":0,"output_token_count":0});
    let dispatch = json!({"plan":plan,"lease":{"lease_id":"pause-test","worker_id":"w1","epoch":1,
        "expires_at_ms":plan["deadline_at_ms"]},"remaining_timeout_ms":120000,"consumed_usage":usage});
    let files = temp.path().join("files");
    let store = CheckpointStore::open(&temp.path().join("checkpoints.db"), &files).unwrap();
    let service = WorkerEpisodeService::new(
        Arc::new(schema),
        registration,
        1,
        WorkerLedger::open(&temp.path().join("worker.db")).unwrap(),
        files,
    )
    .unwrap()
    .with_checkpoint_store(store);
    (temp, Arc::new(service), dispatch)
}

fn claim(service: &WorkerEpisodeService, ledger: &mut WorkerLedger, dispatch: &Value) {
    assert!(
        ledger
            .claim(
                dispatch,
                &service.schema,
                "w1",
                1,
                SystemClock.unix_time_ms(),
                1
            )
            .unwrap()
    );
}

fn requested(service: &WorkerEpisodeService, dispatch: &Value) -> bool {
    service
        .checkpoint_store()
        .unwrap()
        .pause_requested(
            dispatch["plan"]["episode_id"].as_str().unwrap(),
            dispatch["plan"]["attempt_id"].as_u64().unwrap(),
            dispatch["lease"]["lease_id"].as_str().unwrap(),
        )
        .unwrap()
}

fn finish_result(service: &WorkerEpisodeService, dispatch: &Value, paused: bool) -> Value {
    let plan = &dispatch["plan"];
    let mut result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],
        "dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],
        "execution_status":if paused {"paused"} else {"cancelled"},"cleanup_status":"completed",
        "finished_at_ms":SystemClock.unix_time_ms(),"usage":dispatch["consumed_usage"]});
    if paused {
        let id = plan["episode_id"].as_str().unwrap();
        let epoch = format!("{id}:a1");
        result["checkpoint"] = service.checkpoint_store().unwrap().sink(id, &epoch, plan["attempt_id"].as_u64().unwrap(), dispatch["lease"]["lease_id"].as_str().unwrap()).commit_checkpoint(
            &json!({"version":uenv_runtime::checkpoint::CHECKPOINT_STATE_VERSION,"episode_id":id,"epoch":epoch,
                "attempt_id":1,"plan_digest":uenv_runtime::checkpoint::plan_digest(plan).unwrap(),
                "next_operation_seq":0,"next_generation_index":0,"usage":dispatch["consumed_usage"],
                "seed":0,"current_observation":{},"pending_operation":null}), None).unwrap();
    }
    result
}

#[test]
fn pause_fences_full_accepted_command_and_ignores_unknown_attempts() {
    let (_temp, service, dispatch) = setup();
    service.request_pause(&dispatch).unwrap();
    assert!(!requested(&service, &dispatch));
    claim(&service, &mut service.ledger.lock().unwrap(), &dispatch);
    for (field, value, expected) in [
        ("worker_id", json!("another"), "WORKER_IDENTITY_MISMATCH"),
        ("epoch", json!(2), "STALE_LEASE"),
        ("lease_id", json!("another"), "DISPATCH_IDENTITY_CONFLICT"),
    ] {
        let mut forged = dispatch.clone();
        forged["lease"][field] = value;
        assert_eq!(service.request_pause(&forged).unwrap_err().code, expected);
    }
    let mut forged = dispatch.clone();
    forged["consumed_usage"]["generation_count"] = json!(1);
    assert_eq!(
        service.request_pause(&forged).unwrap_err().code,
        "DISPATCH_IDENTITY_CONFLICT"
    );
    assert!(!requested(&service, &dispatch));
    service.request_pause(&dispatch).unwrap();
    service.request_pause(&dispatch).unwrap();
    assert!(requested(&service, &dispatch));
}

#[test]
fn pause_waiting_on_finish_cannot_recreate_terminal_or_paused_state() {
    for paused in [false, true] {
        let (_temp, service, dispatch) = setup();
        claim(&service, &mut service.ledger.lock().unwrap(), &dispatch);
        service.request_pause(&dispatch).unwrap();
        let result = finish_result(&service, &dispatch, paused);
        let mut ledger = service.ledger.lock().unwrap();
        let worker = service.clone();
        let incoming = dispatch.clone();
        let (ready, waiting) = std::sync::mpsc::channel();
        let (completed, completion) = std::sync::mpsc::channel();
        let late_pause = std::thread::spawn(move || {
            ready.send(()).unwrap();
            completed.send(worker.request_pause(&incoming)).unwrap();
        });
        waiting.recv_timeout(Duration::from_secs(5)).unwrap();
        assert!(
            matches!(
                completion.recv_timeout(Duration::from_millis(100)),
                Err(std::sync::mpsc::RecvTimeoutError::Timeout)
            ),
            "pause must serialize with finish"
        );
        // Deterministically hold the finish lock across result and cleanup;
        // the concurrent request can only inspect the ledger after both.
        ledger.finish(&result, &service.schema).unwrap();
        service.after_finish(&result);
        assert!(!requested(&service, &dispatch));
        drop(ledger);
        completion
            .recv_timeout(Duration::from_secs(5))
            .unwrap()
            .unwrap();
        late_pause.join().unwrap();
        assert!(!requested(&service, &dispatch));
        service.request_pause(&dispatch).unwrap();
        assert!(!requested(&service, &dispatch));
    }
}

#[test]
fn stale_pause_cannot_pause_a_resumed_attempt() {
    let (_temp, service, dispatch) = setup();
    let store = service.checkpoint_store().unwrap();
    let id = dispatch["plan"]["episode_id"].as_str().unwrap();
    claim(&service, &mut service.ledger.lock().unwrap(), &dispatch);
    let result = finish_result(&service, &dispatch, true);
    let checkpoint = store.resume_candidate(id).unwrap().unwrap();
    let mut next = dispatch.clone();
    next["plan"]["attempt_id"] = json!(2);
    next["plan"]["checkpoint_resume"] =
        json!({"manifest":checkpoint.manifest,"state":checkpoint.state});
    next["plan"] = uenv_common::validation::seal_plan(&next["plan"]).unwrap();
    next["lease"]["lease_id"] = json!("pause-test-resumed");
    {
        let mut ledger = service.ledger.lock().unwrap();
        ledger.finish(&result, &service.schema).unwrap();
        service.after_finish(&result);
        claim(&service, &mut ledger, &next);
    }
    service.request_pause(&dispatch).unwrap();
    assert!(!requested(&service, &dispatch));
    service.request_pause(&next).unwrap();
    assert!(requested(&service, &next));
    // A delayed prior-attempt request neither sets nor clears current intent.
    service.request_pause(&dispatch).unwrap();
    assert!(requested(&service, &next));
}

#[test]
fn paused_finish_crash_and_late_ack_preserve_new_intent_and_terminal_cleanup_retries() {
    let (temp, service, dispatch) = setup();
    let id = dispatch["plan"]["episode_id"].as_str().unwrap();
    claim(&service, &mut service.ledger.lock().unwrap(), &dispatch);
    service.request_pause(&dispatch).unwrap();
    let paused = finish_result(&service, &dispatch, true);
    // Crash after durable finish but before after_finish clears the old intent.
    service
        .ledger
        .lock()
        .unwrap()
        .finish(&paused, &service.schema)
        .unwrap();
    let schema = service.schema.clone();
    let registration = service.registration.clone();
    let files = service.files.clone();
    drop(service);
    let store = CheckpointStore::open(&temp.path().join("checkpoints.db"), &files).unwrap();
    let service = WorkerEpisodeService::new(
        schema,
        registration,
        1,
        WorkerLedger::open(&temp.path().join("worker.db")).unwrap(),
        files,
    )
    .unwrap()
    .with_checkpoint_store(store.clone());
    assert!(requested(&service, &dispatch));
    let old_report = service.pending_reports().unwrap().remove(0);
    let candidate = store.resume_candidate(id).unwrap().unwrap();
    let mut next = dispatch.clone();
    next["plan"]["attempt_id"] = json!(2);
    next["plan"]["checkpoint_resume"] =
        json!({"manifest":candidate.manifest,"state":candidate.state});
    next["plan"] = uenv_common::validation::seal_plan(&next["plan"]).unwrap();
    next["lease"]["lease_id"] = json!("lease-resumed");
    claim(&service, &mut service.ledger.lock().unwrap(), &next);
    assert!(
        !requested(&service, &next),
        "consumed old pause must not follow the checkpoint epoch"
    );
    service.request_pause(&next).unwrap();
    store.import_resume(&next["plan"]).unwrap();
    assert!(
        store
            .claim_resume(
                id,
                &candidate.epoch,
                candidate.manifest["generation"].as_u64().unwrap(),
                2,
                SystemClock.unix_time_ms()
            )
            .unwrap()
    );
    assert!(requested(&service, &next));
    service.acknowledge(&old_report).unwrap();
    assert!(
        requested(&service, &next),
        "old ACK must not consume a newer intent"
    );

    // A temporary checkpoint DB failure must leave the terminal outbox pending
    // and be retried by the existing ACK path, without reexecuting the task.
    let db = rusqlite::Connection::open(temp.path().join("checkpoints.db")).unwrap();
    db.execute_batch(
        "CREATE TRIGGER reject_pause_cleanup BEFORE DELETE ON pause_requests
        BEGIN SELECT RAISE(FAIL,'test cleanup failure'); END;",
    )
    .unwrap();
    let terminal = finish_result(&service, &next, false);
    {
        let mut ledger = service.ledger.lock().unwrap();
        ledger.finish(&terminal, &service.schema).unwrap();
        service.after_finish(&terminal);
    }
    let report = service.pending_reports().unwrap().remove(0);
    assert_eq!(
        service.acknowledge(&report).unwrap_err().code,
        "CHECKPOINT_STORE_FAILED"
    );
    assert_eq!(service.pending_reports().unwrap(), vec![report.clone()]);
    assert!(requested(&service, &next));
    db.execute_batch("DROP TRIGGER reject_pause_cleanup;")
        .unwrap();
    service.acknowledge(&report).unwrap();
    assert!(service.pending_reports().unwrap().is_empty());
    assert!(!requested(&service, &next));
    assert!(store.resume_candidate(id).unwrap().is_none());
}
