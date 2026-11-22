//! Durable checkpoint store for mid-episode resume.
//!
//! The operation ledger and the checkpoint manifest log live in one SQLite
//! database next to the Worker ledger. Checkpoint state objects themselves
//! live in the content-addressed file store: the sink writes and verifies the
//! object first and only then commits the manifest row, so a committed
//! manifest always points at a verified object. Manifest rows are never
//! updated; recovery reads the newest committed generation.

#[path = "checkpoint_gc.rs"]
mod maintenance;
pub use maintenance::prune_checkpoints;
#[path = "recovery_telemetry.rs"]
mod telemetry;
use rusqlite::Connection;
use rusqlite::OptionalExtension;
use rusqlite::TransactionBehavior;
use rusqlite::params;
use serde_json::Value;
use serde_json::json;
use std::path::Path;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use uenv_common::ports::Clock;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;
use uenv_contracts::{ControlError, string, u64_field};
use uenv_runtime::checkpoint::{
    CHECKPOINT_DIVERGED, CHECKPOINT_OPERATION_UNKNOWN, CHECKPOINT_STATE_INVALID, sha256_hex,
};
use uenv_runtime::ports::{CheckpointSink, OperationAdmission, OperationLedger};

fn db_error(_: rusqlite::Error) -> ControlError {
    ControlError::new("CHECKPOINT_STORE_FAILED")
}

/// Ledger epoch for one attempt: a resumed attempt reuses the checkpoint's
/// epoch (same rollout, shared ledger); a fresh attempt starts a new epoch
/// and therefore never inherits a blocked or completed ledger.
pub fn ledger_epoch(plan: &Value) -> Result<String> {
    if let Some(epoch) = plan
        .pointer("/checkpoint_resume/manifest/epoch")
        .and_then(Value::as_str)
    {
        return Ok(epoch.to_owned());
    }
    Ok(format!(
        "{}:a{}",
        uenv_contracts::string(plan, "episode_id")?,
        u64_field(plan, "attempt_id")?
    ))
}

fn encode(value: &Value) -> Result<String> {
    String::from_utf8(canonical_bytes(value)?)
        .map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))
}

fn decode(raw: String) -> Result<Value> {
    serde_json::from_slice(raw.as_bytes()).map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))
}

/// Snapshot bytes use the existing preparation free-space floor. Checking
/// every bounded write prevents one large workspace from filling the store;
/// the same storage-capacity reader is shared with preparation admission.
/// This guard is not a filesystem quota and never deletes shared CAS objects.
pub(super) struct SnapshotStorageGuard<'a> {
    pub files: &'a mut dyn FileStore,
    pub root: &'a Path,
    pub min_free_bytes: u64,
}
impl FileStore for SnapshotStorageGuard<'_> {
    fn put_bytes(&mut self, content: &[u8], media_type: &str) -> Result<Value> {
        let (_, available) = uenv_runtime::backends::storage_capacity(self.root)
            .map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_STORAGE_FULL"))?;
        if available
            < self
                .min_free_bytes
                .saturating_add((content.len() as u64).saturating_mul(2))
        {
            return Err(ControlError::new("WORKSPACE_SNAPSHOT_STORAGE_FULL"));
        }
        self.files.put_bytes(content, media_type)
    }
    fn read(&self, reference: &Value) -> Result<Vec<u8>> {
        self.files.read(reference)
    }
    fn open_reader(&self, reference: &Value) -> Result<Box<dyn std::io::Read>> {
        self.files.open_reader(reference)
    }
}

pub struct CheckpointStore {
    db: Mutex<Connection>,
    files_root: PathBuf,
    phase_sample_cursor: std::sync::atomic::AtomicUsize,
    observations: Mutex<std::collections::BTreeMap<(String, u64), telemetry::Observation>>,
    live_claims: Mutex<std::collections::BTreeSet<(String, String, u64)>>,
}

/// A committed checkpoint that recovery may resume from.
pub struct ResumeCandidate {
    pub epoch: String,
    pub manifest: Value,
    pub state: Value,
}

impl CheckpointStore {
    pub fn open(db_path: &Path, files_root: &Path) -> Result<Arc<Self>> {
        let db = Connection::open(db_path).map_err(db_error)?;
        db.busy_timeout(std::time::Duration::from_secs(5))
            .map_err(db_error)?;
        db.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
             CREATE TABLE IF NOT EXISTS episode_operations(
               episode_id TEXT NOT NULL, epoch TEXT NOT NULL, operation_id TEXT NOT NULL,
               kind TEXT NOT NULL, request_digest TEXT NOT NULL,
               state TEXT NOT NULL, result TEXT, updated_at_ms INTEGER NOT NULL,
               PRIMARY KEY(episode_id, epoch, operation_id));
             CREATE TABLE IF NOT EXISTS checkpoints(
               episode_id TEXT NOT NULL, epoch TEXT NOT NULL, generation INTEGER NOT NULL,
               manifest TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
               PRIMARY KEY(episode_id, epoch, generation));
             CREATE TABLE IF NOT EXISTS resume_claims(
               episode_id TEXT NOT NULL, epoch TEXT NOT NULL, generation INTEGER NOT NULL,
               attempt_id INTEGER NOT NULL, claimed_at_ms INTEGER NOT NULL,
               PRIMARY KEY(episode_id, epoch, generation));
             CREATE TABLE IF NOT EXISTS checkpoint_costs(
               episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,phase TEXT NOT NULL,
               sample TEXT NOT NULL,created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id,phase));
             CREATE TABLE IF NOT EXISTS checkpoint_objects(
               digest TEXT PRIMARY KEY,reference TEXT NOT NULL,kind TEXT NOT NULL,
               first_seen_at_ms INTEGER NOT NULL,reclaimed_at_ms INTEGER);
             CREATE TABLE IF NOT EXISTS checkpoint_object_uses(
               digest TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,
               PRIMARY KEY(digest,episode_id,attempt_id));
             CREATE TABLE IF NOT EXISTS pause_requests(
               episode_id TEXT PRIMARY KEY, requested_at_ms INTEGER NOT NULL,
               attempt_id INTEGER NOT NULL, lease_id TEXT NOT NULL);",
        )
        .map_err(db_error)?;
        let columns = db
            .prepare("PRAGMA table_info(pause_requests)")
            .map_err(db_error)?
            .query_map([], |row| row.get::<_, String>(1))
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?;
        if !columns.iter().any(|column| column == "attempt_id") {
            // The Server owns durable pause_requested and will redeliver it.
            // Old episode-only intents have no safe attempt/lease attribution.
            db.execute_batch(
                "BEGIN IMMEDIATE;
                ALTER TABLE pause_requests ADD COLUMN attempt_id INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE pause_requests ADD COLUMN lease_id TEXT NOT NULL DEFAULT '';
                DELETE FROM pause_requests;
                COMMIT;",
            )
            .map_err(db_error)?;
        }
        Ok(Arc::new(Self {
            db: Mutex::new(db),
            files_root: files_root.to_path_buf(),
            live_claims: Mutex::new(Default::default()),
            observations: Default::default(),
            phase_sample_cursor: Default::default(),
        }))
    }

    fn lock(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.db
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))
    }

    pub fn ledger(self: &Arc<Self>, episode_id: &str, epoch: &str) -> Box<dyn OperationLedger> {
        self.ledger_for_attempt(episode_id, epoch, None)
    }

    pub(crate) fn ledger_for_attempt(
        self: &Arc<Self>,
        episode_id: &str,
        epoch: &str,
        attempt_id: Option<u64>,
    ) -> Box<dyn OperationLedger> {
        Box::new(LedgerHandle {
            store: self.clone(),
            episode_id: episode_id.to_owned(),
            epoch: epoch.to_owned(),
            attempt_id,
        })
    }

    pub fn sink(
        self: &Arc<Self>,
        episode_id: &str,
        epoch: &str,
        attempt_id: u64,
        lease_id: &str,
    ) -> Box<dyn CheckpointSink> {
        Box::new(SinkHandle {
            store: self.clone(),
            episode_id: episode_id.to_owned(),
            epoch: epoch.to_owned(),
            attempt_id,
            lease_id: lease_id.to_owned(),
        })
    }

    /// Newest committed checkpoint for one episode across ledger epochs.
    pub fn resume_candidate(&self, episode_id: &str) -> Result<Option<ResumeCandidate>> {
        let db = self.lock()?;
        let row: Option<(String, String)> = db
            .query_row(
                "SELECT epoch,manifest FROM checkpoints WHERE episode_id=? \
                 ORDER BY created_at_ms DESC, generation DESC LIMIT 1",
                params![episode_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        let Some((epoch, raw)) = row else {
            return Ok(None);
        };
        let manifest = decode(raw)?;
        drop(db);
        // The object must verify locally; a manifest whose object is missing
        // or corrupt is not a resume candidate (orphan/mismatch handling).
        let files = LocalFileStore::open(&self.files_root)?;
        if u64_field(&manifest["state_ref"], "size_bytes")?
            > uenv_runtime::checkpoint::CHECKPOINT_STATE_MAX_BYTES as u64
        {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
        let bytes = files.read(&manifest["state_ref"])?;
        let state: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))?;
        if sha256_hex(&bytes) != string(&manifest["state_ref"], "digest")? {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
        if state.get("version").and_then(Value::as_u64)
            != Some(uenv_runtime::checkpoint::CHECKPOINT_STATE_VERSION)
        {
            return Err(ControlError::new(
                uenv_runtime::checkpoint::CHECKPOINT_VERSION_UNSUPPORTED,
            ));
        }
        uenv_runtime::checkpoint::read_operation_log(&state, &files)?;
        Ok(Some(ResumeCandidate {
            epoch,
            manifest,
            state,
        }))
    }

    /// Import a digest-verified checkpoint into this Worker's authoritative
    /// ledger. The complete prefix is required even when this is a fresh
    /// Worker; no missing row may silently become a fresh operation.
    pub fn import_resume(&self, plan: &Value) -> Result<()> {
        let state = uenv_runtime::checkpoint::validate_resume(plan)?;
        let manifest = &plan["checkpoint_resume"]["manifest"];
        let episode = string(&state, "episode_id")?;
        let epoch = string(&state, "epoch")?;
        let files = LocalFileStore::open(&self.files_root)?;
        let expanded = uenv_runtime::checkpoint::read_operation_log(&state, &files)?;
        let operations = uenv_runtime::checkpoint::validate_operations(&expanded)?;
        for reference in uenv_runtime::checkpoint::replay_artifact_references(&state)? {
            files.open_reader(&reference)?;
        }
        if let Some(reference) = state.get("workspace_snapshot_ref").filter(|v| !v.is_null()) {
            files.open_reader(reference)?;
        }
        for reference in state
            .get("workspace_chunks")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            files.open_reader(reference)?;
        }
        let mut db = self.lock()?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        for operation in operations {
            let id = string(operation, "operation_id")?;
            let previous: Option<(String,String,String,Option<String>)> = tx.query_row(
                "SELECT kind,request_digest,state,result FROM episode_operations WHERE episode_id=? AND epoch=? AND operation_id=?",
                params![episode,epoch,id], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?)),
            ).optional().map_err(db_error)?;
            if let Some((kind, digest, status, result)) = previous {
                if kind != string(operation, "kind")?
                    || digest != string(operation, "request_digest")?
                    || status != "completed"
                    || result.map(decode).transpose()?.as_ref() != operation.get("result")
                {
                    return Err(ControlError::new(CHECKPOINT_DIVERGED));
                }
            } else {
                tx.execute("INSERT INTO episode_operations(episode_id,epoch,operation_id,kind,request_digest,state,result,updated_at_ms) VALUES(?,?,?,?,?,'completed',?,?)",
                    params![episode,epoch,id,string(operation,"kind")?,string(operation,"request_digest")?,encode(&operation["result"])?,u64_field(manifest,"created_at_ms")?]).map_err(db_error)?;
            }
        }
        // Atomic commit prevents a completed operation beyond the imported
        // boundary. Accepted tools still block; an unknown model may be retried.
        let mut q = tx.prepare("SELECT operation_id,kind,state FROM episode_operations WHERE episode_id=? AND epoch=?").map_err(db_error)?;
        let rows = q
            .query_map(params![episode, epoch], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            })
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?;
        drop(q);
        let count = u64_field(&state, "next_operation_seq")?;
        for (id, kind, status) in rows {
            let seq = id
                .strip_prefix(&format!("{episode}:op:"))
                .and_then(|s| s.parse::<u64>().ok())
                .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
            if seq >= count && (status == "completed" || kind != "model") {
                return Err(ControlError::new(CHECKPOINT_OPERATION_UNKNOWN));
            }
        }
        tx.execute("INSERT OR IGNORE INTO checkpoints(episode_id,epoch,generation,manifest,created_at_ms) VALUES(?,?,?,?,?)",
            params![episode,epoch,u64_field(manifest,"generation")?,encode(manifest)?,u64_field(manifest,"created_at_ms")?]).map_err(db_error)?;
        tx.commit().map_err(db_error)
    }

    /// Operations admitted but never completed in this epoch whose effects
    /// are unknown after a crash, so automatic resume must not proceed.
    /// Model generations are excluded: a generation has no environment side
    /// effect and the agent never observed its result (operations are
    /// strictly sequential, so a later operation could only exist after the
    /// generation completed), which makes re-issuing it safe. Tool calls may
    /// have mutated the environment and always block.
    pub fn unknown_operations(&self, episode_id: &str, epoch: &str) -> Result<Vec<String>> {
        let db = self.lock()?;
        let mut statement = db
            .prepare(
                "SELECT operation_id FROM episode_operations \
                 WHERE episode_id=? AND epoch=? AND state='accepted' AND kind<>'model' ORDER BY operation_id",
            )
            .map_err(db_error)?;
        let rows = statement
            .query_map(params![episode_id, epoch], |row| row.get(0))
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<String>, _>>()
            .map_err(db_error)?;
        Ok(rows)
    }

    /// Atomically claim one checkpoint generation for a resuming attempt.
    /// Reclaiming the same attempt after process recovery is idempotent.
    /// Another attempt cannot consume that generation. The Worker admission
    /// gate and durable dispatch claim prevent concurrent same-attempt runs.
    pub fn claim_resume(
        &self,
        episode_id: &str,
        epoch: &str,
        generation: u64,
        attempt_id: u64,
        now: u64,
    ) -> Result<bool> {
        // Worker main holds the existing exclusive database ownership lock
        // before opening this store. Only a new daemon incarnation may reclaim
        // its durable attempt; duplicate execution in this process is fenced.
        let mut live = self
            .live_claims
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))?;
        let key = (episode_id.to_owned(), epoch.to_owned(), generation);
        if live.contains(&key) {
            return Ok(false);
        }
        let db = self.lock()?;
        let inserted = db
            .execute(
                "INSERT INTO resume_claims(episode_id,epoch,generation,attempt_id,claimed_at_ms) VALUES(?,?,?,?,?) \
                 ON CONFLICT(episode_id,epoch,generation) DO UPDATE SET claimed_at_ms=excluded.claimed_at_ms \
                 WHERE resume_claims.attempt_id=excluded.attempt_id",
                params![episode_id, epoch, generation, attempt_id, now],
            )
            .map_err(db_error)?;
        if inserted == 1 {
            live.insert(key);
        }
        Ok(inserted == 1)
    }

    pub fn request_pause(
        &self,
        episode_id: &str,
        attempt_id: u64,
        lease_id: &str,
        now: u64,
    ) -> Result<()> {
        let db = self.lock()?;
        db.execute(
            "INSERT INTO pause_requests(episode_id,requested_at_ms,attempt_id,lease_id) VALUES(?,?,?,?) \
             ON CONFLICT(episode_id) DO UPDATE SET requested_at_ms=excluded.requested_at_ms,attempt_id=excluded.attempt_id,lease_id=excluded.lease_id \
             WHERE pause_requests.attempt_id!=excluded.attempt_id OR pause_requests.lease_id!=excluded.lease_id",
            params![episode_id, now, attempt_id, lease_id],
        )
        .map_err(db_error)?;
        Ok(())
    }

    pub fn pause_requested(
        &self,
        episode_id: &str,
        attempt_id: u64,
        lease_id: &str,
    ) -> Result<bool> {
        let db = self.lock()?;
        let found: Option<i64> = db
            .query_row(
                "SELECT requested_at_ms FROM pause_requests WHERE episode_id=? AND attempt_id=? AND lease_id=?",
                params![episode_id, attempt_id, lease_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?;
        Ok(found.is_some())
    }

    pub fn clear_pause(&self, episode_id: &str, attempt_id: u64) -> Result<()> {
        let db = self.lock()?;
        db.execute(
            "DELETE FROM pause_requests WHERE episode_id=? AND attempt_id=?",
            params![episode_id, attempt_id],
        )
        .map_err(db_error)?;
        Ok(())
    }

    /// Remove ledger/checkpoint rows for an episode whose rollout is over.
    /// Called when a terminal result is durable; keeps the store bounded.
    pub fn forget_episode(&self, episode_id: &str) -> Result<()> {
        // Match claim_resume's live -> database order.
        let mut live = self
            .live_claims
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))?;
        let mut db = self.lock()?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        for table in [
            "episode_operations",
            "checkpoints",
            "resume_claims",
            "pause_requests",
        ] {
            tx.execute(
                &format!("DELETE FROM {table} WHERE episode_id=?"),
                params![episode_id],
            )
            .map_err(db_error)?;
        }
        tx.commit().map_err(db_error)?;
        live.retain(|(episode, _, _)| episode != episode_id);
        Ok(())
    }
}

struct LedgerHandle {
    store: Arc<CheckpointStore>,
    episode_id: String,
    epoch: String,
    attempt_id: Option<u64>,
}

impl OperationLedger for LedgerHandle {
    fn admit(
        &mut self,
        operation_id: &str,
        kind: &str,
        request_digest: &str,
    ) -> Result<OperationAdmission> {
        let db = self.store.lock()?;
        let existing: Option<(String, String, String, Option<String>)> = db
            .query_row(
                "SELECT kind,request_digest,state,result FROM episode_operations \
                 WHERE episode_id=? AND epoch=? AND operation_id=?",
                params![self.episode_id, self.epoch, operation_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()
            .map_err(db_error)?;
        match existing {
            None => {
                self.store.new_operation(&self.episode_id, self.attempt_id);
                db.execute(
                    "INSERT INTO episode_operations(episode_id,epoch,operation_id,kind,request_digest,state,result,updated_at_ms) \
                     VALUES(?,?,?,?,?,'accepted',NULL,?)",
                    params![
                        self.episode_id,
                        self.epoch,
                        operation_id,
                        kind,
                        request_digest,
                        uenv_common::ports::SystemClock.unix_time_ms()
                    ],
                )
                .map_err(db_error)?;
                Ok(OperationAdmission::Execute)
            }
            Some((stored_kind, digest, state, result)) => {
                if digest != request_digest || stored_kind != kind {
                    return Err(ControlError::new(CHECKPOINT_DIVERGED));
                }
                match state.as_str() {
                    "completed" => {
                        let value = result
                            .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))
                            .and_then(decode)?;
                        Ok(OperationAdmission::Replay(value))
                    }
                    // Admitted but never completed. A model generation has
                    // no environment side effect and its result was never
                    // observed, so re-issuing the identical request is safe;
                    // the row stays accepted until the new execution
                    // completes it. A tool call may already have mutated
                    // the environment: never blindly re-execute it.
                    _ if stored_kind == "model" => {
                        self.store.new_operation(&self.episode_id, self.attempt_id);
                        Ok(OperationAdmission::Execute)
                    }
                    _ => Err(ControlError::new(CHECKPOINT_OPERATION_UNKNOWN)),
                }
            }
        }
    }
}

struct SinkHandle {
    store: Arc<CheckpointStore>,
    episode_id: String,
    epoch: String,
    attempt_id: u64,
    lease_id: String,
}

impl CheckpointSink for SinkHandle {
    fn checkpoint_started(&mut self) {
        self.store.saving(&self.episode_id, self.attempt_id);
    }

    fn commit_checkpoint(
        &mut self,
        state: &Value,
        completed: Option<(&str, &Value)>,
    ) -> Result<Value> {
        if let Some((_, result)) = completed {
            if canonical_bytes(result)?.len()
                > uenv_runtime::checkpoint::CHECKPOINT_LOG_MAX_BYTES / 2
            {
                return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
            }
        }
        let mut db = self.store.lock()?;
        let tx = db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        if let Some((operation_id, result)) = completed {
            let previous: Option<(String,Option<String>)> = tx.query_row(
                "SELECT state,result FROM episode_operations WHERE episode_id=? AND epoch=? AND operation_id=?",
                params![self.episode_id,self.epoch,operation_id], |r| Ok((r.get(0)?,r.get(1)?)),
            ).optional().map_err(db_error)?;
            match previous {
                Some((status, prior)) if status == "completed" => {
                    if prior.map(decode).transpose()?.as_ref() != Some(result) {
                        return Err(ControlError::new(CHECKPOINT_DIVERGED));
                    }
                }
                Some(_) => {
                    tx.execute("UPDATE episode_operations SET state='completed',result=?,updated_at_ms=? WHERE episode_id=? AND epoch=? AND operation_id=?",
                        params![encode(result)?,uenv_common::ports::SystemClock.unix_time_ms(),self.episode_id,self.epoch,operation_id]).map_err(db_error)?;
                }
                None => return Err(ControlError::new(CHECKPOINT_STATE_INVALID)),
            }
        }
        let count = u64_field(state, "next_operation_seq")?;
        let stored_bytes:u64=tx.query_row("SELECT COALESCE(SUM(length(CAST(result AS BLOB))),0) FROM episode_operations WHERE episode_id=? AND epoch=?",params![self.episode_id,self.epoch],|r|r.get(0)).map_err(db_error)?;
        if count > uenv_runtime::checkpoint::CHECKPOINT_MAX_OPERATIONS
            || stored_bytes > uenv_runtime::checkpoint::CHECKPOINT_LOG_MAX_BYTES as u64 / 2
        {
            return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
        }
        let mut operations = Vec::new();
        for seq in 0..count {
            let id = format!("{}:op:{seq}", self.episode_id);
            let row: Option<(String,String,String,Option<String>)> = tx.query_row(
                "SELECT kind,request_digest,state,result FROM episode_operations WHERE episode_id=? AND epoch=? AND operation_id=?",
                params![self.episode_id,self.epoch,id], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?)),
            ).optional().map_err(db_error)?;
            let (kind, digest, status, result) =
                row.ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
            if status != "completed" {
                return Err(ControlError::new(CHECKPOINT_OPERATION_UNKNOWN));
            }
            operations.push(json!({"operation_id":id,"kind":kind,"request_digest":digest,
                "result": result.map(decode).transpose()?.ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?}));
        }
        let mut state = state.clone();
        state["operations"] = json!(operations);
        uenv_runtime::checkpoint::validate_operations(&state)?;
        // Write and verify every referenced object before committing the
        // database transaction. A crash here rolls the operation back to
        // accepted and leaves only an unreachable immutable object.
        let mut files = LocalFileStore::open(&self.store.files_root)?;
        state["replay_artifacts"] = json!(uenv_runtime::checkpoint::operation_artifact_references(
            &state
        )?);
        let operations = state.as_object_mut().unwrap().remove("operations").unwrap();
        let log_bytes = canonical_bytes(&operations)?;
        if log_bytes.len() > uenv_runtime::checkpoint::CHECKPOINT_LOG_MAX_BYTES {
            return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
        }
        state["operation_log_ref"] = files.put_bytes(&log_bytes, "application/json")?;
        for reference in uenv_runtime::checkpoint::replay_artifact_references(&state)? {
            files.open_reader(&reference)?;
        }
        if let Some(reference) = state.get("workspace_snapshot_ref").filter(|v| !v.is_null()) {
            files.open_reader(reference)?;
        }
        if canonical_bytes(&state)?.len() > uenv_runtime::checkpoint::CHECKPOINT_STATE_MAX_BYTES {
            return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
        }
        let reference = files.put_json(&state)?;
        let bytes = files.read(&reference)?;
        if sha256_hex(&bytes) != string(&reference, "digest")? {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
        let now = uenv_common::ports::SystemClock.unix_time_ms();
        let generation: u64 = tx.query_row("SELECT COALESCE(MAX(generation),0)+1 FROM checkpoints WHERE episode_id=? AND epoch=?",
            params![self.episode_id,self.epoch], |r| r.get(0)).map_err(db_error)?;
        let mut manifest = json!({
            "checkpoint_id":format!("{}:{}:g{}",self.episode_id,self.epoch,generation),
            "episode_id":self.episode_id,"epoch":self.epoch,"generation":generation,
            "attempt_id":u64_field(&state,"attempt_id")?,"state_ref":reference,
            "plan_digest":string(&state,"plan_digest")?,"next_operation_seq":count,"created_at_ms":now,
        });
        if let Some(reference) = state.get("workspace_snapshot_ref").filter(|v| !v.is_null()) {
            manifest["workspace_snapshot_ref"] = reference.clone();
        }
        // Only objects written by the checkpoint writer become GC candidates.
        // Referenced user artifacts remain roots, never assumed exclusive.
        let mut owned = vec![
            (reference.clone(), "state"),
            (state["operation_log_ref"].clone(), "log"),
        ];
        if let Some(workspace) = state.get("workspace_snapshot_ref").filter(|v| !v.is_null()) {
            owned.push((workspace.clone(), "workspace"));
        }
        for chunk in state["workspace_chunks"].as_array().into_iter().flatten() {
            owned.push((chunk.clone(), "chunk"));
        }
        let mut seen = std::collections::BTreeSet::new();
        let mut payload_bytes = 0_u64;
        for (object, kind) in &owned {
            let digest = string(&object, "digest")?;
            if seen.insert(digest) {
                payload_bytes = payload_bytes.saturating_add(u64_field(object, "size_bytes")?);
            }
            files.open_reader(object)?;
            tx.execute("INSERT INTO checkpoint_objects(digest,reference,kind,first_seen_at_ms) VALUES(?,?,?,?) ON CONFLICT(digest) DO UPDATE SET reclaimed_at_ms=NULL",params![digest,encode(&object)?,kind,now]).map_err(db_error)?;
            tx.execute("INSERT OR IGNORE INTO checkpoint_object_uses(digest,episode_id,attempt_id) VALUES(?,?,?)",params![digest,self.episode_id,self.attempt_id]).map_err(db_error)?;
        }
        tx.execute("INSERT INTO checkpoints(episode_id,epoch,generation,manifest,created_at_ms) VALUES(?,?,?,?,?)",
            params![self.episode_id,self.epoch,generation,encode(&manifest)?,now]).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        drop(db);
        self.store
            .saved(&self.episode_id, self.attempt_id, &manifest, payload_bytes);
        Ok(manifest)
    }

    fn invalidate(&mut self) -> Result<()> {
        self.store.invalidated(&self.episode_id, self.attempt_id);
        self.store
            .lock()?
            .execute(
                "DELETE FROM checkpoints WHERE episode_id=? AND epoch=?",
                params![self.episode_id, self.epoch],
            )
            .map_err(db_error)?;
        Ok(())
    }

    fn pause_requested(&mut self) -> bool {
        self.store
            .pause_requested(&self.episode_id, self.attempt_id, &self.lease_id)
            .unwrap_or(false)
    }

    fn last_manifest(&self) -> Option<Value> {
        let db = self.store.lock().ok()?;
        let raw: Option<String> = db
            .query_row(
                "SELECT manifest FROM checkpoints WHERE episode_id=? AND epoch=? \
                 ORDER BY generation DESC LIMIT 1",
                params![self.episode_id, self.epoch],
                |row| row.get(0),
            )
            .optional()
            .ok()??;
        raw.and_then(|raw| decode(raw).ok())
    }
}
