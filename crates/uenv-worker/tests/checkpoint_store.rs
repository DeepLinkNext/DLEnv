//! R2 durable checkpoint: ledger admission rules, manifest commit order,
//! resume fencing and unknown-operation blocking.
use serde_json::json;
use uenv_runtime::ports::{CheckpointSink, OperationAdmission, OperationLedger};
use uenv_worker::application::checkpoint::{CheckpointStore, ledger_epoch};

fn store(tmp: &tempfile::TempDir) -> std::sync::Arc<CheckpointStore> {
    CheckpointStore::open(&tmp.path().join("checkpoints.db"), &tmp.path().join("files")).unwrap()
}

fn state(attempt: u64, seq: u64) -> serde_json::Value {
    json!({
        "version": 1,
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
    ledger
        .complete("ep-1:op:0", &json!({"text": "hello"}))
        .unwrap();
    // Same digest after a restart: replay the recorded result, do not execute.
    let mut reopened = store.ledger("ep-1", "ep-1:a1");
    match reopened.admit("ep-1:op:0", "model", "d0").unwrap() {
        OperationAdmission::Replay(result) => assert_eq!(result, json!({"text": "hello"})),
        OperationAdmission::Execute => panic!("completed operation must replay"),
    }
    // Completing again with the identical result is idempotent.
    reopened
        .complete("ep-1:op:0", &json!({"text": "hello"}))
        .unwrap();
}

#[test]
fn ledger_blocks_diverged_and_unknown_operations() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut ledger = store.ledger("ep-1", "ep-1:a1");
    ledger.admit("ep-1:op:0", "tool", "d0").unwrap();
    ledger.complete("ep-1:op:0", &json!({"ok": true})).unwrap();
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
    ledger
        .complete("ep-1:op:2", &json!({"text": "regenerated"}))
        .unwrap();
    match ledger.admit("ep-1:op:2", "model", "d2").unwrap() {
        OperationAdmission::Replay(result) => {
            assert_eq!(result, json!({"text": "regenerated"}))
        }
        OperationAdmission::Execute => panic!("completed generation must replay"),
    }
    // Completing with a different result than recorded also diverges.
    let error = ledger
        .complete("ep-1:op:0", &json!({"ok": false}))
        .unwrap_err();
    assert_eq!(error.code, "CHECKPOINT_DIVERGED");
}

#[test]
fn manifest_commits_only_after_the_state_object_verifies() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    let mut sink = store.sink("ep-1", "ep-1:a1");
    let first = sink.commit_checkpoint(&state(1, 1)).unwrap();
    assert_eq!(first["generation"], 1);
    let second = sink.commit_checkpoint(&state(1, 2)).unwrap();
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
    let mut sink = store.sink("ep-1", "ep-1:a1");
    let manifest = sink.commit_checkpoint(&state(1, 1)).unwrap();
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
    let store = store(&tmp);
    assert!(store.claim_resume("ep-1", "ep-1:a1", 3, 2, 100).unwrap());
    // A second attempt claiming the same generation is fenced out.
    assert!(!store.claim_resume("ep-1", "ep-1:a1", 3, 3, 101).unwrap());
    // A newer generation remains claimable.
    assert!(store.claim_resume("ep-1", "ep-1:a1", 4, 3, 102).unwrap());
}

#[test]
fn pause_requests_are_idempotent_and_cleared() {
    let tmp = tempfile::tempdir().unwrap();
    let store = store(&tmp);
    assert!(!store.pause_requested("ep-1").unwrap());
    store.request_pause("ep-1", 10).unwrap();
    store.request_pause("ep-1", 11).unwrap();
    assert!(store.pause_requested("ep-1").unwrap());
    store.clear_pause("ep-1").unwrap();
    assert!(!store.pause_requested("ep-1").unwrap());
    // Terminal cleanup removes every trace of the episode.
    store.request_pause("ep-1", 12).unwrap();
    store.forget_episode("ep-1").unwrap();
    assert!(!store.pause_requested("ep-1").unwrap());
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
