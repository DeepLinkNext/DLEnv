//! R2 durable checkpoint: ledger admission rules, manifest commit order,
//! resume fencing and unknown-operation blocking.
use serde_json::json;
use uenv_runtime::ports::OperationAdmission;
use uenv_worker::application::checkpoint::{CheckpointStore, ledger_epoch};

fn store(tmp: &tempfile::TempDir) -> std::sync::Arc<CheckpointStore> {
    CheckpointStore::open(
        &tmp.path().join("checkpoints.db"),
        &tmp.path().join("files"),
    )
    .unwrap()
}

fn state(attempt: u64, seq: u64) -> serde_json::Value {
    json!({
        "version": uenv_runtime::checkpoint::CHECKPOINT_STATE_VERSION,
        "episode_id": "ep-1",
        "epoch": "ep-1:a1",
        "attempt_id": attempt,
        "plan_digest": "digest-1",
        "next_operation_seq": seq,
        "next_generation_index": 0,
        "usage": {"generation_count": 0, "tool_call_count": 0, "output_token_count": 0},
        "current_observation": {"kind": "initial"},
        "seed": 7,
        "pending_operation": null,
    })
}

#[test]
fn ledger_admits_then_replays_completed_operations() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    assert!(matches!(
        ledger.admit("ep-1:op:0", "model", "d0").unwrap(),
        OperationAdmission::Execute
    ));
    store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &json!({"text": "hello"}))))
        .unwrap();
    // Same digest after a restart: replay the recorded result, do not execute.
    let mut reopened = store.ledger("ep-1", "ep-1:a1");
    match reopened.admit("ep-1:op:0", "model", "d0").unwrap() {
        OperationAdmission::Replay(result) => assert_eq!(result, json!({"text": "hello"})),
        OperationAdmission::Execute => panic!("completed operation must replay"),
    }
    // Completing again with the identical result is idempotent.
    store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &json!({"text": "hello"}))))
        .unwrap();
}

#[test]
fn ledger_blocks_diverged_and_unknown_operations() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "tool", "d0").unwrap();
    store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &json!({"ok":true}))))
        .unwrap();
    // A different request under the same operation id means the resumed
    // rollout diverged from the recorded history.
    let error = ledger.admit("ep-1:op:0", "tool", "other").err().unwrap();
    assert_eq!(error.code, "CHECKPOINT_DIVERGED");
    // Admitted but never completed: a tool call's effect is unknown after
    // a crash and blocks resume.
    ledger.admit("ep-1:op:1", "tool", "d1").unwrap();
    let error = ledger.admit("ep-1:op:1", "tool", "d1").err().unwrap();
    assert_eq!(error.code, "CHECKPOINT_OPERATION_UNKNOWN");
    assert_eq!(
        store.unknown_operations("ep-1", "ep-1:a1").unwrap(),
        vec!["ep-1:op:1".to_string()]
    );
    // A model generation in the same state is safe to re-issue: it has no
    // environment side effect and its result was never observed.
    ledger.admit("ep-1:op:2", "model", "d2").unwrap();
    assert!(matches!(
        ledger.admit("ep-1:op:2", "model", "d2").unwrap(),
        OperationAdmission::Execute
    ));
    assert_eq!(
        store.unknown_operations("ep-1", "ep-1:a1").unwrap(),
        vec!["ep-1:op:1".to_string()],
        "model generations never block resume"
    );
    // A known model cannot be durably completed beyond an unknown tool.
    let error = store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(
            &state(1, 3),
            Some(("ep-1:op:2", &json!({"text":"regenerated"}))),
        )
        .unwrap_err();
    assert_eq!(error.code, "CHECKPOINT_OPERATION_UNKNOWN");
    // Completing with a different result than recorded also diverges.
    let error = store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &json!({"ok": false}))))
        .unwrap_err();
    assert_eq!(error.code, "CHECKPOINT_DIVERGED");
}

#[test]
fn manifest_commits_only_after_the_state_object_verifies() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut sink = store.sink("ep-1", "ep-1:a1", 1, "lease-1");
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "model", "d0").unwrap();
    let first = sink
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &json!({"text":"first"}))))
        .unwrap();
    assert_eq!(first["generation"], 1);
    ledger.admit("ep-1:op:1", "model", "d1").unwrap();
    let second = sink
        .commit_checkpoint(&state(1, 2), Some(("ep-1:op:1", &json!({"text":"second"}))))
        .unwrap();
    assert_eq!(second["generation"], 2);
    assert_eq!(sink.last_manifest().unwrap(), second);

    let candidate = store.resume_candidate("ep-1").unwrap().unwrap();
    assert_eq!(candidate.manifest, second);
    assert_eq!(candidate.state["next_operation_seq"], 2);
    assert_eq!(candidate.epoch, "ep-1:a1");
}

#[test]
fn corrupt_state_object_is_not_a_resume_candidate() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut sink = store.sink("ep-1", "ep-1:a1", 1, "lease-1");
    let manifest = sink.commit_checkpoint(&state(1, 0), None).unwrap();
    // Corrupt every stored object payload; digest verification must fail.
    let files_root = tmp.path().join("files");
    let mut corrupted = 0;
    for entry in walkdir(&files_root) {
        std::fs::write(&entry, b"{}").unwrap();
        corrupted += 1;
    }
    assert!(corrupted > 0, "expected a stored checkpoint object");
    assert_eq!(manifest["generation"], 1);
    // The file store verifies the digest on read, so corruption surfaces as
    // an integrity mismatch; either way the manifest is not a candidate.
    let error = store.resume_candidate("ep-1").err().unwrap();
    assert_eq!(error.code, "ARTIFACT_INTEGRITY_MISMATCH");
}

fn walkdir(root: &std::path::Path) -> Vec<std::path::PathBuf> {
    let mut out = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        for entry in std::fs::read_dir(&dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                stack.push(path);
            } else {
                out.push(path);
            }
        }
    }
    out
}

#[test]
fn resume_generation_can_be_claimed_only_once() {
    let tmp = tempfile::tempdir().unwrap();
    let first = store(&tmp);
    assert!(first.claim_resume("ep-1", "ep-1:a1", 3, 2, 100).unwrap());
    assert!(!first.claim_resume("ep-1", "ep-1:a1", 3, 2, 101).unwrap());
    // Release the previous daemon's store before simulating its restart.
    drop(first);
    let store = store(&tmp);
    assert!(store.claim_resume("ep-1", "ep-1:a1", 3, 2, 101).unwrap());
    // A second attempt claiming the same generation is fenced out.
    assert!(!store.claim_resume("ep-1", "ep-1:a1", 3, 3, 101).unwrap());
    // A newer generation remains claimable.
    assert!(store.claim_resume("ep-1", "ep-1:a1", 4, 3, 102).unwrap());
}

#[test]
fn pause_requests_are_idempotent_and_cleared() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    assert!(!store.pause_requested("ep-1", 1, "lease-1").unwrap());
    store.request_pause("ep-1", 1, "lease-1", 10).unwrap();
    store.request_pause("ep-1", 1, "lease-1", 11).unwrap();
    assert!(store.pause_requested("ep-1", 1, "lease-1").unwrap());
    store.clear_pause("ep-1", 1).unwrap();
    assert!(!store.pause_requested("ep-1", 1, "lease-1").unwrap());
    // Terminal cleanup removes every trace of the episode.
    store.request_pause("ep-1", 1, "lease-1", 12).unwrap();
    store.forget_episode("ep-1").unwrap();
    assert!(!store.pause_requested("ep-1", 1, "lease-1").unwrap());
}

#[test]
fn ledger_epoch_resume_reuses_checkpoint_epoch() {
    let resumed = json!({
        "episode_id": "ep-1",
        "attempt_id": 2,
        "checkpoint_resume": {"manifest": {"epoch": "ep-1:a1"}, "state": {}},
    });
    assert_eq!(ledger_epoch(&resumed).unwrap(), "ep-1:a1");
    let fresh = json!({"episode_id": "ep-1", "attempt_id": 2});
    assert_eq!(ledger_epoch(&fresh).unwrap(), "ep-1:a2");
}

#[test]
fn checkpoint_failure_rolls_back_completed_operation_and_usage() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "tool", "request").unwrap();
    let mut boundary = state(1, 1);
    boundary["workspace_snapshot_ref"] = json!({"digest":"missing"});
    let mut sink = store.sink("ep-1", "ep-1:a1", 1, "lease-1");
    assert!(
        sink.commit_checkpoint(&boundary, Some(("ep-1:op:0", &json!({"ok":true}))))
            .is_err()
    );
    assert!(store.resume_candidate("ep-1").unwrap().is_none());
    assert_eq!(
        store.unknown_operations("ep-1", "ep-1:a1").unwrap(),
        vec!["ep-1:op:0"]
    );
    assert_eq!(
        ledger
            .admit("ep-1:op:0", "tool", "request")
            .err()
            .unwrap()
            .code,
        "CHECKPOINT_OPERATION_UNKNOWN"
    );
}

#[test]
fn checkpoint_migrates_complete_ledger_to_independent_worker() {
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    let origin = tempfile::tempdir().unwrap();
    let destination = tempfile::tempdir().unwrap();
    let source = store(&origin);
    let target = store(&destination);
    let mut plan = json!({"episode_id":"ep-1","attempt_id":1,"seed":7});
    let mut boundary = state(1, 1);
    boundary["plan_digest"] = json!(uenv_runtime::checkpoint::plan_digest(&plan).unwrap());
    boundary["usage"] = json!({"generation_count":1,"tool_call_count":0,"output_token_count":17});
    let mut ledger = source.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "model", "request").unwrap();
    let result = json!({"generation_id":"g0","response":[{"kind":"text","text":"recorded"}]});
    let manifest = source
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&boundary, Some(("ep-1:op:0", &result)))
        .unwrap();
    let candidate = source.resume_candidate("ep-1").unwrap().unwrap();
    let source_files = LocalFileStore::open(&origin.path().join("files")).unwrap();
    let mut target_files = LocalFileStore::open(&destination.path().join("files")).unwrap();
    let copied = target_files
        .put_bytes(
            &source_files.read(&manifest["state_ref"]).unwrap(),
            "application/json",
        )
        .unwrap();
    assert_eq!(copied, manifest["state_ref"]);
    let log_ref = &candidate.state["operation_log_ref"];
    assert_eq!(
        target_files
            .put_bytes(&source_files.read(log_ref).unwrap(), "application/json")
            .unwrap(),
        *log_ref
    );
    plan["attempt_id"] = json!(2);
    plan["checkpoint_resume"] = json!({"manifest":manifest,"state":candidate.state});
    target.import_resume(&plan).unwrap();
    // Import is repeatable, but the operation can only be replayed.
    target.import_resume(&plan).unwrap();
    match target
        .ledger("ep-1", "ep-1:a1")
        .admit("ep-1:op:0", "model", "request")
        .unwrap()
    {
        OperationAdmission::Replay(value) => assert_eq!(value, result),
        OperationAdmission::Execute => panic!("migrated operation executed again"),
    }
    assert_eq!(
        target.resume_candidate("ep-1").unwrap().unwrap().state["usage"]["output_token_count"],
        17
    );
    let mut missing = plan.clone();
    missing["checkpoint_resume"]["state"]["replay_artifacts"] = json!([{}]);
    assert!(target.import_resume(&missing).is_err());
}

#[test]
fn oversized_operation_log_refuses_before_completing_operation() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "tool", "d").unwrap();
    let huge = json!({"text":"x".repeat(uenv_runtime::checkpoint::CHECKPOINT_LOG_MAX_BYTES/2)});
    let error = store
        .sink("ep-1", "ep-1:a1", 1, "lease-1")
        .commit_checkpoint(&state(1, 1), Some(("ep-1:op:0", &huge)))
        .unwrap_err();
    assert_eq!(error.code, "CHECKPOINT_STATE_TOO_LARGE");
    assert!(store.resume_candidate("ep-1").unwrap().is_none());
    assert_eq!(
        ledger.admit("ep-1:op:0", "tool", "d").err().unwrap().code,
        "CHECKPOINT_OPERATION_UNKNOWN"
    );
}

#[test]
fn forgetting_episode_releases_live_and_durable_resume_claims() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    assert!(store.claim_resume("ep-1", "ep-1:a1", 1, 1, 0).unwrap());
    assert!(!store.claim_resume("ep-1", "ep-1:a1", 1, 1, 1).unwrap());
    store.forget_episode("ep-1").unwrap();
    assert!(store.claim_resume("ep-1", "ep-1:a1", 1, 2, 2).unwrap());
}

#[test]
fn pause_intent_is_scoped_to_attempt_and_lease_across_restart_and_resume_claim() {
    let tmp = tempfile::tempdir().unwrap();
    let first = store(&tmp);
    first.request_pause("ep-1", 1, "lease-1", 10).unwrap();
    drop(first);
    let reopened = store(&tmp);
    assert!(
        reopened
            .sink("ep-1", "ep-1:a1", 1, "lease-1")
            .pause_requested()
    );
    assert!(
        !reopened
            .sink("ep-1", "ep-1:a1", 1, "wrong-lease")
            .pause_requested()
    );
    assert!(
        !reopened
            .sink("ep-1", "ep-1:a1", 2, "lease-2")
            .pause_requested()
    );
    // Same-attempt crash recovery retains a not-yet-consumed request.
    assert!(reopened.claim_resume("ep-1", "ep-1:a1", 1, 1, 11).unwrap());
    assert!(
        reopened
            .sink("ep-1", "ep-1:a1", 1, "lease-1")
            .pause_requested()
    );
    // A new request may arrive before the resumed executor claims its checkpoint.
    reopened.request_pause("ep-1", 2, "lease-2", 12).unwrap();
    assert!(reopened.claim_resume("ep-1", "ep-1:a1", 2, 2, 13).unwrap());
    reopened.clear_pause("ep-1", 1).unwrap();
    assert!(
        reopened
            .sink("ep-1", "ep-1:a1", 2, "lease-2")
            .pause_requested()
    );
    assert!(
        !reopened
            .sink("ep-1", "ep-1:a1", 1, "lease-1")
            .pause_requested()
    );
}

#[test]
fn legacy_unfenced_pause_is_dropped_without_deleting_operation_history() {
    let tmp = tempfile::tempdir().unwrap();
    let original = store(&tmp);
    original
        .ledger("ep-1", "ep-1:a1")
        .admit("ep-1:op:0", "tool", "request")
        .unwrap();
    drop(original);
    let path = tmp.path().join("checkpoints.db");
    let db = rusqlite::Connection::open(&path).unwrap();
    db.execute_batch(
        "DROP TABLE pause_requests; CREATE TABLE pause_requests(episode_id TEXT PRIMARY KEY,requested_at_ms INTEGER NOT NULL);
        INSERT INTO pause_requests VALUES('ep-1',10);",
    )
    .unwrap();
    drop(db);
    let upgraded = store(&tmp);
    assert!(!upgraded.pause_requested("ep-1", 1, "lease-1").unwrap());
    assert_eq!(
        upgraded.unknown_operations("ep-1", "ep-1:a1").unwrap(),
        vec!["ep-1:op:0"]
    );
    upgraded.request_pause("ep-1", 1, "lease-1", 11).unwrap();
    drop(upgraded);
    let reopened = store(&tmp);
    assert!(reopened.pause_requested("ep-1", 1, "lease-1").unwrap());
    assert_eq!(
        reopened.unknown_operations("ep-1", "ep-1:a1").unwrap(),
        vec!["ep-1:op:0"]
    );
}
