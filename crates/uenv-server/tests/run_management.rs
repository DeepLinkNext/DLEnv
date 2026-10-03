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
    let observation:pb::ManagementObservation=wire::from_json("ManagementObservation",&json!({"lease":lease,"sequence":1,"source":"ray","state":"completed","metrics":{"step":20}}),&schema).unwrap();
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
