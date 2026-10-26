//! Durable checkpoint store for mid-episode resume.
//!
//! The operation ledger and the checkpoint manifest log live in one SQLite
//! database next to the Worker ledger. Checkpoint state objects themselves
//! live in the content-addressed file store: the sink writes and verifies the
//! object first and only then commits the manifest row, so a committed
//! manifest always points at a verified object. Manifest rows are never
//! updated; recovery reads the newest committed generation.

use rusqlite::Connection;
use rusqlite::OptionalExtension;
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
    serde_json::from_slice(raw.as_bytes())
        .map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))
}

pub struct CheckpointStore {
    db: Mutex<Connection>,
    files_root: PathBuf,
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
             CREATE TABLE IF NOT EXISTS pause_requests(
               episode_id TEXT PRIMARY KEY, requested_at_ms INTEGER NOT NULL);",
        )
        .map_err(db_error)?;
        Ok(Arc::new(Self {
            db: Mutex::new(db),
            files_root: files_root.to_path_buf(),
        }))
    }

    fn lock(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.db
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))
    }

    pub fn ledger(
        self: &Arc<Self>,
        episode_id: &str,
        epoch: &str,
    ) -> Box<dyn OperationLedger> {
        Box::new(LedgerHandle {
            store: self.clone(),
            episode_id: episode_id.to_owned(),
            epoch: epoch.to_owned(),
        })
    }

    pub fn sink(
        self: &Arc<Self>,
        episode_id: &str,
        epoch: &str,
    ) -> Box<dyn CheckpointSink> {
        Box::new(SinkHandle {
            store: self.clone(),
            episode_id: episode_id.to_owned(),
            epoch: epoch.to_owned(),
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
        let bytes = files.read(&manifest["state_ref"])?;
        let state: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))?;
        if sha256_hex(&bytes) != string(&manifest["state_ref"], "digest")? {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
        Ok(Some(ResumeCandidate {
            epoch,
            manifest,
            state,
        }))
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
    /// A second claim (any attempt) is fenced out and returns false.
    pub fn claim_resume(
        &self,
        episode_id: &str,
        epoch: &str,
        generation: u64,
        attempt_id: u64,
        now: u64,
    ) -> Result<bool> {
        let db = self.lock()?;
        let inserted = db
            .execute(
                "INSERT OR IGNORE INTO resume_claims(episode_id,epoch,generation,attempt_id,claimed_at_ms) VALUES(?,?,?,?,?)",
                params![episode_id, epoch, generation, attempt_id, now],
            )
            .map_err(db_error)?;
        Ok(inserted == 1)
    }

    pub fn request_pause(&self, episode_id: &str, now: u64) -> Result<()> {
        let db = self.lock()?;
        db.execute(
            "INSERT INTO pause_requests(episode_id,requested_at_ms) VALUES(?,?) \
             ON CONFLICT(episode_id) DO NOTHING",
            params![episode_id, now],
        )
        .map_err(db_error)?;
        Ok(())
    }

    pub fn pause_requested(&self, episode_id: &str) -> Result<bool> {
        let db = self.lock()?;
        let found: Option<i64> = db
            .query_row(
                "SELECT requested_at_ms FROM pause_requests WHERE episode_id=?",
                params![episode_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?;
        Ok(found.is_some())
    }

    pub fn clear_pause(&self, episode_id: &str) -> Result<()> {
        let db = self.lock()?;
        db.execute(
            "DELETE FROM pause_requests WHERE episode_id=?",
            params![episode_id],
        )
        .map_err(db_error)?;
        Ok(())
    }

    /// Remove ledger/checkpoint rows for an episode whose rollout is over.
    /// Called when a terminal result is durable; keeps the store bounded.
    pub fn forget_episode(&self, episode_id: &str) -> Result<()> {
        let db = self.lock()?;
        db.execute(
            "DELETE FROM episode_operations WHERE episode_id=?",
            params![episode_id],
        )
        .map_err(db_error)?;
        db.execute(
            "DELETE FROM checkpoints WHERE episode_id=?",
            params![episode_id],
        )
        .map_err(db_error)?;
        db.execute(
            "DELETE FROM resume_claims WHERE episode_id=?",
            params![episode_id],
        )
        .map_err(db_error)?;
        db.execute(
            "DELETE FROM pause_requests WHERE episode_id=?",
            params![episode_id],
        )
        .map_err(db_error)?;
        Ok(())
    }
}

struct LedgerHandle {
    store: Arc<CheckpointStore>,
    episode_id: String,
    epoch: String,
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
                if digest != request_digest {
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
                    _ if stored_kind == "model" => Ok(OperationAdmission::Execute),
                    _ => Err(ControlError::new(CHECKPOINT_OPERATION_UNKNOWN)),
                }
            }
        }
    }

    fn complete(&mut self, operation_id: &str, result: &Value) -> Result<()> {
        let db = self.store.lock()?;
        let existing: Option<(String, Option<String>)> = db
            .query_row(
                "SELECT state,result FROM episode_operations \
                 WHERE episode_id=? AND epoch=? AND operation_id=?",
                params![self.episode_id, self.epoch, operation_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        match existing {
            Some((state, previous)) if state == "completed" => {
                // Idempotent completion (for example a replay confirmation)
                // must carry the identical result.
                let previous = previous
                    .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))
                    .and_then(decode)?;
                if previous == *result {
                    Ok(())
                } else {
                    Err(ControlError::new(CHECKPOINT_DIVERGED))
                }
            }
            Some(_) => {
                db.execute(
                    "UPDATE episode_operations SET state='completed',result=?,updated_at_ms=? \
                     WHERE episode_id=? AND epoch=? AND operation_id=?",
                    params![
                        encode(result)?,
                        uenv_common::ports::SystemClock.unix_time_ms(),
                        self.episode_id,
                        self.epoch,
                        operation_id
                    ],
                )
                .map_err(db_error)?;
                Ok(())
            }
            None => Err(ControlError::new(CHECKPOINT_STATE_INVALID)),
        }
    }
}

struct SinkHandle {
    store: Arc<CheckpointStore>,
    episode_id: String,
    epoch: String,
}

impl CheckpointSink for SinkHandle {
    fn commit_checkpoint(&mut self, state: &Value) -> Result<Value> {
        // Object first, verified by digest; only then the manifest row.
        let mut files = LocalFileStore::open(&self.store.files_root)?;
        let reference = files.put_json(state)?;
        let bytes = files.read(&reference)?;
        if sha256_hex(&bytes) != string(&reference, "digest")? {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
        let now = uenv_common::ports::SystemClock.unix_time_ms();
        let db = self.store.lock()?;
        let generation: u64 = db
            .query_row(
                "SELECT COALESCE(MAX(generation),0)+1 FROM checkpoints WHERE episode_id=? AND epoch=?",
                params![self.episode_id, self.epoch],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        let manifest = json!({
            "checkpoint_id": format!("{}:{}:g{}", self.episode_id, self.epoch, generation),
            "episode_id": self.episode_id,
            "epoch": self.epoch,
            "generation": generation,
            "attempt_id": u64_field(state, "attempt_id")?,
            "state_ref": reference,
            "plan_digest": string(state, "plan_digest")?,
            "next_operation_seq": u64_field(state, "next_operation_seq")?,
            "created_at_ms": now,
        });
        db.execute(
            "INSERT INTO checkpoints(episode_id,epoch,generation,manifest,created_at_ms) VALUES(?,?,?,?,?)",
            params![
                self.episode_id,
                self.epoch,
                generation,
                encode(&manifest)?,
                now
            ],
        )
        .map_err(db_error)?;
        Ok(manifest)
    }

    fn pause_requested(&mut self) -> bool {
        self.store.pause_requested(&self.episode_id).unwrap_or(false)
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
