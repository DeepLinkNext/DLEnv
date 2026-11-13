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
fn result_storage_reserves_before_grant_and_refunds_only_verified_reclamation() {
    use sha2::Digest;
    use uenv_common::storage::StorageAccess;
    use uenv_server::application::trajectory_retention::prune_results;
    use uenv_server::domain::run_management::RunManagementRepository;
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let db = temp.path().join("server.db");
    let root = temp.path().join("files");
    let mut server = EpisodeRepository::open(&db, 10).unwrap();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let run = plan["run_id"].as_str().unwrap();
    let id = plan["episode_id"].as_str().unwrap();
    let policy = json!({"max_pending_runs":32,"max_queued_episodes":256,"max_running_episodes":8,"max_preparing_episodes":2,"max_upload_bytes":1024,"max_stored_bytes":4096,"max_transfers":2,"max_result_bytes":10,"result_retention_days":1});
    server
        .workspace_quota(&json!({"workspace_id":"space","policy":policy}))
        .unwrap();
    server.register_managed("run",&json!({"run_id":run,"name":"storage","purpose":"evaluation","planned_episodes":1,"dataset_package":batch["run_spec"]["dataset_package"],"datasets":[plan["task"]["dataset"]],"workspace_id":"space","submitted_by":"user"}),1).unwrap();
    server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let dispatch = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    let digest = format!("sha256:{:x}", sha2::Sha256::digest(b"12345678"));
    let reference = json!({"uri":format!("uenv-file://{digest}"),"digest":digest,"size_bytes":8,"media_type":"application/octet-stream"});
    let mut request =
        json!({"episode_id":id,"attempt_id":1,"lease":dispatch["lease"],"artifact_ref":reference});
    assert!(
        server
            .reserve_attempt_file("other-worker", &request)
            .is_err()
    );
    server.reserve_attempt_file("w1", &request).unwrap();
    server.reserve_attempt_file("w1", &request).unwrap();
    assert_eq!(
        server
            .workspace_quota(&json!({"workspace_id":"space"}))
            .unwrap()["result_charged_bytes"],
        8
    );
    assert!(
        !server
            .attempt_file_references(id, 1)
            .unwrap()
            .contains(&uenv_contracts::canonical_bytes(&reference).unwrap())
    );
    let mut files = LocalFileStore::open(&root).unwrap();
    let mut upload = files.begin_upload(&reference).unwrap();
    upload.write_chunk(b"12345678").unwrap();
    upload.finish().unwrap();
    server.grant_attempt_file("w1", &request).unwrap();
    let blocked = json!({"uri":"blob","digest":format!("sha256:{}","a".repeat(64)),"size_bytes":3,"media_type":"application/octet-stream"});
    request["artifact_ref"] = blocked;
    assert_eq!(
        server
            .reserve_attempt_file("w1", &request)
            .unwrap_err()
            .code,
        "WORKSPACE_RESULT_STORAGE_QUOTA"
    );
    let protected = files.put_json(&json!(0)).unwrap();
    request["artifact_ref"] = protected.clone();
    server.grant_attempt_file("w1", &request).unwrap();
    server.record_input_file(&protected).unwrap();
    let orphan_digest = format!("sha256:{:x}", sha2::Sha256::digest(b"z"));
    request["artifact_ref"] = json!({"uri":format!("uenv-file://{orphan_digest}"),"digest":orphan_digest,"size_bytes":1,"media_type":"application/octet-stream"});
    server.reserve_attempt_file("w1", &request).unwrap(); // upload interrupted before durable bytes
    let access = StorageAccess::service(&root).unwrap();
    uenv_server::infrastructure::storage_binding::bind_server(
        &access,
        &server.storage_identity().unwrap(),
    )
    .unwrap();
    assert!(prune_results(&server, &root, now + 90_000_000, false).is_err());
    drop(access);
    drop(files);
    assert_eq!(
        prune_results(&server, &root, now + 90_000_000, false)
            .unwrap_err()
            .code,
        "UNRELEASED_ATTEMPTS_BLOCK_MAINTENANCE"
    );
    let result = json!({"run_id":run,"episode_id":id,"attempt_id":1,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"timeout","cleanup_status":"completed","finished_at_ms":now+10,"final_answer":[{"kind":"artifact","artifact":reference}],"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    server
        .accept_result(
            &json!({"lease":dispatch["lease"],"result":result}),
            &schema,
            now + 10,
        )
        .unwrap();
    let expires = server.result_files_expires_at(id, 1).unwrap().unwrap();
    drop(server);
    let server = EpisodeRepository::open(&db, 10).unwrap();
    let app = uenv_server::application::episode_service::EpisodeApplication::new(
        std::sync::Arc::new(schema),
        Default::default(),
        Default::default(),
        vec![],
        server,
        root.clone(),
    )
    .unwrap();
    let query = json!({"episode_id":id,"attempt_id":1,"artifact_ref":reference});
    let mut bytes = Vec::new();
    app.open_result_file_at(&query, expires - 1)
        .unwrap()
        .read_to_end(&mut bytes)
        .unwrap();
    assert_eq!(bytes, b"12345678");
    match app.open_result_file_at(&query, expires) {
        Err(error) => assert_eq!(error.code, "RESULT_FILES_EXPIRED"),
        Ok(_) => panic!("expired file was downloadable"),
    }
    drop(app);
    let server = EpisodeRepository::open(&db, 10).unwrap();
    assert_eq!(
        prune_results(&server, &root, expires - 1, false).unwrap()["candidate_files"],
        0
    );
    assert_eq!(
        prune_results(&server, &root, expires, false).unwrap()["candidate_bytes"],
        9
    );
    let hex = reference["digest"]
        .as_str()
        .unwrap()
        .strip_prefix("sha256:")
        .unwrap();
    let object = root.join("objects").join(&hex[..2]).join(hex);
    std::fs::write(&object, b"corrupted").unwrap();
    assert!(prune_results(&server, &root, expires, true).is_err());
    let mut server = server;
    assert!(
        server
            .workspace_quota(&json!({"workspace_id":"space"}))
            .unwrap()["result_charged_bytes"]
            .as_u64()
            .unwrap()
            >= 9
    );
    std::fs::write(&object, b"12345678").unwrap();
    assert_eq!(
        prune_results(&server, &root, expires, true).unwrap()["removed_files"],
        1
    );
    assert_eq!(
        prune_results(&server, &root, expires, true).unwrap()["removed_files"],
        0
    );
    assert_eq!(server.attempt_result(id, 1).unwrap(), result);
    assert_eq!(
        server
            .result_events(&json!({"run_id":run,"limit":10}))
            .unwrap()[0]["files_expires_at_ms"],
        expires
    );
    let mut server = server;
    assert_eq!(
        server
            .workspace_quota(&json!({"workspace_id":"space"}))
            .unwrap()["result_charged_bytes"],
        1
    );
    request["artifact_ref"] = reference;
    assert_eq!(
        server
            .reserve_attempt_file("w1", &request)
            .unwrap_err()
            .code,
        "RESULT_FILE_RECLAIMED"
    );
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
fn resource_sample_contract_accepts_only_positive_memory_peaks() {
    let schema = schema();
    schema
        .validate(
            "ResourceSample",
            &json!({"duration_ms":20,"memory_peak_bytes":4096,"oom_killed":false}),
        )
        .unwrap();
    assert!(
        schema
            .validate(
                "ResourceSample",
                &json!({"duration_ms":20,"memory_peak_bytes":0,"oom_killed":false})
            )
            .is_err()
    );
    assert!(schema.validate("ResourceSample", &json!({"duration_ms":20,"memory_peak_bytes":4096,"oom_killed":false,"profile_key":"untrusted"})).is_err());
}

#[test]
fn result_identity_checks_dataset_scope_and_separate_executions() {
    let schema = schema();
    let plan = fixture("execution_plan");
    let result = json!({
        "run_id": plan["run_id"], "episode_id": plan["episode_id"],
        "attempt_id": plan["attempt_id"], "dataset": plan["task"]["dataset"],
        "sample_id": plan["task"]["sample_id"], "execution_status": "timeout",
        "cleanup_status": "completed", "finished_at_ms": 1,
        "usage": {"generation_count": 0, "tool_call_count": 0, "output_token_count": 0}
    });
    uenv_common::validation::validate_result_for_plan(&result, &plan, &schema).unwrap();
    for field in ["id", "revision", "split", "subset"] {
        let mut wrong = result.clone();
        wrong["dataset"][field] = json!("other");
        assert_eq!(
            uenv_common::validation::validate_result_for_plan(&wrong, &plan, &schema)
                .unwrap_err()
                .code,
            "RESULT_IDENTITY_MISMATCH"
        );
    }
    for field in ["sample_id", "episode_id"] {
        let mut wrong = result.clone();
        wrong[field] = json!("other");
        assert_eq!(
            uenv_common::validation::validate_result_for_plan(&wrong, &plan, &schema)
                .unwrap_err()
                .code,
            "RESULT_IDENTITY_MISMATCH"
        );
    }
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
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;

    let first = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"partial"})).unwrap();
    let result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"failed", "cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":1},"error":{"code":"MODEL_DISCONNECTED","phase":"model","message":"disconnected","retryable":true}});
    let report = json!({"lease":first["lease"],"result":result});
    server.accept_result(&report, &schema, now + 2).unwrap();
    let expiry = server.trajectory_expires_at(id, 1).unwrap();
    assert_eq!(
        expiry,
        now + 2
            + batch["run_spec"]["trajectory_retention_days"]
                .as_u64()
                .unwrap()
                * 86_400_000
    );
    assert!(server.trajectory_expires_at(id, 99).is_err());
    assert!(server.is_report_accepted(&report).unwrap());
    assert!(server.results(run).unwrap().is_empty());
    assert_eq!(
        server.statuses(run).unwrap(),
        vec![(id.to_string(), "queued".to_string())]
    );
    assert_eq!(
        server
            .dispatch(id, &worker, 1, now + 100, 5000)
            .unwrap_err()
            .code,
        "RETRY_BACKOFF_ACTIVE"
    );
    let second = server.dispatch(id, &worker, 1, now + 502, 5000).unwrap();
    assert_eq!(second["plan"]["attempt_id"], 2);
    assert_eq!(second["plan"]["deadline_at_ms"], plan["deadline_at_ms"]);
    assert_eq!(second["consumed_usage"], report["result"]["usage"]);
    // A lost first ACK can be recovered even after its lease expired.
    server.accept_result(&report, &schema, now + 9000).unwrap();
    assert_eq!(server.trajectory_expires_at(id, 1).unwrap(), expiry);
    let mut changed = report;
    changed["result"]["error"]["code"] = json!("different");
    assert!(server.accept_result(&changed, &schema, now + 9000).is_err());
    assert!(server.is_report_accepted(&changed).is_err());
    assert!(server.results(run).unwrap().is_empty());
}

#[test]
fn model_permits_enforce_a_shared_hard_cap_and_survive_repository_reopen() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("model-permits.db");
    let schema = schema();
    let batch = fixture("batch_request");
    let mut plan = fixture("execution_plan");
    plan["model"]["model_service_id"] = json!("shared-models");
    plan = uenv_common::validation::seal_plan(&plan).unwrap();
    let episode_id = plan["episode_id"].as_str().unwrap().to_owned();
    let mut repository = EpisodeRepository::open(&path, 10).unwrap();
    repository
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10_000;
    let dispatch = repository
        .dispatch(&episode_id, &worker, 1, now, 5_000)
        .unwrap();
    let request = |request_id: &str| {
        json!({
            "service_id":"shared-models", "episode_id":episode_id, "attempt_id":1,
            "lease":dispatch["lease"], "request_id":request_id, "request_timeout_ms":1_000
        })
    };
    let mut exceeds_lease = request("too-long");
    exceeds_lease["request_timeout_ms"] = json!(5_001);
    assert_eq!(
        repository
            .acquire_model_permit("w1", &exceeds_lease, 4, now)
            .unwrap_err()
            .code,
        "MODEL_REQUEST_TIMEOUT_EXCEEDS_LEASE"
    );

    // Separate SQLite connections race for one slot; the IMMEDIATE transaction
    // must admit exactly one request across both connections.
    let requests = [request("generation-a"), request("generation-b")];
    let results = std::thread::scope(|scope| {
        requests
            .iter()
            .map(|value| {
                let path = path.clone();
                let value = value.clone();
                scope.spawn(move || {
                    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
                    repo.acquire_model_permit("w1", &value, 4, now).unwrap()
                })
            })
            .collect::<Vec<_>>()
            .into_iter()
            .map(|join| join.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert_eq!(
        results
            .iter()
            .filter(|result| result["granted"] == true)
            .count(),
        1
    );
    assert_eq!(
        results
            .iter()
            .filter(|result| result["granted"] == false)
            .count(),
        1
    );
    let granted_request = if results[0]["granted"] == true {
        &requests[0]
    } else {
        &requests[1]
    };
    let repeated = repository
        .acquire_model_permit("w1", granted_request, 4, now + 1)
        .unwrap();
    assert_eq!(repeated["granted"], true);
    assert_eq!(
        repeated["permit_id"],
        results
            .iter()
            .find(|value| value["granted"] == true)
            .unwrap()["permit_id"]
    );
    assert_eq!(
        repository
            .acquire_model_permit("other-worker", granted_request, 4, now + 2)
            .unwrap_err()
            .code,
        "MODEL_PERMIT_OWNERSHIP_MISMATCH"
    );
    drop(repository);

    let mut reopened = EpisodeRepository::open(&path, 10).unwrap();
    let denied = reopened
        .acquire_model_permit("w1", &request("generation-c"), 4, now + 3)
        .unwrap();
    assert_eq!(denied["granted"], false);
    let release = json!({
        "service_id":"shared-models", "episode_id":episode_id, "attempt_id":1,
        "lease":dispatch["lease"], "request_id":granted_request["request_id"],
        "permit_id":repeated["permit_id"], "outcome":"known_rejected",
        "capacity_signal":"rate_limited", "retry_after_ms":1_000
    });
    assert!(
        reopened
            .release_model_permit("w1", &release, 4, now + 4)
            .unwrap()
    );
    assert!(
        !reopened
            .release_model_permit("w1", &release, 4, now + 5)
            .unwrap()
    );
    let cooling = reopened
        .acquire_model_permit("w1", &request("generation-c"), 4, now + 6)
        .unwrap();
    assert_eq!(cooling["granted"], false);
    assert!(cooling["retry_after_ms"].as_u64().unwrap() >= 998);
    let release_for = |value: &Value, permit_id: &Value| {
        json!({
            "service_id":"shared-models", "episode_id":episode_id, "attempt_id":1,
            "lease":dispatch["lease"], "request_id":value["request_id"],
            "permit_id":permit_id, "outcome":"completed"
        })
    };
    let first_after_cooldown = request("generation-c");
    let mut granted = reopened
        .acquire_model_permit("w1", &first_after_cooldown, 4, now + 1_005)
        .unwrap();
    assert_eq!(granted["granted"], true);
    reopened
        .release_model_permit(
            "w1",
            &release_for(&first_after_cooldown, &granted["permit_id"]),
            4,
            now + 1_006,
        )
        .unwrap();
    for index in 0..9 {
        let value = request(&format!("healthy-{index}"));
        granted = reopened
            .acquire_model_permit("w1", &value, 4, now + 1_010 + index * 2)
            .unwrap();
        assert_eq!(granted["granted"], true);
        reopened
            .release_model_permit(
                "w1",
                &release_for(&value, &granted["permit_id"]),
                4,
                now + 1_011 + index * 2,
            )
            .unwrap();
    }
    let parallel_a = request("parallel-a");
    let parallel_b = request("parallel-b");
    let first_parallel = reopened
        .acquire_model_permit("w1", &parallel_a, 4, now + 1_100)
        .unwrap();
    let second_parallel = reopened
        .acquire_model_permit("w1", &parallel_b, 4, now + 1_100)
        .unwrap();
    assert_eq!(first_parallel["granted"], true);
    assert_eq!(second_parallel["granted"], true);
    let reduced = json!({
        "service_id":"shared-models", "episode_id":episode_id, "attempt_id":1,
        "lease":dispatch["lease"], "request_id":parallel_a["request_id"],
        "permit_id":first_parallel["permit_id"], "outcome":"known_rejected",
        "capacity_signal":"rate_limited", "retry_after_ms":10
    });
    reopened
        .release_model_permit("w1", &reduced, 4, now + 1_101)
        .unwrap();
    assert_eq!(
        reopened
            .acquire_model_permit("w1", &request("after-reduction"), 4, now + 1_102)
            .unwrap()["granted"],
        false
    );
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
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let dispatch = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"partial"})).unwrap();
    let usage = json!({"generation_count":1,"tool_call_count":0,"output_token_count":7});
    let result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"failed","cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":usage,"error":{"code":"MODEL_DISCONNECTED","phase":"model","message":"disconnected","retryable":true}});
    server
        .accept_result(
            &json!({"lease":dispatch["lease"],"result":result}),
            &schema,
            now + 2,
        )
        .unwrap();
    let request = json!({"episode_id":id,"request_id":"cancel-1","reason":"test"});
    server.cancel_episode(&request, now + 3).unwrap();
    server.cancel_run(run, now + 4).unwrap();
    let rows = server
        .result_events(&json!({"run_id":run,"limit":10}))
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
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    server.expire_deadlines(deadline - 1).unwrap();
    assert!(
        server
            .results(plan["run_id"].as_str().unwrap())
            .unwrap()
            .is_empty()
    );
    server.expire_deadlines(deadline).unwrap();
    server.expire_deadlines(deadline + 100).unwrap();
    let rows = server
        .result_events(&json!({"run_id":plan["run_id"],"limit":10}))
        .unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["result"]["execution_status"], "timeout");
    assert_eq!(rows[0]["result"]["usage"]["generation_count"], 0);
    assert!(rows[0]["result"].get("trajectory_ref").is_none());
    schema.validate("ResultEvent", &rows[0]).unwrap();
    let status = server.run_status(plan["run_id"].as_str().unwrap()).unwrap();
    assert_eq!(
        status["counts"],
        json!([{"state":"timeout","episode_count":1}])
    );
    let wire: uenv_contracts::protocol::RunStatus =
        uenv_contracts::wire::from_json("RunStatus", &status, &schema).unwrap();
    assert_eq!(wire.counts[0].state.as_deref(), Some("timeout"));
}

#[test]
fn run_status_accepts_every_scheduler_state_and_rejects_unknown_states() {
    let schema = schema();
    let states = [
        "queued",
        "dispatched",
        "cancel_requested",
        "completed",
        "failed",
        "cancelled",
        "timeout",
    ];
    let counts: Vec<Value> = states
        .iter()
        .map(|state| json!({"state":state,"episode_count":1}))
        .collect();
    let mut status = json!({"run_id":"mixed-run","cancellation_requested":false,"counts":counts});
    let wire: uenv_contracts::protocol::RunStatus =
        uenv_contracts::wire::from_json("RunStatus", &status, &schema).unwrap();
    assert_eq!(wire.counts.len(), 7);
    schema
        .validate("RunListResponse", &json!({"runs":[status.clone()]}))
        .unwrap();
    status["counts"][0]["state"] = json!("unknown");
    assert!(schema.validate("RunStatus", &status).is_err());
}

#[test]
fn queued_deadline_has_its_own_wakeup_independent_of_fallback() {
    let temp = tempfile::tempdir().unwrap();
    let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    let plan = fixture("execution_plan");
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    assert_eq!(server.next_scheduling_wakeup(deadline - 100).unwrap(), None);
    server
        .submit(&fixture("batch_request"), &schema(), &|_, _| {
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
    let (receipt, plans) = repository.submission_snapshot(&batch, &schema).unwrap();
    assert!(receipt.is_none() && plans.is_empty());
    assert!(repository.queued(0, 10).unwrap().is_empty());
    let receipt = repository
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    assert_eq!(
        repository.submission_snapshot(&batch, &schema).unwrap().0,
        Some(receipt)
    );
    assert!(repository.submission_snapshot(&batch, &schema).is_ok());
    let mut next = batch.clone();
    next["batch_id"] = json!("next-batch");
    assert_eq!(
        repository
            .submission_snapshot(&next, &schema)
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
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    assert_eq!(
        repository.run_status(run_id).unwrap()["counts"],
        json!([{"state":"queued","episode_count":1}])
    );
    assert!(repository.run_status("absent-run").is_err());
    assert!(repository.cancel_run("absent-run", 1).is_err());
    let mut next = batch.clone();
    next["batch_id"] = json!("next-batch");
    next["episodes"][0]["batch_id"] = json!("next-batch");
    next["episodes"][0]["episode_id"] = json!("next-episode");
    next["episodes"][0]["request_id"] = json!("next-request");
    repository.submission_snapshot(&next, &schema).unwrap();
    repository.cancel_run(run_id, 2).unwrap();
    repository.cancel_run(run_id, 3).unwrap();
    // Cancellation wins even if preflight completed before the command.
    assert_eq!(
        repository
            .submit(&next, &schema, &|_, _| panic!("must not resolve"))
            .unwrap_err()
            .code,
        "RUN_CANCELLED"
    );
    assert_eq!(
        repository
            .submission_snapshot(&next, &schema)
            .unwrap_err()
            .code,
        "RUN_CANCELLED"
    );
    assert_eq!(
        repository
            .submit(&batch, &schema, &|_, _| panic!("must not resolve"))
            .unwrap(),
        receipt
    );
    let status = repository.run_status(run_id).unwrap();
    schema.validate("RunStatus", &status).unwrap();
    assert_eq!(status["cancellation_requested"], true);
    assert_eq!(
        status["counts"],
        json!([{"state":"cancelled","episode_count":1}])
    );
    drop(repository);
    let repository = EpisodeRepository::open(&path, 10).unwrap();
    assert_eq!(repository.run_status(run_id).unwrap(), status);
}

#[test]
fn legacy_user_ownership_migrates_without_losing_tasks_or_verified_uploads() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("legacy.db");
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let mut repository = EpisodeRepository::open(&path, 10).unwrap();
    let receipt = repository
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    drop(repository);
    let reference = json!({"uri":"uenv-file://fixture", "digest":"sha256:test", "size_bytes":1,"media_type":"text/plain"});
    let db = rusqlite::Connection::open(&path).unwrap();
    db.execute_batch("ALTER TABLE runs ADD COLUMN owner TEXT NOT NULL DEFAULT 'alice';
        ALTER TABLE batches ADD COLUMN owner TEXT NOT NULL DEFAULT 'alice';
        DROP TABLE input_files;
        CREATE TABLE input_files(owner TEXT NOT NULL, reference TEXT NOT NULL, PRIMARY KEY(owner,reference));").unwrap();
    for owner in ["alice", "bob"] {
        db.execute(
            "INSERT INTO input_files VALUES(?,?)",
            rusqlite::params![
                owner,
                String::from_utf8(uenv_contracts::canonical_bytes(&reference).unwrap()).unwrap()
            ],
        )
        .unwrap();
    }
    drop(db);
    for _ in 0..2 {
        let mut repository = EpisodeRepository::open(&path, 10).unwrap();
        assert!(repository.has_input_file(&reference).unwrap());
        assert_eq!(
            repository
                .submit(&batch, &schema, &|_, _| panic!("must reuse original task"))
                .unwrap(),
            receipt
        );
        assert_eq!(
            repository.run_ids(10, 0).unwrap(),
            vec![plan["run_id"].as_str().unwrap()]
        );
        assert_eq!(
            repository
                .run_status(plan["run_id"].as_str().unwrap())
                .unwrap()["counts"],
            json!([{"state":"queued","episode_count":1}])
        );
    }
    let db = rusqlite::Connection::open(&path).unwrap();
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM input_files", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        1
    );
    for table in ["runs", "batches", "input_files"] {
        assert_eq!(
            db.query_row(
                "SELECT COUNT(*) FROM pragma_table_info(?) WHERE name='owner'",
                [table],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
            0
        );
    }
}

#[test]
fn run_spec_reads_original_configuration_and_survives_reopen() {
    let temp = tempfile::tempdir().unwrap();
    let schema = schema();
    let batch = fixture("batch_request");
    let plan = fixture("execution_plan");
    let path = temp.path().join("server.db");
    let mut server = EpisodeRepository::open(&path, 10).unwrap();
    server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let run_id = batch["run_spec"]["run_id"].as_str().unwrap();
    assert_eq!(server.run_spec(run_id).unwrap(), batch["run_spec"]);
    drop(server);
    let server = EpisodeRepository::open(&path, 10).unwrap();
    let actual = server.run_spec(run_id).unwrap();
    schema.validate("RunSpec", &actual).unwrap();
    assert_eq!(actual, batch["run_spec"]);
    assert_eq!(
        server.run_spec("missing").unwrap_err().code,
        "RUN_NOT_FOUND"
    );
}

#[test]
fn pause_requires_worker_checkpoint_v2_and_preserves_legacy_dispatch() {
    for capability in [None, Some("checkpoint.v1"), Some("checkpoint.v2")] {
        let temp = tempfile::tempdir().unwrap();
        let schema = schema();
        let batch = fixture("batch_request");
        let plan = fixture("execution_plan");
        let id = plan["episode_id"].as_str().unwrap();
        let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
        server
            .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
            .unwrap();
        let mut worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],
            "components":[plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
        if let Some(capability) = capability {
            worker["capabilities"]
                .as_array_mut()
                .unwrap()
                .push(json!(capability));
        }
        server.register_worker(&worker).unwrap();
        let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
        server.dispatch(id, &worker, 1, now, 5000).unwrap();
        let outcome = server.pause_episode(&json!({"request_id":"pause","episode_id":id}), now);
        if capability == Some("checkpoint.v2") {
            outcome.unwrap();
            assert!(server.assigned("w1").unwrap()[0].2);
        } else {
            assert_eq!(outcome.unwrap_err().code, "WORKER_CHECKPOINT_UNSUPPORTED");
            let commands = server.assigned("w1").unwrap();
            assert!(!commands[0].1 && !commands[0].2);
            assert_eq!(
                server.statuses(plan["run_id"].as_str().unwrap()).unwrap()[0].1,
                "dispatched"
            );
        }
    }
}

#[test]
fn paused_result_parks_episode_and_resume_requeues_with_checkpoint() {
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
    let mut worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;

    // Pause is only meaningful for a running episode.
    assert_eq!(
        server
            .pause_episode(&json!({"request_id":"p0","episode_id":id}), now)
            .unwrap_err()
            .code,
        "EPISODE_NOT_RUNNING"
    );

    worker["capabilities"]
        .as_array_mut()
        .unwrap()
        .push(json!("checkpoint.v2"));
    server.register_worker(&worker).unwrap();
    let first = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    server
        .pause_episode(&json!({"request_id":"p1","episode_id":id}), now)
        .unwrap();
    // Repeating the request is a no-op.
    server
        .pause_episode(&json!({"request_id":"p2","episode_id":id}), now)
        .unwrap();

    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"paused"})).unwrap();
    let state = json!({"version":2,"episode_id":id,"epoch":"e:a1","plan_digest":format!("sha256:{}", "a".repeat(64)),"next_operation_seq":1});
    let state_ref = files.put_json(&state).unwrap();
    let manifest = json!({
        "checkpoint_id": "c1", "episode_id": id, "epoch": "e:a1", "generation": 1,
        "attempt_id": 1, "state_ref": state_ref, "plan_digest": format!("sha256:{}", "a".repeat(64)),
        "next_operation_seq": 1, "created_at_ms": now,
    });
    let result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"paused","cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":1},"checkpoint":manifest});
    let report = json!({"lease":first["lease"],"result":result});
    server.accept_result(&report, &schema, now + 2).unwrap();

    // Paused is not terminal: no result is published, the episode parks.
    assert_eq!(
        server.statuses(run).unwrap(),
        vec![(id.to_string(), "paused".to_string())]
    );
    assert!(server.results(run).unwrap().is_empty());
    assert_eq!(server.paused_checkpoint(id).unwrap(), manifest);
    server
        .pause_episode(
            &json!({"request_id":"already-paused","episode_id":id}),
            now + 2,
        )
        .unwrap();

    // Resume requeues with the checkpoint embedded in the next plan; it is
    // not charged as a failure retry and keeps the original deadline.
    server.resume_episode(id, &state, &schema, now + 3).unwrap();
    assert_eq!(
        server.statuses(run).unwrap(),
        vec![(id.to_string(), "resuming".to_string())]
    );
    assert!(
        server
            .queued(now + 3, 10)
            .unwrap()
            .contains(&id.to_string())
    );
    let second = server.dispatch(id, &worker, 1, now + 4, 5000).unwrap();
    assert_eq!(second["plan"]["attempt_id"], 2);
    assert_eq!(second["plan"]["deadline_at_ms"], plan["deadline_at_ms"]);
    assert_eq!(second["plan"]["checkpoint_resume"]["manifest"], manifest);
    assert_eq!(second["plan"]["checkpoint_resume"]["state"], state);
    assert_eq!(second["consumed_usage"], result["usage"]);
}

#[test]
fn cancelling_a_paused_episode_is_terminal_and_drops_the_checkpoint() {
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
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let first = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"paused"})).unwrap();
    let state_ref = files
        .put_json(&json!({"version":1,"episode_id":id}))
        .unwrap();
    let manifest = json!({
        "checkpoint_id": "c1", "episode_id": id, "epoch": "e:a1", "generation": 1,
        "attempt_id": 1, "state_ref": state_ref, "plan_digest": format!("sha256:{}", "a".repeat(64)),
        "next_operation_seq": 1, "created_at_ms": now,
    });
    let result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"paused","cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":1},"checkpoint":manifest});
    server
        .accept_result(
            &json!({"lease":first["lease"],"result":result}),
            &schema,
            now + 2,
        )
        .unwrap();
    server
        .cancel_episode(&json!({"request_id":"c1","episode_id":id}), now + 3)
        .unwrap();
    assert_eq!(
        server.statuses(run).unwrap(),
        vec![(id.to_string(), "cancelled".to_string())]
    );
    assert_eq!(server.results(run).unwrap().len(), 1);
    assert_eq!(server.results(run).unwrap()[0]["usage"], result["usage"]);
    // The checkpoint is gone: resume is no longer possible.
    assert_eq!(
        server.paused_checkpoint(id).unwrap_err().code,
        "EPISODE_NOT_PAUSED"
    );
}

fn checkpoint_fixture(root: &Path) -> (EpisodeRepository, Value, Value, Value, u64) {
    let schema = schema();
    let mut batch = fixture("batch_request");
    batch["run_spec"]["retry"]["max_attempts"] = json!(2);
    batch["run_spec"]["retry"]["initial_backoff_ms"] = json!(100);
    let plan = fixture("execution_plan");
    let id = plan["episode_id"].as_str().unwrap();
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut server = EpisodeRepository::open(&root.join("server.db"), 10).unwrap();
    server
        .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
        .unwrap();
    let mut worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],
        "datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    worker["capabilities"]
        .as_array_mut()
        .unwrap()
        .push(json!("checkpoint.v2"));
    server.register_worker(&worker).unwrap();
    let dispatch = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    server
        .pause_episode(&json!({"request_id":"pause","episode_id":id}), now)
        .unwrap();
    let mut files = LocalFileStore::open(&root.join("files")).unwrap();
    let state = json!({"version":2,"episode_id":id,"epoch":"e:a1","plan_digest":plan["plan_digest"],"next_operation_seq":1});
    let state_ref = files.put_json(&state).unwrap();
    let manifest = json!({"checkpoint_id":"c1","episode_id":id,"epoch":"e:a1","generation":1,
        "attempt_id":1,"state_ref":state_ref,"plan_digest":plan["plan_digest"],"next_operation_seq":1,"created_at_ms":now});
    let trace = files.put_json(&json!({"fixture":"checkpoint"})).unwrap();
    let result = json!({"run_id":plan["run_id"],"episode_id":id,"dataset":plan["task"]["dataset"],
        "sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"paused","cleanup_status":"completed",
        "trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,
        "usage":{"generation_count":1,"tool_call_count":1,"output_token_count":1},"checkpoint":manifest});
    server
        .accept_result(
            &json!({"lease":dispatch["lease"],"result":result}),
            &schema,
            now + 2,
        )
        .unwrap();
    (server, plan, worker, state, now)
}

#[test]
fn resume_does_not_consume_failure_retries_or_backoff_steps() {
    let temp = tempfile::tempdir().unwrap();
    let (mut server, plan, worker, state, now) = checkpoint_fixture(temp.path());
    let schema = schema();
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    server.resume_episode(id, &state, &schema, now + 3).unwrap();
    let resumed = server.dispatch(id, &worker, 1, now + 4, 5000).unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files
        .put_json(&json!({"fixture":"failed-after-resume"}))
        .unwrap();
    let mut result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],
        "sample_id":plan["task"]["sample_id"],"attempt_id":2,"execution_status":"failed","cleanup_status":"completed",
        "trajectory_ref":trace,"started_at_ms":now+4,"finished_at_ms":now+5,
        "usage":{"generation_count":2,"tool_call_count":1,"output_token_count":2},
        "error":{"code":"MODEL_DISCONNECTED","phase":"model","message":"disconnected","retryable":true}});
    server
        .accept_result(
            &json!({"lease":resumed["lease"],"result":result}),
            &schema,
            now + 6,
        )
        .unwrap();
    assert_eq!(server.statuses(run).unwrap()[0].1, "queued");
    assert_eq!(
        server
            .dispatch(id, &worker, 1, now + 105, 5000)
            .unwrap_err()
            .code,
        "RETRY_BACKOFF_ACTIVE"
    );
    let retry = server.dispatch(id, &worker, 1, now + 106, 5000).unwrap();
    assert_eq!(retry["plan"]["attempt_id"], 3);
    result["attempt_id"] = json!(3);
    result["started_at_ms"] = json!(now + 106);
    result["finished_at_ms"] = json!(now + 107);
    result["usage"]["generation_count"] = json!(3);
    result["usage"]["output_token_count"] = json!(3);
    server
        .accept_result(
            &json!({"lease":retry["lease"],"result":result}),
            &schema,
            now + 108,
        )
        .unwrap();
    assert_eq!(server.statuses(run).unwrap()[0].1, "failed");
}

#[test]
fn cancel_and_deadline_cover_parked_and_pending_resume_without_dispatch() {
    for resume in [false, true] {
        for cancel in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let (mut server, plan, _, state, now) = checkpoint_fixture(temp.path());
            let id = plan["episode_id"].as_str().unwrap();
            let run = plan["run_id"].as_str().unwrap();
            if resume {
                server
                    .resume_episode(id, &state, &schema(), now + 3)
                    .unwrap();
            }
            // Parked and pending-resume usage comes from durable accepted
            // attempts, including after the Server restarts.
            drop(server);
            let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
            if cancel {
                server.cancel_run(run, now + 4).unwrap();
                server.cancel_run(run, now + 5).unwrap();
            } else {
                let deadline = plan["deadline_at_ms"].as_u64().unwrap();
                assert_eq!(server.expire_deadlines(deadline).unwrap(), 1);
                assert_eq!(server.expire_deadlines(deadline + 1).unwrap(), 0);
            }
            let expected = if cancel { "cancelled" } else { "timeout" };
            assert_eq!(server.statuses(run).unwrap()[0].1, expected);
            let result = &server.results(run).unwrap()[0];
            assert_eq!(result["cleanup_status"], "completed");
            assert_eq!(
                result["usage"],
                json!({
                    "generation_count":1,"tool_call_count":1,"output_token_count":1,
                })
            );
            let events = server
                .result_events(&json!({"run_id":run,"limit":10}))
                .unwrap();
            assert_eq!(events.len(), 1);
            assert_eq!(events[0]["result"]["usage"], result["usage"]);
            assert!(server.paused_checkpoint(id).is_err());
        }
    }
}

#[test]
fn managed_catalog_preserves_pause_and_resume_states_and_run_cancel_reaches_pausing() {
    use uenv_server::domain::run_management::RunManagementRepository;
    let temp = tempfile::tempdir().unwrap();
    let (mut server, plan, worker, state, now) = checkpoint_fixture(temp.path());
    let id = plan["episode_id"].as_str().unwrap();
    let run = plan["run_id"].as_str().unwrap();
    let batch = fixture("batch_request");
    server.register_managed("run", &json!({"run_id":run,"name":"paused-run","purpose":"evaluation",
        "dataset_package":batch["run_spec"]["dataset_package"],"datasets":[plan["task"]["dataset"]],"planned_episodes":1}), now).unwrap();
    for expected in ["paused", "resuming", "pause_requested"] {
        if expected == "resuming" {
            server
                .resume_episode(id, &state, &schema(), now + 3)
                .unwrap();
        }
        if expected == "pause_requested" {
            server.dispatch(id, &worker, 1, now + 4, 5000).unwrap();
            server
                .pause_episode(
                    &json!({"request_id":"pause-again","episode_id":id}),
                    now + 5,
                )
                .unwrap();
        }
        for filtered in [false, true] {
            let mut query = json!({"offset":0,"limit":20,"sort":"newest"});
            if filtered {
                query["state"] = json!(expected);
            }
            let page = server.run_catalog(&query, now + 6).unwrap();
            schema().validate("RunCatalogPage", &page).unwrap();
            assert_eq!(page["total"], 1);
            assert_eq!(page["items"][0]["state"], expected);
            assert_eq!(page["items"][0]["ended"], 0);
        }
    }
    server.cancel_run(run, now + 7).unwrap();
    assert_eq!(server.statuses(run).unwrap()[0].1, "cancel_requested");
}

#[test]
fn late_stop_preserves_complete_terminal_outcomes_but_not_partial_windows() {
    use uenv_server::domain::run_management::RunManagementRepository;
    for (status, planned) in [
        ("completed", 1),
        ("failed", 1),
        ("timeout", 1),
        ("cancelled", 1),
        ("completed", 2),
    ] {
        let temp = tempfile::tempdir().unwrap();
        let schema = schema();
        let mut server = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
        let batch = fixture("batch_request");
        let plan = fixture("execution_plan");
        let run = plan["run_id"].as_str().unwrap();
        let id = plan["episode_id"].as_str().unwrap();
        server.register_managed("run", &json!({"run_id":run,"name":"terminal outcome",
            "purpose":"evaluation","planned_episodes":planned,
            "dataset_package":batch["run_spec"]["dataset_package"],"datasets":[plan["task"]["dataset"]]}), 1).unwrap();
        server
            .submit(&batch, &schema, &|_, _| Ok(plan.clone()))
            .unwrap();
        let worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],
            "datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],
            "resource_capacity":plan["backend"]["resources"]});
        let now = plan["deadline_at_ms"].as_u64().unwrap() - 1000;
        let dispatch = server.dispatch(id, &worker, 1, now, 500).unwrap();
        let mut result = json!({"run_id":run,"episode_id":id,"attempt_id":1,
            "dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],
            "execution_status":status,"cleanup_status":"completed","finished_at_ms":now+1,
            "final_answer":[{"kind":"text","text":"fixture result"}],
            "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
        if status == "completed" {
            let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
            result["trajectory_ref"] = files
                .put_json(&json!({"fixture":"completed catalog outcome"}))
                .unwrap();
            result["started_at_ms"] = json!(now);
            result["termination_reason"] = json!("final_answer");
            result["score"] = json!({"status":"ok","success":true,"reward":1,
                "metrics":[],"evidence":[],"scorer":plan["dataset_package"]});
        }
        if status == "failed" {
            result["error"] = json!({"code":"FIXTURE_FAILURE","phase":"agent","message":"fixture","retryable":false});
        }
        server
            .accept_result(
                &json!({"lease":dispatch["lease"],"result":result}),
                &schema,
                now + 1,
            )
            .unwrap();
        let stopped = server
            .stop_managed(&json!({"kind":"run","id":run}), now + 2)
            .unwrap();
        assert_eq!(
            stopped["stop_requested"], true,
            "preserve the original stop audit"
        );
        let page = server
            .run_catalog(&json!({"offset":0,"limit":20,"sort":"newest"}), now + 3)
            .unwrap();
        let expected = if planned == 1 { status } else { "cancelled" };
        assert_eq!(
            page["items"][0]["state"], expected,
            "status={status}, planned={planned}"
        );
        assert_eq!(page["items"][0]["ended"], 1);
    }
}

#[test]
fn automatic_resume_rolls_back_without_capacity_and_fences_manual_pause_generations() {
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
    let mut worker = json!({"worker_id":"w1","capacity":1,"capabilities":plan["required_capabilities"],"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 100_000;

    // Pause is only meaningful for a running episode.
    assert_eq!(
        server
            .pause_episode(&json!({"request_id":"p0","episode_id":id}), now)
            .unwrap_err()
            .code,
        "EPISODE_NOT_RUNNING"
    );

    worker["capabilities"]
        .as_array_mut()
        .unwrap()
        .push(json!("checkpoint.v2"));
    worker["instance_id"] = json!("boot");
    worker["preparation_slots"] = json!(1);
    worker["capabilities"]
        .as_array_mut()
        .unwrap()
        .push(json!("resource_admission.v1"));
    let budget = worker["resource_capacity"]["memory_bytes"]
        .as_u64()
        .unwrap();
    worker["resource_capacity"]["memory_bytes"] = json!(budget * 4);
    server.register_worker(&worker).unwrap();
    server.heartbeat_worker(&json!({"worker_id":"w1","timestamp_ms":now,"available_slots":1,"preparation_ready":true,"active_leases":[],"draining":false}),now).unwrap();
    server.prepare_waiting(now).unwrap();
    for (mut report, cancel) in server.preparation_commands("w1").unwrap() {
        assert!(!cancel);
        report.as_object_mut().unwrap().remove("selection");
        report.as_object_mut().unwrap().remove("deadline_at_ms");
        report["state"] = json!("ready");
        server.report_preparation("w1", &report, now).unwrap();
    }
    let first = server.dispatch(id, &worker, 1, now, 5000).unwrap();
    server
        .pause_episode(&json!({"request_id":"p1","episode_id":id}), now)
        .unwrap();
    // Repeating the request is a no-op.
    server
        .pause_episode(&json!({"request_id":"p2","episode_id":id}), now)
        .unwrap();

    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let trace = files.put_json(&json!({"fixture":"paused"})).unwrap();
    let state = json!({"version":2,"episode_id":id,"epoch":"e:a1","plan_digest":format!("sha256:{}", "a".repeat(64)),"next_operation_seq":1});
    let state_ref = files.put_json(&state).unwrap();
    let manifest = json!({
        "checkpoint_id": "c1", "episode_id": id, "epoch": "e:a1", "generation": 1,
        "attempt_id": 1, "state_ref": state_ref, "plan_digest": format!("sha256:{}", "a".repeat(64)),
        "next_operation_seq": 1, "created_at_ms": now,
    });
    let result = json!({"run_id":run,"episode_id":id,"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"attempt_id":1,"execution_status":"paused","cleanup_status":"completed","trajectory_ref":trace,"started_at_ms":now,"finished_at_ms":now+1,"usage":{"generation_count":1,"tool_call_count":0,"output_token_count":1},"checkpoint":manifest});
    let report = json!({"lease":first["lease"],"result":result});
    server.accept_result(&report, &schema, now + 2).unwrap();

    // Isolated repository fixture: construct the already-persisted policy
    // intent/healthy window, then exercise the real resume + reserve transaction.
    // This is not an end-to-end pressure sampling experiment.
    let db = rusqlite::Connection::open(temp.path().join("server.db")).unwrap();
    db.execute("INSERT INTO episode_pressure_actions(episode_id,attempt_id,worker_id,lease,requested_at_ms,pause_timeout_at_ms) VALUES(?,1,'w1',?,?,?)",rusqlite::params![id, first["lease"].to_string(),now,now+5000]).unwrap();
    let healthy = now + 31_000;
    db.execute(
        "INSERT INTO worker_pressure_windows VALUES('w1','boot',?,?)",
        rusqlite::params![healthy, now],
    )
    .unwrap();
    let mut hb = json!({"worker_id":"w1","timestamp_ms":healthy,"available_slots":1,"active_leases":[],"preparation_ready":true,"draining":false,"available_resources":{"memory_bytes":0},"resource_observation":{"state":"normal","age_ms":0}});
    db.execute(
        "UPDATE workers SET heartbeat=?,seen_at_ms=?",
        rusqlite::params![hb.to_string(), healthy],
    )
    .unwrap();
    server
        .pressure_tick(
            &files,
            &schema,
            healthy,
            1,
            uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
            0.15,
            true,
        )
        .unwrap();
    assert_eq!(server.statuses(run).unwrap()[0].1, "paused");
    assert_eq!(server.paused_checkpoint(id).unwrap(), manifest);
    assert!(server.assigned("w1").unwrap().is_empty());
    hb["available_resources"]["memory_bytes"] = json!(budget * 4);
    db.execute("UPDATE workers SET heartbeat=?", [hb.to_string()])
        .unwrap();
    // A later manually paused attempt must not match the older auto-pause.
    db.execute("UPDATE episode_pressure_actions SET attempt_id=99", [])
        .unwrap();
    server
        .pressure_tick(
            &files,
            &schema,
            healthy,
            1,
            uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
            0.15,
            true,
        )
        .unwrap();
    assert_eq!(server.statuses(run).unwrap()[0].1, "paused");
    db.execute("UPDATE episode_pressure_actions SET attempt_id=1", [])
        .unwrap();
    server
        .pressure_tick(
            &files,
            &schema,
            healthy,
            1,
            uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
            0.15,
            true,
        )
        .unwrap();
    let assigned = server.assigned("w1").unwrap();
    assert_eq!(assigned.len(), 1);
    assert_eq!(assigned[0].0["plan"]["attempt_id"], 2);
    assert_eq!(assigned[0].0["consumed_usage"], result["usage"]);
    assert_eq!(
        assigned[0].0["plan"]["deadline_at_ms"],
        plan["deadline_at_ms"]
    );
    assert_eq!(
        db.query_row(
            "SELECT resumed_attempt_id FROM episode_pressure_actions",
            [],
            |r| r.get::<_, u64>(0)
        )
        .unwrap(),
        2
    );
}
