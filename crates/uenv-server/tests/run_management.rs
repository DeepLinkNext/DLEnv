use serde_json::{Value, json};
use uenv_contracts::ContractSchema;
use uenv_server::domain::run_management::RunManagementRepository;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository;

fn training(id: &str) -> Value {
    json!({"training_id":id,"name":"GSM8K","mode":"sync","backend_id":id,
      "fingerprint":"a".repeat(64),"dataset_package":{"id":"datasets/gsm8k","version":"1.0.0"},
      "datasets":[{"id":"gsm8k","revision":"r1","split":"train","subset":""}],"total_steps":20,"submitted_at_ms":10})
}
fn query() -> Value {
    json!({"offset":0,"limit":20,"sort":"newest"})
}
fn child(id: &str, parent: &str) -> Value {
    let t = training(parent);
    json!({"run_id":id,"training_id":parent,"name":"","purpose":"training","planned_episodes":1,
        "dataset_package":t["dataset_package"],"datasets":t["datasets"]})
}
#[test]
fn registration_is_idempotent_and_survives_restart() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("server.db");
    {
        let mut repo = SqliteEpisodeRepository::open(&path, 100).unwrap();
        let first = repo
            .register_managed("training", &training("training-1"), 10)
            .unwrap();
        assert_eq!(
            first,
            repo.register_managed("training", &training("training-1"), 20)
                .unwrap()
        );
        let mut changed = training("training-1");
        changed["name"] = json!("different");
        assert_eq!(
            repo.register_managed("training", &changed, 30)
                .unwrap_err()
                .code,
            "MANAGEMENT_IDEMPOTENCY_CONFLICT"
        );
    }
    let repo = SqliteEpisodeRepository::open(&path, 100).unwrap();
    assert_eq!(
        repo.run_catalog(&query(), 40).unwrap()["items"][0]["record"]["created_at_ms"],
        10
    );
}
#[test]
fn framework_identity_is_preserved_and_legacy_retries_do_not_rewrite_history() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    let old = training("legacy-training");
    let first = repo.register_managed("training", &old, 10).unwrap();
    let mut upgraded = old.clone();
    upgraded["framework"] = json!("verl");
    assert_eq!(first, repo.register_managed("training", &upgraded, 20).unwrap());
    upgraded["framework"] = json!("slime");
    assert_eq!(repo.register_managed("training", &upgraded, 30).unwrap_err().code,
               "MANAGEMENT_IDEMPOTENCY_CONFLICT");
    let mut slime = training("slime-training");
    slime["framework"] = json!("slime");
    let saved = repo.register_managed("training", &slime, 40).unwrap();
    assert_eq!(saved["training"]["framework"], "slime");
    assert_eq!(saved, repo.register_managed("training", &slime, 50).unwrap());
}

#[test]
fn lease_fences_old_owners_and_preserves_success_across_read_failure() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    repo.register_managed("training", &training("train-1"), 1)
        .unwrap();
    let target = json!({"kind":"training","id":"train-1"});
    let claim = json!({"target":target,"owner":"owner-1"});
    let lease = repo.claim_management(&claim, 2).unwrap();
    assert_eq!(
        repo.claim_management(&json!({"target":target,"owner":"owner-2"}), 3)
            .unwrap_err()
            .code,
        "MANAGEMENT_BUSY"
    );
    let observation = json!({"lease":lease,"sequence":1,"source":"ray","state":"running","metrics":{"step":4,"mean_reward":0.25}});
    repo.observe_management(&observation, 4).unwrap();
    assert_eq!(
        repo.observe_management(&observation, 5).unwrap_err().code,
        "STALE_MANAGEMENT_OBSERVATION"
    );
    let read_error = json!({"lease":lease,"sequence":2,"source":"ray","error":"READ_FAILED"});
    let record = repo.observe_management(&read_error, 6).unwrap();
    assert_eq!(record["observation"]["state"], "running");
    assert_eq!(record["observation"]["metrics"]["step"], 4);
    let lease2 = repo
        .claim_management(&json!({"target":target,"owner":"owner-2"}), 300003)
        .unwrap();
    assert_eq!(lease2["epoch"], 2);
    assert!(
        repo.observe_management(
            &json!({"lease":lease,"sequence":3,"source":"ray","state":"completed"}),
            300004
        )
        .is_err()
    );
    repo.observe_management(
        &json!({"lease":lease2,"sequence":1,"source":"ray","state":"completed"}),
        300005,
    )
    .unwrap();
    assert_eq!(
        repo.observe_management(
            &json!({"lease":lease2,"sequence":2,"source":"ray","state":"running"}),
            300006
        )
        .unwrap_err()
        .code,
        "TRAINING_TERMINAL_CONFLICT"
    );
}
#[test]
fn association_is_validated_and_stop_blocks_new_sampling() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    assert!(
        repo.register_managed("run", &child("run1", "train1"), 1)
            .is_err()
    );
    repo.register_managed("training", &training("train1"), 2)
        .unwrap();
    repo.register_managed("run", &child("run1", "train1"), 3)
        .unwrap();
    assert_eq!(repo.run_catalog(&query(), 4).unwrap()["total"], 1);
    let mut samples = query();
    samples["training_id"] = json!("train1");
    assert_eq!(repo.run_catalog(&samples, 4).unwrap()["total"], 1);
    let mut invalid = child("run2", "train1");
    invalid["purpose"] = json!("evaluation");
    assert_eq!(
        repo.register_managed("run", &invalid, 4).unwrap_err().code,
        "TRAINING_ASSOCIATION_CONFLICT"
    );
    invalid = child("run2", "train1");
    invalid["datasets"][0]["revision"] = json!("wrong");
    assert_eq!(
        repo.register_managed("run", &invalid, 4).unwrap_err().code,
        "TRAINING_DATASET_CONFLICT"
    );
    repo.stop_managed(&json!({"kind":"training","id":"train1"}), 5)
        .unwrap();
    assert_eq!(
        repo.register_managed("run", &child("run2", "train1"), 6)
            .unwrap_err()
            .code,
        "TRAINING_STOP_REQUESTED"
    );
}

#[test]
fn unknown_history_time_is_not_the_migration_time() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    let mut old = training("legacy");
    old.as_object_mut().unwrap().remove("submitted_at_ms");
    let record = repo.register_managed("training", &old, 99999).unwrap();
    assert!(record.get("created_at_ms").is_none());
}

#[tokio::test]
async fn public_grpc_management_roundtrip_uses_generated_contracts() {
    use std::sync::{Arc, Mutex};
    use uenv_contracts::{protocol as pb, wire};
    use uenv_server::application::run_management::RunManagementApplication;
    use uenv_server::interfaces::management_grpc::ManagementGrpc;
    let tmp = tempfile::tempdir().unwrap();
    let schema = Arc::new(ContractSchema::bundled());
    let app = Arc::new(RunManagementApplication::new(
        schema.clone(),
        Arc::new(Mutex::new(Box::new(
            SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap(),
        ))),
    ));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let (stop, wait) = tokio::sync::oneshot::channel();
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(
                pb::run_management_service_server::RunManagementServiceServer::new(ManagementGrpc(
                    app,
                )),
            )
            .serve_with_incoming_shutdown(
                tokio_stream::wrappers::TcpListenerStream::new(listener),
                async {
                    let _ = wait.await;
                },
            )
            .await
            .unwrap();
    });
    let mut client = pb::run_management_service_client::RunManagementServiceClient::connect(
        format!("http://{address}"),
    )
    .await
    .unwrap();
    let registration: pb::TrainingRegistration =
        wire::from_json("TrainingRegistration", &training("grpc-training"), &schema).unwrap();
    let record = client
        .register_training(registration.clone())
        .await
        .unwrap()
        .into_inner();
    assert_eq!(
        record,
        client
            .register_training(registration)
            .await
            .unwrap()
            .into_inner()
    );
    let claim: pb::ManagementClaim = wire::from_json(
        "ManagementClaim",
        &json!({"target":{"kind":"training","id":"grpc-training"},"owner":"collector"}),
        &schema,
    )
    .unwrap();
    let lease = client.claim(claim).await.unwrap().into_inner();
    let lease = wire::to_json("ManagementLease", &lease, &schema).unwrap();
    let observation:pb::ManagementObservation=wire::from_json("ManagementObservation",&json!({"lease":lease,"sequence":1,"source":"ray","state":"completed","metrics":{"step":20,"loss":-0.000000029802322387695312,"mean_reward":0.000000014901161193847656}}),&schema).unwrap();
    client.observe(observation).await.unwrap();
    let page = client
        .list_catalog(
            wire::from_json::<pb::RunCatalogQuery>("RunCatalogQuery", &query(), &schema).unwrap(),
        )
        .await
        .unwrap()
        .into_inner();
    let page = wire::to_json("RunCatalogPage", &page, &schema).unwrap();
    assert_eq!(page["items"][0]["phase"], "ended");
    assert_eq!(page["items"][0]["termination_reason"], "completed");
    assert_eq!(
        page["items"][0]["record"]["observation"]["metrics"]["step"],
        20
    );
    assert_eq!(
        page["items"][0]["record"]["observation"]["metrics"]["loss"].as_f64(),
        Some(-0.000000029802322387695312)
    );
    stop.send(()).unwrap();
    server.await.unwrap();
}
#[test]
fn catalog_filters_before_pagination_and_validates_contract() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    for id in ["b", "a", "c"] {
        repo.register_managed("training", &training(id), 10)
            .unwrap();
    }
    let mut q = query();
    q["limit"] = json!(2);
    let page = repo.run_catalog(&q, 11).unwrap();
    ContractSchema::bundled()
        .validate("RunCatalogPage", &page)
        .unwrap();
    assert_eq!(page["total"], 3);
    assert_eq!(page["next_offset"], 2);
    assert_eq!(page["items"][0]["record"]["target"]["id"], "a");
    q["offset"] = json!(2);
    assert_eq!(
        repo.run_catalog(&q, 11).unwrap()["items"][0]["record"]["target"]["id"],
        "c"
    );
    q["offset"] = json!(0);
    q["search"] = json!("gsm8k");
    assert_eq!(repo.run_catalog(&q, 11).unwrap()["total"], 3);
    q["state"] = json!("completed");
    assert_eq!(repo.run_catalog(&q, 11).unwrap()["total"], 0);
}

#[test]
fn workspace_filter_precedes_count_and_pagination_and_owner_is_immutable() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("db"), 100).unwrap();
    for (id, workspace, timestamp) in [("a1", "workspace-a", 1), ("b1", "workspace-b", 2), ("a2", "workspace-a", 3)] {
        repo.workspace_quota(&json!({"workspace_id":workspace,"policy":quota_policy()})).unwrap();
        let mut value = training(id);
        value["workspace_id"] = json!(workspace);
        value["submitted_by"] = json!("user-1");
        value["submitted_at_ms"] = json!(timestamp);
        repo.register_managed("training", &value, timestamp).unwrap();
    }
    repo.register_managed("training", &training("legacy"), 4).unwrap();
    for state in [None, Some("unknown")] {
        let mut q = query(); q["workspace_id"] = json!("workspace-a"); q["limit"] = json!(1);
        if let Some(state) = state { q["state"] = json!(state); }
        let page = repo.run_catalog(&q, 10).unwrap();
        assert_eq!(page["total"], 2);
        assert_eq!(page["items"][0]["record"]["target"]["id"], "a2");
        assert_eq!(page["next_offset"], 1);
        q["offset"] = json!(1);
        let page = repo.run_catalog(&q, 10).unwrap();
        assert_eq!(page["items"][0]["record"]["target"]["id"], "a1");
        assert!(page.get("next_offset").is_none());
    }
    let mut changed = training("legacy"); changed["workspace_id"] = json!("workspace-a"); changed["submitted_by"] = json!("user-1");
    assert_eq!(repo.register_managed("training", &changed, 10).unwrap_err().code, "MANAGEMENT_OWNERSHIP_CONFLICT");
    let child = child("run-a", "a1");
    assert_eq!(repo.register_managed("run", &child, 10).unwrap_err().code, "TRAINING_ASSOCIATION_CONFLICT");
    let mut child = child; child["workspace_id"] = json!("workspace-a"); child["submitted_by"] = json!("user-1");
    repo.register_managed("run", &child, 10).unwrap();
}

fn quota_policy() -> Value {
    json!({"max_pending_runs":2,"max_queued_episodes":2,"max_running_episodes":1,"max_preparing_episodes":1,"max_upload_bytes":1024,"max_stored_bytes":4096,"max_transfers":2})
}
#[test]
fn local_attempts_fence_old_observations_and_keep_checkpoint_history() {
    let tmp=tempfile::tempdir().unwrap();
    let path=tmp.path().join("db");
    let mut repo=SqliteEpisodeRepository::open(&path,100).unwrap();
    let mut value=training("local"); value["execution"]=json!("local");
    repo.register_managed("training",&value,1).unwrap();
    let first=json!({"training_id":"local","attempt_id":"a1","fingerprint":"a".repeat(64)});
    repo.begin_training_attempt(&first,2).unwrap();
    let claim=json!({"target":{"kind":"training","id":"local"},"owner":"web","training_attempt_id":"a1"});
    let lease=repo.claim_management(&claim,3).unwrap();
    let mut observation=json!({"lease":lease,"sequence":1,"source":"bridge","state":"completed","metrics":{"step":20},"training_attempt_id":"a1"});
    repo.observe_management(&observation,4).unwrap();
    let recovery=json!({"training_id":"local","attempt_id":"a2","previous_attempt_id":"a1","fingerprint":"a".repeat(64),"checkpoint_path":"/private/checkpoints/global_step_10","checkpoint_step":10});
    let resumed=repo.begin_training_attempt(&recovery,5).unwrap();
    ContractSchema::bundled().validate("ManagedRecord",&resumed).unwrap();
    assert_eq!(resumed["attempts"][0]["observation"]["metrics"]["step"],20);
    assert_eq!(resumed["current_attempt_id"],"a2");
    assert!(repo.begin_training_attempt(&recovery,6).is_ok());
    observation["sequence"]=json!(2);
    assert_eq!(repo.observe_management(&observation,7).unwrap_err().code,"STALE_TRAINING_ATTEMPT");
    assert!(repo.claim_management(&claim,7).is_err());
    assert_eq!(repo.stop_managed(&json!({"kind":"training","id":"local","expected_training_attempt_id":"a1"}),7).unwrap_err().code,"STALE_TRAINING_ATTEMPT");
    assert_eq!(repo.managed_record(&json!({"kind":"training","id":"local"})).unwrap()["stop_requested"],false);
    let lease=repo.claim_management(&json!({"target":{"kind":"training","id":"local"},"owner":"web","training_attempt_id":"a2"}),8).unwrap();
    let value=json!({"lease":lease,"sequence":1,"source":"bridge","state":"running","metrics":{"step":10},"training_attempt_id":"a2"});
    repo.observe_management(&value,9).unwrap();
    drop(repo);
    let repo=SqliteEpisodeRepository::open(&path,100).unwrap();
    assert_eq!(repo.managed_record(&json!({"kind":"training","id":"local"})).unwrap()["observation"]["metrics"]["step"],10);
}
#[test]
fn quota_registration_retries_and_stop_share_the_original_transaction() {
    let tmp=tempfile::tempdir().unwrap();
    let mut repo=SqliteEpisodeRepository::open(&tmp.path().join("db"),100).unwrap();
    repo.workspace_quota(&json!({"workspace_id":"space","policy":quota_policy()})).unwrap();
    let mut registration=child("run1","parent"); registration.as_object_mut().unwrap().remove("training_id");
    registration["workspace_id"]=json!("space"); registration["submitted_by"]=json!("user");
    repo.register_managed("run",&registration,1).unwrap();
    repo.register_managed("run",&registration,2).unwrap();
    registration["run_id"]=json!("run2"); repo.register_managed("run",&registration,3).unwrap();
    registration["run_id"]=json!("run3"); assert_eq!(repo.register_managed("run",&registration,4).unwrap_err().code,"WORKSPACE_PENDING_QUOTA");
    repo.stop_managed(&json!({"kind":"run","id":"run1"}),5).unwrap();
    repo.register_managed("run",&registration,6).unwrap();
    assert_eq!(repo.workspace_quota(&json!({"workspace_id":"space"})).unwrap()["pending_runs"],2);
}
