//! Worker SQL transactions: claims, immutable results and cleanup/outbox records.
use rusqlite::Connection;
use rusqlite::OptionalExtension;
use rusqlite::TransactionBehavior;
use rusqlite::params;
use serde_json::Value;
use serde_json::json;
use std::path::Path;
use uenv_common::validation::validate_execution_plan;
use uenv_common::validation::validate_result_for_plan;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;
use uenv_contracts::string;
use uenv_contracts::u64_field;

fn db_error(_: rusqlite::Error) -> ControlError {
    ControlError::new("DATABASE_FAILED")
}
fn decode(text: String) -> Result<Value> {
    serde_json::from_str(&text).map_err(|_| ControlError::new("CORRUPT_DATABASE_RECORD"))
}
fn encode(v: &Value) -> Result<String> {
    String::from_utf8(canonical_bytes(v)?).map_err(|_| ControlError::new("INVALID_JSON"))
}

#[cfg(test)]
mod index_upgrade_tests {
    use super::*;

    #[test]
    fn reopening_old_ledger_preserves_live_and_failed_cleanup_rows() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("ledger.db");
        let ledger = WorkerLedger::open(&path).unwrap();
        ledger.db.execute_batch("DROP INDEX execution_unfinished; DROP INDEX execution_cleanup_failed;").unwrap();
        for (id, result) in [("active", None), ("done", Some("completed")), ("failed", Some("failed")), ("recovered", Some("failed"))] {
            let dispatch = json!({"plan":{"episode_id":id,"attempt_id":1},"lease":{"lease_id":id}});
            let result = result.map(|status| json!({"cleanup_status":status}).to_string());
            ledger.db.execute("INSERT INTO executions(episode_id,attempt_id,dispatch,result) VALUES(?1,1,?2,?3)", params![id, dispatch.to_string(), result]).unwrap();
        }
        ledger.db.execute("INSERT INTO resource_cleanup VALUES('recovered',1,1,1,0)", []).unwrap();
        drop(ledger);
        let ledger = WorkerLedger::open(&path).unwrap();
        assert_eq!(ledger.unfinished().unwrap().iter().map(|d| d["plan"]["episode_id"].as_str().unwrap()).collect::<Vec<_>>(), vec!["active"]);
        let failed = ledger.unresolved_cleanup().unwrap();
        assert_eq!(failed.len(), 1);
        assert_eq!(failed[0].0["plan"]["episode_id"], "failed");
        assert_eq!(ledger.pending_reports().unwrap().len(), 3);
        // Finishing a formerly active row updates the partial index atomically.
        ledger.db.execute("UPDATE executions SET result=? WHERE episode_id='active'", [json!({"cleanup_status":"completed"}).to_string()]).unwrap();
        assert!(ledger.unfinished().unwrap().is_empty());
    }
}
fn open(path: &Path) -> Result<Connection> {
    let db = Connection::open(path).map_err(db_error)?;
    db.busy_timeout(std::time::Duration::from_secs(5))
        .map_err(db_error)?;
    db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;")
        .map_err(db_error)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
            .map_err(|_| ControlError::new("DATABASE_PERMISSION_FAILED"))?;
    }
    Ok(db)
}

/// A restart never re-executes an accepted dispatch. Unfinished rows need
/// Server reconciliation; finished rows replay their original result until ACK.
pub struct WorkerLedger {
    db: Connection,
}
impl WorkerLedger {
    pub fn open(path: &Path) -> Result<Self> {
        let db = open(path)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS resource_cleanup(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,attempts INTEGER NOT NULL,completed INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS cancellations(episode_id TEXT PRIMARY KEY); CREATE TABLE IF NOT EXISTS attempt_cancellations(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));")
            .map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS executions(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,dispatch TEXT NOT NULL,result TEXT,acked INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        let columns: Vec<String> = db
            .prepare("PRAGMA table_info(resource_cleanup)")
            .map_err(db_error)?
            .query_map([], |r| r.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !columns.iter().any(|c| c == "reported") {
            db.execute_batch(
                "ALTER TABLE resource_cleanup ADD COLUMN reported INTEGER NOT NULL DEFAULT 0;",
            )
            .map_err(db_error)?;
        }
        let columns: Vec<String> = db
            .prepare("PRAGMA table_info(executions)")
            .map_err(db_error)?
            .query_map([], |r| r.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !columns.iter().any(|c| c == "spool_cleared") {
            db.execute_batch(
                "ALTER TABLE executions ADD COLUMN spool_cleared INTEGER NOT NULL DEFAULT 0;",
            )
            .map_err(db_error)?;
        }
        db.execute_batch("CREATE INDEX IF NOT EXISTS execution_spool_cleanup ON executions(acked,spool_cleared);").map_err(db_error)?;
        // Admission and heartbeats inspect live work, not every completed task.
        // Partial indexes remain small as history grows; SQLite maintains them
        // atomically with finish/cleanup transactions, including after restart.
        db.execute_batch("CREATE INDEX IF NOT EXISTS execution_unfinished ON executions(episode_id,attempt_id) WHERE result IS NULL;
            CREATE INDEX IF NOT EXISTS execution_cleanup_failed ON executions(json_extract(result,'$.cleanup_status')) WHERE json_extract(result,'$.cleanup_status')='failed';")
            .map_err(db_error)?;
        Ok(Self { db })
    }

    pub fn ready_to_stop(&self) -> Result<bool> {
        Ok(self.unfinished()?.is_empty()
            && self.pending_reports()?.is_empty()
            && self.unresolved_cleanup()?.is_empty()
            && self.pending_cleanups()?.is_empty()
            && self.pending_spool_cleanup(1)?.is_empty())
    }
    #[allow(clippy::too_many_arguments)]
    pub fn claim(
        &mut self,
        dispatch: &Value,
        schema: &ContractSchema,
        worker_id: &str,
        epoch: u64,
        now: u64,
        capacity: u64,
    ) -> Result<bool> {
        schema.validate("DispatchRequest", dispatch)?;
        validate_execution_plan(&dispatch["plan"], schema)?;
        uenv_common::lease::verify(worker_id, dispatch, epoch, now)?;
        let plan = &dispatch["plan"];
        let id = string(plan, "episode_id")?;
        let attempt = u64_field(plan, "attempt_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let old: Option<String> = tx
            .query_row(
                "SELECT dispatch FROM executions WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(old) = old {
            let old = decode(old)?;
            // Replays must retain the complete accepted command, including budget/usage.
            if !uenv_contracts::same_json(&old, dispatch)? {
                return Err(ControlError::new("DISPATCH_IDENTITY_CONFLICT"));
            }
            return Ok(false);
        }
        let cleanup_pending:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE json_extract(e.result,'$.cleanup_status')='failed' AND COALESCE(c.completed,0)=0)",[],|r|r.get(0)).map_err(db_error)?;
        if cleanup_pending {
            return Err(ControlError::new("WORKER_CLEANUP_PENDING"));
        }
        let active: u64 = tx
            .query_row(
                "SELECT count(*) FROM executions WHERE result IS NULL",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if active >= capacity {
            return Err(ControlError::new("WORKER_CAPACITY_EXCEEDED"));
        }
        tx.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch) VALUES(?,?,?)",
            params![id, attempt, encode(dispatch)?],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(true)
    }
    /// Cancellation and claim contend on the same transaction. A not-yet-claimed
    /// dispatch becomes an immutable terminal outbox row, never a model execution.
    pub fn abort_unclaimed(
        &mut self,
        dispatch: &Value,
        schema: &ContractSchema,
        worker_id: &str,
        epoch: u64,
        now: u64,
    ) -> Result<bool> {
        schema.validate("DispatchRequest", dispatch)?;
        validate_execution_plan(&dispatch["plan"], schema)?;
        uenv_common::lease::verify_ownership(worker_id, dispatch, epoch)?;
        let p = &dispatch["plan"];
        let id = string(p, "episode_id")?;
        let attempt = u64_field(p, "attempt_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let old: Option<(String, Option<String>)> = tx
            .query_row(
                "SELECT dispatch,result FROM executions WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        if let Some((raw, result)) = old {
            if !uenv_contracts::same_json(&decode(raw)?, dispatch)? {
                return Err(ControlError::new("DISPATCH_IDENTITY_CONFLICT"));
            }
            if result.is_none() {
                tx.execute(
                    "INSERT OR IGNORE INTO attempt_cancellations VALUES(?,?)",
                    params![id, attempt],
                )
                .map_err(db_error)?;
            }
            tx.commit().map_err(db_error)?;
            return Ok(false);
        }
        let expired = u64_field(&dispatch["lease"], "expires_at_ms")? <= now
            || u64_field(p, "deadline_at_ms")? <= now;
        let result = json!({"run_id":p["run_id"],"episode_id":id,"attempt_id":attempt,"dataset":p["task"]["dataset"],"sample_id":p["task"]["sample_id"],
            "execution_status":if expired{"timeout"}else{"cancelled"},"cleanup_status":"completed",
            "finished_at_ms":now,"usage":dispatch["consumed_usage"]});
        validate_result_for_plan(&result, p, schema)?;
        tx.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch,result) VALUES(?,?,?,?)",
            params![id, attempt, encode(dispatch)?, encode(&result)?],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(true)
    }
    pub fn finish(&mut self, result: &Value, schema: &ContractSchema) -> Result<()> {
        schema.validate("EpisodeResult", result)?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let id = string(result, "episode_id")?;
        let attempt = u64_field(result, "attempt_id")?;
        let (dispatch, old): (String, Option<String>) = tx
            .query_row(
                "SELECT dispatch,result FROM executions WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .map_err(db_error)?;
        validate_result_for_plan(result, &decode(dispatch)?["plan"], schema)?;
        if let Some(old) = old {
            return if uenv_contracts::same_json(&decode(old)?, result)? {
                Ok(())
            } else {
                Err(ControlError::new("IMMUTABLE_RESULT_CONFLICT"))
            };
        }
        tx.execute(
            "UPDATE executions SET result=? WHERE episode_id=? AND attempt_id=?",
            params![encode(result)?, id, attempt],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)
    }
    /// Cleanup records are separate from immutable results and survive ACK/restart.
    pub fn unresolved_cleanup(&self) -> Result<Vec<(Value, u64)>> {
        let mut q=self.db.prepare("SELECT e.dispatch,COALESCE(c.attempts,0) FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE json_extract(e.result,'$.cleanup_status')='failed' AND COALESCE(c.completed,0)=0").map_err(db_error)?;
        q.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?)))
            .map_err(db_error)?
            .map(|row| {
                let (d, n) = row.map_err(db_error)?;
                Ok((decode(d)?, n))
            })
            .collect()
    }
    pub fn begin_cleanup(&mut self, plan: &Value) -> Result<()> {
        let id = string(plan, "episode_id")?;
        let attempt = u64_field(plan, "attempt_id")?;
        self.db.execute("INSERT INTO resource_cleanup(episode_id,attempt_id,attempts,completed) VALUES(?,?,1,0) ON CONFLICT(episode_id,attempt_id) DO UPDATE SET attempts=attempts+1 WHERE attempts<3 AND completed=0",params![id,attempt]).map_err(db_error)?;
        Ok(())
    }
    pub fn complete_cleanup(&mut self, plan: &Value) -> Result<()> {
        let changed = self
            .db
            .execute(
                "UPDATE resource_cleanup SET completed=1 WHERE episode_id=? AND attempt_id=?",
                params![string(plan, "episode_id")?, u64_field(plan, "attempt_id")?],
            )
            .map_err(db_error)?;
        if changed != 1 {
            return Err(ControlError::new("CLEANUP_RECORD_MISSING"));
        }
        Ok(())
    }

    pub fn pending_cleanups(&self) -> Result<Vec<Value>> {
        let mut q=self.db.prepare("SELECT e.dispatch FROM resource_cleanup c JOIN executions e ON e.episode_id=c.episode_id AND e.attempt_id=c.attempt_id WHERE c.completed=1 AND c.reported=0 AND e.result IS NOT NULL AND e.acked=1").map_err(db_error)?;
        q.query_map([],|r|r.get::<_,String>(0)).map_err(db_error)?.map(|row|{
            let d=decode(row.map_err(db_error)?)?;
            Ok(json!({"episode_id":d["plan"]["episode_id"],"attempt_id":d["plan"]["attempt_id"],"lease":d["lease"]}))
        }).collect()
    }
    pub fn acknowledge_cleanup(&mut self, c: &Value) -> Result<()> {
        let id = string(c, "episode_id")?;
        let attempt = u64_field(c, "attempt_id")?;
        let raw: String = self
            .db
            .query_row(
                "SELECT dispatch FROM executions WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if decode(raw)?["lease"] != c["lease"] {
            return Err(ControlError::new("CLEANUP_OWNERSHIP_MISMATCH"));
        }
        self.db.execute("UPDATE resource_cleanup SET reported=1 WHERE episode_id=? AND attempt_id=? AND completed=1",params![id,attempt]).map_err(db_error)?;
        Ok(())
    }
    pub fn pending_reports(&self) -> Result<Vec<Value>> {
        let mut q = self
            .db
            .prepare("SELECT dispatch,result FROM executions WHERE result IS NOT NULL AND acked=0")
            .map_err(db_error)?;
        q.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
            .map_err(db_error)?
            .map(|row| {
                let (dispatch, result) = row.map_err(db_error)?;
                Ok(json!({"lease":decode(dispatch)?["lease"],"result":decode(result)?}))
            })
            .collect()
    }
    pub fn acknowledge(&mut self, report: &Value) -> Result<()> {
        let result = &report["result"];
        let dispatch: String = self
            .db
            .query_row(
                "SELECT dispatch FROM executions WHERE episode_id=? AND attempt_id=?",
                params![
                    string(result, "episode_id")?,
                    u64_field(result, "attempt_id")?
                ],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if decode(dispatch)?["lease"] != report["lease"] {
            return Err(ControlError::new("ACK_LEASE_MISMATCH"));
        }
        let changed = self
            .db
            .execute(
                "UPDATE executions SET acked=1 WHERE episode_id=? AND attempt_id=? AND result=?",
                params![
                    string(result, "episode_id")?,
                    u64_field(result, "attempt_id")?,
                    encode(result)?
                ],
            )
            .map_err(db_error)?;
        if changed != 1 {
            return Err(ControlError::new("ACK_RESULT_MISMATCH"));
        }
        Ok(())
    }
    pub fn pending_spool_cleanup(&self, limit: usize) -> Result<Vec<Value>> {
        let mut query = self.db.prepare("SELECT dispatch FROM executions WHERE acked=1 AND spool_cleared=0 ORDER BY episode_id,attempt_id LIMIT ?").map_err(db_error)?;
        query
            .query_map([limit.min(32)], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|r| decode(r.map_err(db_error)?).map(|d| d["plan"].clone()))
            .collect()
    }
    pub fn mark_spool_cleared(&mut self, plan: &Value) -> Result<()> {
        let changed = self.db.execute(
            "UPDATE executions SET spool_cleared=1 WHERE episode_id=? AND attempt_id=? AND acked=1",
            params![string(plan,"episode_id")?,u64_field(plan,"attempt_id")?]
        ).map_err(db_error)?;
        if changed != 1 {
            return Err(ControlError::new("SPOOL_NOT_ACKNOWLEDGED"));
        }
        Ok(())
    }

    pub fn request_cancel(&mut self, id: &str) -> Result<()> {
        self.db
            .execute("INSERT OR IGNORE INTO cancellations VALUES(?)", [id])
            .map_err(db_error)?;
        Ok(())
    }
    pub fn is_cancelled(&self, id: &str) -> Result<bool> {
        self.db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM cancellations WHERE episode_id=?)",
                [id],
                |r| r.get(0),
            )
            .map_err(db_error)
    }
    pub fn is_attempt_cancelled(&self, id: &str, attempt: u64) -> Result<bool> {
        self.db.query_row("SELECT EXISTS(SELECT 1 FROM cancellations WHERE episode_id=?) OR EXISTS(SELECT 1 FROM attempt_cancellations WHERE episode_id=? AND attempt_id=?)",params![id,id,attempt],|r|r.get(0)).map_err(db_error)
    }
    pub fn unfinished(&self) -> Result<Vec<Value>> {
        let mut q = self
            .db
            .prepare("SELECT dispatch FROM executions WHERE result IS NULL")
            .map_err(db_error)?;
        q.query_map([], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|r| decode(r.map_err(db_error)?))
            .collect()
    }
}
