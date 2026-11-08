//! Offline collection never infers successful transfer from the old ACK bit.
use serde_json::{Value, json};
use uenv_common::{ports::FileStore, storage::StorageAccess};
use uenv_worker::{
    application::checkpoint::{CheckpointStore, prune_checkpoints},
    infrastructure::{repository::WorkerLedger, storage_binding::bind_worker},
};
fn setup() -> (tempfile::TempDir, std::sync::Arc<CheckpointStore>) {
    let temp = tempfile::tempdir().unwrap();
    let ledger = WorkerLedger::open(&temp.path().join("worker.db")).unwrap();
    let access = StorageAccess::service(&temp.path().join("files")).unwrap();
    bind_worker(&access, &ledger.storage_identity().unwrap()).unwrap();
    drop(access);
    drop(ledger);
    let store = CheckpointStore::open(
        &temp.path().join("checkpoints.db"),
        &temp.path().join("files"),
    )
    .unwrap();
    (temp, store)
}
fn boundary(store: &std::sync::Arc<CheckpointStore>, id: &str, attempt: u64) -> Value {
    store.sink(id,"epoch",attempt,"lease").commit_checkpoint(&json!({"version":2,"episode_id":id,"epoch":"epoch","attempt_id":attempt,
        "plan_digest":"digest","next_operation_seq":0,"next_generation_index":0,
        "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},"current_observation":{},"seed":0,"pending_operation":null}),None).unwrap()
}
fn receipt(root: &std::path::Path, id: &str, attempt: u64, accepted: &str, acked: bool) {
    rusqlite::Connection::open(root.join("worker.db")).unwrap().execute(
        "INSERT INTO executions(episode_id,attempt_id,dispatch,result,acked,delivery_disposition) VALUES(?,?,'{}','{\"cleanup_status\":\"completed\"}',?,?)",
        rusqlite::params![id,attempt,acked,accepted]).unwrap();
}
#[test]
fn only_unreachable_registered_and_accepted_objects_are_removed_idempotently() {
    let (temp, store) = setup();
    let root = temp.path();
    let manifest = boundary(&store, "e", 1);
    receipt(root, "e", 1, "accepted", true);
    let protected = prune_checkpoints(&root.join("worker.db"), &root.join("files"), false).unwrap();
    assert_eq!(protected["candidate_files"], 0);
    store.forget_episode("e").unwrap();
    let access = StorageAccess::service(&root.join("files")).unwrap();
    let orphan = access
        .file_store()
        .put_bytes(b"unregistered crash write", "text/plain")
        .unwrap();
    assert_eq!(
        prune_checkpoints(&root.join("worker.db"), &root.join("files"), true)
            .unwrap_err()
            .code,
        "FILE_STORE_IN_USE"
    );
    drop(access);
    let dry = prune_checkpoints(&root.join("worker.db"), &root.join("files"), false).unwrap();
    assert_eq!(dry["candidate_files"], 2);
    assert_eq!(dry["removed_files"], 0);
    assert_eq!(dry["unknown_objects"], 1);
    let applied = prune_checkpoints(&root.join("worker.db"), &root.join("files"), true).unwrap();
    assert_eq!(applied["removed_files"], 2);
    let again = prune_checkpoints(&root.join("worker.db"), &root.join("files"), true).unwrap();
    assert_eq!(again["removed_files"], 0);
    assert_eq!(again["removed_bytes"], 0);
    let files = uenv_common::storage::LocalFileStore::open(&root.join("files")).unwrap();
    assert!(files.read(&manifest["state_ref"]).is_err());
    assert_eq!(files.read(&orphan).unwrap(), b"unregistered crash write");
}
#[test]
fn obsolete_unknown_shared_and_pending_uploads_are_protected() {
    let (temp, store) = setup();
    let root = temp.path();
    let a = boundary(&store, "a", 1);
    let b = boundary(&store, "b", 1);
    receipt(root, "a", 1, "accepted", true);
    receipt(root, "b", 1, "obsolete", true);
    store.forget_episode("a").unwrap();
    store.forget_episode("b").unwrap();
    let report = prune_checkpoints(&root.join("worker.db"), &root.join("files"), true).unwrap();
    assert_eq!(report["removed_files"], 1);
    assert_eq!(report["unknown_delivery_files"], 2);
    let files = uenv_common::storage::LocalFileStore::open(&root.join("files")).unwrap();
    assert!(files.read(&a["state_ref"]).is_err());
    assert!(files.read(&b["state_ref"]).is_ok());
    drop(files);
    receipt(root, "pending", 1, "unknown", false);
    assert_eq!(
        prune_checkpoints(&root.join("worker.db"), &root.join("files"), true)
            .unwrap_err()
            .code,
        "CHECKPOINT_MAINTENANCE_BUSY"
    );
}
#[test]
fn binding_and_corruption_fail_closed_before_any_delete() {
    let (temp, store) = setup();
    let root = temp.path();
    let manifest = boundary(&store, "e", 1);
    receipt(root, "e", 1, "accepted", true);
    store.forget_episode("e").unwrap();
    std::fs::write(root.join("files/.worker-identity"), "wrong").unwrap();
    assert_eq!(
        prune_checkpoints(&root.join("worker.db"), &root.join("files"), true)
            .unwrap_err()
            .code,
        "FILE_STORE_WORKER_MISMATCH"
    );
    let ledger = WorkerLedger::open(&root.join("worker.db")).unwrap();
    std::fs::write(
        root.join("files/.worker-identity"),
        ledger.storage_identity().unwrap(),
    )
    .unwrap();
    drop(ledger);
    let digest = manifest["state_ref"]["digest"]
        .as_str()
        .unwrap()
        .strip_prefix("sha256:")
        .unwrap();
    std::fs::write(
        root.join("files/objects").join(&digest[..2]).join(digest),
        "corruption",
    )
    .unwrap();
    assert_eq!(
        prune_checkpoints(&root.join("worker.db"), &root.join("files"), false).unwrap()["corrupt_files"],
        1
    );
    assert_eq!(
        prune_checkpoints(&root.join("worker.db"), &root.join("files"), true)
            .unwrap_err()
            .code,
        "CHECKPOINT_MAINTENANCE_CORRUPT_OBJECT"
    );
}
