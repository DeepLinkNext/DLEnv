use serde_json::Value;
use serde_json::json;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_common::trajectory;
use uenv_contracts::ContractSchema;
fn identity() -> Value {
    json!({"run_id":"run","episode_id":"episode","attempt_id":1,"task_id":"task"})
}
fn event(sequence: u64) -> Value {
    let mut e = identity();
    e.as_object_mut().unwrap().extend(json!({"schema_version":"vnext.3","event_id":"event-0","sequence":sequence,"occurred_at_ms":1,"kind":"terminal","payload":{"execution_status":"completed","usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}}}).as_object().unwrap().clone());
    e
}
fn publish(files: &mut LocalFileStore, events: &[Value], status: &str, count: usize) -> Value {
    let bytes = events.iter().map(|e| format!("{e}\n")).collect::<String>();
    let segment = files
        .put_bytes(bytes.as_bytes(), "application/x-ndjson")
        .unwrap();
    let mut manifest = identity();
    manifest.as_object_mut().unwrap().extend(json!({"schema_version":"vnext.3","event_segments":[segment],"event_count":count,"trajectory_status":status,"created_at_ms":2}).as_object().unwrap().clone());
    files
        .put_bytes(manifest.to_string().as_bytes(), "application/json")
        .unwrap()
}
#[test]
fn trajectory_reader_preserves_partial_sequences_and_checks_integrity() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let good = publish(&mut files, &[event(0)], "final_complete", 1);
    assert_eq!(
        trajectory::load(&good, &identity(), &files, &schema)
            .unwrap()
            .1,
        vec![event(0)]
    );
    let partial = publish(&mut files, &[event(3)], "final_partial", 1);
    assert_eq!(
        trajectory::load(&partial, &identity(), &files, &schema)
            .unwrap()
            .1[0]["sequence"],
        3
    );
    let mut wrong = good.clone();
    wrong["size_bytes"] = json!(0);
    assert_eq!(
        trajectory::load(&wrong, &identity(), &files, &schema)
            .unwrap_err()
            .code,
        "ARTIFACT_INTEGRITY_MISMATCH"
    );
}
#[test]
fn trajectory_reader_rejects_mismatched_identity_gaps_duplicates_and_missing_terminal() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let mut duplicate = event(1);
    duplicate["kind"] = json!("state");
    duplicate["payload"] = json!({"phase":"running"});
    let mut wrong = event(0);
    wrong["episode_id"] = json!("other");
    let mut kind = event(0);
    kind["kind"] = json!("observation");
    for (events, status, count) in [
        (vec![event(2)], "final_complete", 1),
        (vec![event(0), duplicate], "final_complete", 2),
        (vec![event(0)], "final_complete", 2),
        (vec![wrong], "final_complete", 1),
        (vec![kind], "final_complete", 1),
        (vec![], "final_complete", 0),
        (vec![event(0)], "scoring_checkpoint", 1),
    ] {
        let reference = publish(&mut files, &events, status, count);
        assert!(trajectory::load(&reference, &identity(), &files, &schema).is_err());
    }
}
