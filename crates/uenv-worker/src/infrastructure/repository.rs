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
mod preparation_ack_tests {
    use super::*;

    fn identity() -> Value {
        json!({"preparation_id":"prep", "worker_instance":"worker-1", "generation":1})
    }

    fn report(state: &str) -> Value {
        let mut value = identity();
        value["worker_id"] = json!("worker");
        value["state"] = json!(state);
        value
    }

    #[test]
    fn acknowledges_equivalent_json_with_different_field_order_and_whitespace() {
        let tmp = tempfile::tempdir().unwrap();
        let ledger = WorkerLedger::open(&tmp.path().join("ledger.db")).unwrap();
        let ready = report("ready");
        ledger.save_preparation(&identity(), &ready).unwrap();
        let stored = r#"{ "worker_id": "worker", "state": "ready", "generation": 1, "worker_instance": "worker-1", "preparation_id": "prep" }"#;
        assert_eq!(decode(stored.to_owned()).unwrap(), ready);
        ledger
            .db
            .execute("UPDATE preparations SET report=?", [stored])
            .unwrap();

        ledger.acknowledge_preparation(&ready).unwrap();

        assert!(ledger.preparation_reports().unwrap().is_empty());
        let raw: String = ledger
            .db
            .query_row("SELECT report FROM preparations", [], |r| r.get(0))
            .unwrap();
        assert_eq!(raw, stored, "acknowledging must preserve the stored report");
    }

    #[test]
    fn acknowledges_invalidated_report_but_preserves_newer_state_and_identity() {
        let tmp = tempfile::tempdir().unwrap();
        let ledger = WorkerLedger::open(&tmp.path().join("ledger.db")).unwrap();
        let ready = report("ready");
        ledger.save_preparation(&identity(), &ready).unwrap();
        ledger.invalidate_preparation("prep", "worker-1").unwrap();
        let failed = ledger.preparation_reports().unwrap().pop().unwrap();
        assert_eq!(failed["error_code"], "RESOURCE_CACHE_INVALIDATED");
        let raw: String = ledger
            .db
            .query_row("SELECT report FROM preparations", [], |r| r.get(0))
            .unwrap();
        assert_ne!(
            raw,
            encode(&failed).unwrap(),
            "SQLite json_set reproduces the historical encoding"
        );

        for stale in [
            ready,
            {
                let mut v = failed.clone();
                v["generation"] = json!(0);
                v
            },
            {
                let mut v = failed.clone();
                v["worker_instance"] = json!("old-worker");
                v
            },
            {
                let mut v = failed.clone();
                v["error_code"] = json!("OTHER_ERROR");
                v
            },
        ] {
            ledger.acknowledge_preparation(&stale).unwrap();
            assert_eq!(ledger.preparation_reports().unwrap(), vec![failed.clone()]);
        }

        ledger.acknowledge_preparation(&failed).unwrap();
        assert!(ledger.preparation_reports().unwrap().is_empty());
        ledger.acknowledge_preparation(&failed).unwrap();
        assert!(ledger.preparation_reports().unwrap().is_empty());
    }
}

#[cfg(test)]
mod index_upgrade_tests {
    use super::*;

    #[test]
    fn reopening_old_ledger_preserves_live_and_failed_cleanup_rows() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("ledger.db");
        let ledger = WorkerLedger::open(&path).unwrap();
        ledger
            .db
            .execute_batch("DROP INDEX execution_unfinished; DROP INDEX execution_cleanup_failed;")
            .unwrap();
        for (id, result) in [
            ("active", None),
            ("done", Some("completed")),
            ("failed", Some("failed")),
            ("recovered", Some("failed")),
        ] {
            let dispatch = json!({"plan":{"episode_id":id,"attempt_id":1},"lease":{"lease_id":id}});
            let result = result.map(|status| json!({"cleanup_status":status}).to_string());
            ledger.db.execute("INSERT INTO executions(episode_id,attempt_id,dispatch,result) VALUES(?1,1,?2,?3)", params![id, dispatch.to_string(), result]).unwrap();
        }
        ledger
            .db
            .execute(
                "INSERT INTO resource_cleanup VALUES('recovered',1,1,1,0)",
                [],
            )
            .unwrap();
        drop(ledger);
        let ledger = WorkerLedger::open(&path).unwrap();
        assert_eq!(
            ledger
                .unfinished()
                .unwrap()
                .iter()
                .map(|d| d["plan"]["episode_id"].as_str().unwrap())
                .collect::<Vec<_>>(),
            vec!["active"]
        );
        let failed = ledger.unresolved_cleanup().unwrap();
        assert_eq!(failed.len(), 1);
        assert_eq!(failed[0].0["plan"]["episode_id"], "failed");
        assert_eq!(ledger.pending_reports().unwrap().len(), 3);
        // Finishing a formerly active row updates the partial index atomically.
        ledger
            .db
            .execute(
                "UPDATE executions SET result=? WHERE episode_id='active'",
                [json!({"cleanup_status":"completed"}).to_string()],
            )
            .unwrap();
        assert!(ledger.unfinished().unwrap().is_empty());
    }

    #[test]
    fn instance_state_and_operation_ledger_survive_reopen_and_reject_conflicts() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("ledger.db");
        {
            let ledger = WorkerLedger::open(&path).unwrap();
            ledger
                .save_instance_state(
                    "episode",
                    1,
                    "ready",
                    Some(&json!({"env_id":"env-1","url":"https://gateway.example/env?token=redacted"})),
                    10,
                )
                .unwrap();
            ledger
                .record_instance_operation(
                    "episode",
                    1,
                    "operation-1",
                    "sha256:payload-a",
                    "completed",
                    Some(&json!({"ok":true})),
                    11,
                )
                .unwrap();
        }
        let ledger = WorkerLedger::open(&path).unwrap();
        assert_eq!(
            ledger.instance_state("episode", 1).unwrap().unwrap()["state"],
            "ready"
        );
        assert_eq!(
            ledger
                .instance_operation("episode", 1, "operation-1")
                .unwrap()
                .unwrap()["response"],
            json!({"ok":true})
        );
        ledger
            .record_instance_operation(
                "episode",
                1,
                "operation-1",
                "sha256:payload-b",
                "completed",
                Some(&json!({"ok":false})),
                12,
            )
            .expect_err("operation identity must include the payload digest");
    }

    #[test]
    fn instance_orphan_handle_is_durable_and_bounded_retry_changes_cleanup_state() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("orphan.db");
        let ledger = WorkerLedger::open(&path).unwrap();
        let dispatch = json!({
            "plan": {"episode_id":"episode", "attempt_id":1, "run_id":"run"},
            "lease": {"lease_id":"lease"}
        });
        ledger.db.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch,result,acked) VALUES(?,1,?,?,1)",
            params!["episode", dispatch.to_string(), json!({"cleanup_status":"pending"}).to_string()],
        ).unwrap();
        let handle = json!({"env_id":"env-1","url":"http://127.0.0.1:28097/env/env-1"});
        ledger
            .record_instance_orphan("episode", 1, Some(&handle), 10)
            .unwrap();
        drop(ledger);
        let ledger = WorkerLedger::open(&path).unwrap();
        let retries = ledger.instance_orphan_retries().unwrap();
        assert_eq!(retries.len(), 1);
        assert_eq!(retries[0].1, handle);
        ledger
            .mark_instance_orphan_completed("episode", 1, 20)
            .unwrap();
        assert_eq!(
            ledger.pending_cleanups().unwrap()[0]["remote_cleanup_state"],
            "completed"
        );
    }

    #[test]
    fn abandon_unclosable_instance_orphans_marks_completed() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("abandon-orphan.db");
        let ledger = WorkerLedger::open(&path).unwrap();
        let stuck = json!({
            "plan": {"episode_id":"no-handle", "attempt_id":1, "run_id":"run"},
            "lease": {"lease_id":"lease"}
        });
        ledger.db.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch,result,acked) VALUES(?,1,?,?,1)",
            params![
                "no-handle",
                stuck.to_string(),
                json!({"cleanup_status":"pending"}).to_string()
            ],
        ).unwrap();
        ledger
            .record_instance_orphan("no-handle", 1, None, 10)
            .unwrap();
        let abandoned = ledger.abandon_unclosable_instance_orphans(20).unwrap();
        assert_eq!(abandoned, vec![("no-handle".to_owned(), 1)]);
        assert_eq!(
            ledger.pending_cleanups().unwrap()[0]["remote_cleanup_state"],
            "completed"
        );
        assert!(ledger.instance_orphan_retries().unwrap().is_empty());
    }

    #[test]
    fn instance_orphan_pending_cleanup_does_not_trip_claim_gate() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("orphan-claim.db");
        let ledger = WorkerLedger::open(&path).unwrap();
        let stuck = json!({
            "plan": {"episode_id":"stuck", "attempt_id":1, "run_id":"run"},
            "lease": {"lease_id":"lease"}
        });
        ledger.db.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch,result,acked) VALUES(?,1,?,?,1)",
            params![
                "stuck",
                stuck.to_string(),
                json!({"cleanup_status":"pending"}).to_string()
            ],
        ).unwrap();
        let gate: bool = ledger.db.query_row(
            "SELECT EXISTS(SELECT 1 FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE e.result IS NOT NULL AND json_extract(e.result,'$.cleanup_status')='failed' AND COALESCE(c.completed,0)=0)",
            [],
            |r| r.get(0),
        ).unwrap();
        assert!(!gate, "pending instance orphan must not set WORKER_CLEANUP_PENDING");
        let failed_gate: bool = {
            ledger.db.execute(
                "UPDATE executions SET result=? WHERE episode_id='stuck'",
                params![json!({"cleanup_status":"failed"}).to_string()],
            ).unwrap();
            ledger.db.query_row(
                "SELECT EXISTS(SELECT 1 FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE e.result IS NOT NULL AND json_extract(e.result,'$.cleanup_status')='failed' AND COALESCE(c.completed,0)=0)",
                [],
                |r| r.get(0),
            ).unwrap()
        };
        assert!(failed_gate, "failed cleanup must still gate claims");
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
    pub fn execution_schema(
        &self,
        identity: &Value,
        fallback: &ContractSchema,
    ) -> Result<ContractSchema> {
        let raw: Option<String> = self
            .db
            .query_row(
                "SELECT schemas FROM execution_schemas WHERE episode_id=? AND attempt_id=?",
                params![
                    string(identity, "episode_id")?,
                    u64_field(identity, "attempt_id")?
                ],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        let Some(raw) = raw else {
            return Ok(fallback.clone());
        }; // Pre-upgrade ledger only.
        let mut schema = ContractSchema::bundled();
        for value in decode(raw)?
            .as_array()
            .ok_or_else(|| ControlError::new("CORRUPT_DATABASE_RECORD"))?
        {
            schema.register_extension(value.clone())?;
        }
        Ok(schema)
    }

    /// Repeated or stale commands replay the durable outcome; only a newer
    /// assignment may retry a completed preparation.
    pub fn replay_preparation(&self, request: &Value) -> Result<bool> {
        let row: Option<(u64,String)> = self.db.query_row(
            "SELECT generation,report FROM preparations WHERE preparation_id=? AND worker_instance=? ORDER BY generation DESC LIMIT 1",
            params![string(request,"preparation_id")?,string(request,"worker_instance")?],|r|Ok((r.get(0)?,r.get(1)?))).optional().map_err(db_error)?;
        let Some((generation, raw)) = row else {
            return Ok(false);
        };
        let report = decode(raw)?;
        let requested = u64_field(request, "generation")?;
        if generation < requested
            || (generation == requested
                && matches!(report["state"].as_str(), Some("pending" | "preparing")))
        {
            return Ok(false);
        }
        self.db.execute("UPDATE preparations SET acked=0 WHERE preparation_id=? AND worker_instance=? AND generation=?",
            params![string(request,"preparation_id")?,string(request,"worker_instance")?,generation]).map_err(db_error)?;
        Ok(true)
    }

    pub fn save_preparation(&self, request: &Value, report: &Value) -> Result<()> {
        let transaction = self.db.unchecked_transaction().map_err(db_error)?;
        transaction.execute("INSERT INTO preparations(preparation_id,worker_instance,generation,request,report,acked) VALUES(?,?,?,?,?,0) ON CONFLICT(preparation_id,worker_instance,generation) DO UPDATE SET report=excluded.report,acked=0",
            params![string(request,"preparation_id")?,string(request,"worker_instance")?,u64_field(request,"generation")?,encode(request)?,encode(report)?]).map_err(db_error)?;
        if report["state"] == "ready" && request.pointer("/selection/native_binding").is_some() {
            let selection = &request["selection"];
            transaction.execute("INSERT INTO native_bindings(dataset_key,selection) VALUES(?,?) ON CONFLICT(dataset_key) DO UPDATE SET selection=excluded.selection",
                params![uenv_contracts::digest(&selection["dataset"])?,encode(selection)?]).map_err(db_error)?;
        }
        transaction.commit().map_err(db_error)
    }
    pub fn native_bindings(&self) -> Result<Vec<Value>> {
        self.db
            .prepare("SELECT selection FROM native_bindings ORDER BY dataset_key")
            .map_err(db_error)?
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|raw| decode(raw.map_err(db_error)?))
            .collect()
    }
    pub fn invalidate_preparation(&self, key: &str, instance: &str) -> Result<()> {
        self.db.execute("UPDATE preparations SET report=json_set(report,'$.state','failed','$.error_code','RESOURCE_CACHE_INVALIDATED'),acked=0 WHERE preparation_id=? AND worker_instance=? AND json_extract(report,'$.state')='ready'",params![key,instance]).map_err(db_error)?;
        Ok(())
    }
    pub fn preparation_reports(&self) -> Result<Vec<Value>> {
        self.db
            .prepare("SELECT report FROM preparations WHERE acked=0")
            .map_err(db_error)?
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|raw| decode(raw.map_err(db_error)?))
            .collect()
    }
    pub fn acknowledge_preparation(&self, report: &Value) -> Result<()> {
        let preparation_id = string(report, "preparation_id")?;
        let worker_instance = string(report, "worker_instance")?;
        let generation = u64_field(report, "generation")?;
        let stored: Option<String> = self.db.query_row(
            "SELECT report FROM preparations WHERE preparation_id=? AND worker_instance=? AND generation=? AND acked=0",
            params![preparation_id, worker_instance, generation], |r| r.get(0),
        ).optional().map_err(db_error)?;
        let Some(stored) = stored else {
            return Ok(());
        };
        // SQLite json_set and older writers may use a different field order.
        // Compare the report value, then fence the acknowledgement with the exact
        // stored bytes so a newer state cannot be acknowledged by a stale reply.
        if decode(stored.clone())? != *report {
            return Ok(());
        }
        self.db.execute(
            "UPDATE preparations SET acked=1 WHERE preparation_id=? AND worker_instance=? AND generation=? AND report=?",
            params![preparation_id, worker_instance, generation, stored],
        ).map_err(db_error)?;
        Ok(())
    }

    pub fn open(path: &Path) -> Result<Self> {
        let db = open(path)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS native_bindings(dataset_key TEXT PRIMARY KEY,selection TEXT NOT NULL);CREATE TABLE IF NOT EXISTS execution_schemas(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,schemas TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS preparations(preparation_id TEXT NOT NULL,worker_instance TEXT NOT NULL,generation INTEGER NOT NULL,request TEXT NOT NULL,report TEXT NOT NULL,acked INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(preparation_id,worker_instance,generation));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS resource_cleanup(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,attempts INTEGER NOT NULL,completed INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS cancellations(episode_id TEXT PRIMARY KEY); CREATE TABLE IF NOT EXISTS attempt_cancellations(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));")
            .map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS executions(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,dispatch TEXT NOT NULL,result TEXT,acked INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS worker_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL); INSERT INTO worker_metadata(key,value) VALUES('storage_identity',lower(hex(randomblob(32)))) ON CONFLICT DO NOTHING;").map_err(db_error)?;
        if !db.prepare("SELECT name FROM pragma_table_info('executions') WHERE name='delivery_disposition'").map_err(db_error)?.exists([]).map_err(db_error)? {
            db.execute_batch("ALTER TABLE executions ADD COLUMN delivery_disposition TEXT NOT NULL DEFAULT 'unknown';").map_err(db_error)?;
        }
        db.execute_batch("CREATE TABLE IF NOT EXISTS instance_sessions(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,state TEXT NOT NULL,handle TEXT,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id)); CREATE TABLE IF NOT EXISTS instance_operations(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,operation_id TEXT NOT NULL,payload_digest TEXT NOT NULL,state TEXT NOT NULL,response TEXT,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id,operation_id)); CREATE TABLE IF NOT EXISTS instance_orphans(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,orphan_id TEXT NOT NULL,handle TEXT,attempts INTEGER NOT NULL DEFAULT 0,remote_cleanup_state TEXT NOT NULL DEFAULT 'orphan_pending',updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        let orphan_columns: Vec<String> = db
            .prepare("PRAGMA table_info(instance_orphans)")
            .map_err(db_error)?
            .query_map([], |r| r.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !orphan_columns.iter().any(|c| c == "handle") {
            db.execute_batch("ALTER TABLE instance_orphans ADD COLUMN handle TEXT;")
                .map_err(db_error)?;
        }
        if !orphan_columns.iter().any(|c| c == "remote_cleanup_state") {
            db.execute_batch("ALTER TABLE instance_orphans ADD COLUMN remote_cleanup_state TEXT NOT NULL DEFAULT 'orphan_pending';").map_err(db_error)?;
        }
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

    /// Instance state and operation records share the attempt identity and
    /// therefore survive Worker restart without creating a second authority.
    pub fn save_instance_state(
        &self,
        episode_id: &str,
        attempt_id: u64,
        state: &str,
        handle: Option<&Value>,
        updated_at_ms: u64,
    ) -> Result<()> {
        self.db.execute(
            "INSERT INTO instance_sessions(episode_id,attempt_id,state,handle,updated_at_ms) VALUES(?,?,?,?,?) ON CONFLICT(episode_id,attempt_id) DO UPDATE SET state=excluded.state,handle=excluded.handle,updated_at_ms=excluded.updated_at_ms",
            params![episode_id, attempt_id, state, handle.map(encode).transpose()?, updated_at_ms],
        ).map_err(db_error)?;
        Ok(())
    }

    pub fn instance_state(&self, episode_id: &str, attempt_id: u64) -> Result<Option<Value>> {
        self.db.query_row(
            "SELECT state,handle,updated_at_ms FROM instance_sessions WHERE episode_id=? AND attempt_id=?",
            params![episode_id, attempt_id],
            |row| {
                let state: String = row.get(0)?;
                let handle: Option<String> = row.get(1)?;
                let updated: u64 = row.get(2)?;
                let handle = handle
                    .map(decode)
                    .transpose()
                    .map_err(|_| rusqlite::Error::InvalidQuery)?;
                let mut value = json!({
                    "state": state,
                    "handle": handle,
                    "updated_at_ms": updated
                });
                // Open failures store `{"error":"<code>"}` in the handle column
                // while state=error; surface the stable code for Server reports.
                if value["state"] == "error" {
                    if let Some(code) = value
                        .pointer("/handle/error")
                        .and_then(Value::as_str)
                        .filter(|code| !code.is_empty())
                    {
                        value["error"] = json!(code);
                        value["handle"] = Value::Null;
                    }
                }
                Ok(value)
            },
        ).optional().map_err(db_error)
    }

    pub fn record_instance_orphan(
        &self,
        episode_id: &str,
        attempt_id: u64,
        handle: Option<&Value>,
        now: u64,
    ) -> Result<String> {
        let orphan_id = format!("instance-orphan-{episode_id}-{attempt_id}");
        self.db.execute(
            "INSERT INTO instance_orphans(episode_id,attempt_id,orphan_id,handle,attempts,remote_cleanup_state,updated_at_ms) VALUES(?,?,?, ?,1,'orphan_pending',?) ON CONFLICT(episode_id,attempt_id) DO UPDATE SET handle=COALESCE(excluded.handle,instance_orphans.handle),attempts=attempts+1,updated_at_ms=excluded.updated_at_ms",
            params![episode_id, attempt_id, orphan_id, handle.map(encode).transpose()?, now],
        ).map_err(db_error)?;
        Ok(orphan_id)
    }

    pub fn instance_orphan_retries(&self) -> Result<Vec<(Value, Value, u64)>> {
        let mut query = self.db.prepare("SELECT e.dispatch,o.handle,o.attempts FROM instance_orphans o JOIN executions e ON e.episode_id=o.episode_id AND e.attempt_id=o.attempt_id WHERE o.remote_cleanup_state='orphan_pending' AND o.handle IS NOT NULL AND o.attempts < 3") .map_err(db_error)?;
        query
            .query_map([], |row| {
                let dispatch: String = row.get(0)?;
                let handle: String = row.get(1)?;
                let attempts: u64 = row.get(2)?;
                Ok((dispatch, handle, attempts))
            })
            .map_err(db_error)?
            .map(|row| {
                let (dispatch, handle, attempts) = row.map_err(db_error)?;
                Ok((decode(dispatch)?, decode(handle)?, attempts))
            })
            .collect()
    }

    /// Count a failed close/retry without re-recording the orphan row.
    pub fn bump_instance_orphan_attempt(
        &self,
        episode_id: &str,
        attempt_id: u64,
        now: u64,
    ) -> Result<()> {
        self.db
            .execute(
                "UPDATE instance_orphans SET attempts=attempts+1,updated_at_ms=? WHERE episode_id=? AND attempt_id=? AND remote_cleanup_state='orphan_pending'",
                params![now, episode_id, attempt_id],
            )
            .map_err(db_error)?;
        Ok(())
    }

    /// Mark orphans that can never be closed so confirm_cleanup(completed)
    /// releases Server capacity instead of holding reservations forever.
    pub fn abandon_unclosable_instance_orphans(
        &self,
        now: u64,
    ) -> Result<Vec<(String, u64)>> {
        let mut query = self
            .db
            .prepare(
                "SELECT episode_id,attempt_id FROM instance_orphans WHERE remote_cleanup_state='orphan_pending' AND (handle IS NULL OR attempts >= 3)",
            )
            .map_err(db_error)?;
        let rows: Vec<(String, u64)> = query
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?;
        let mut abandoned = Vec::new();
        for (episode_id, attempt_id) in rows {
            let changed = self
                .db
                .execute(
                    "UPDATE instance_orphans SET remote_cleanup_state='completed',updated_at_ms=? WHERE episode_id=? AND attempt_id=? AND remote_cleanup_state='orphan_pending'",
                    params![now, episode_id, attempt_id],
                )
                .map_err(db_error)?;
            if changed == 1 {
                abandoned.push((episode_id, attempt_id));
            }
        }
        Ok(abandoned)
    }

    pub fn mark_instance_orphan_completed(
        &self,
        episode_id: &str,
        attempt_id: u64,
        now: u64,
    ) -> Result<()> {
        let changed = self.db.execute("UPDATE instance_orphans SET remote_cleanup_state='completed',updated_at_ms=? WHERE episode_id=? AND attempt_id=? AND remote_cleanup_state='orphan_pending'", params![now,episode_id,attempt_id]).map_err(db_error)?;
        if changed != 1 {
            return Err(ControlError::new("INSTANCE_ORPHAN_NOT_FOUND"));
        }
        Ok(())
    }

    pub fn record_instance_operation(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
        payload_digest: &str,
        state: &str,
        response: Option<&Value>,
        updated_at_ms: u64,
    ) -> Result<()> {
        let existing: Option<String> = self
            .db
            .query_row(
                "SELECT payload_digest FROM instance_operations WHERE episode_id=? AND attempt_id=? AND operation_id=?",
                params![episode_id, attempt_id, operation_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if existing
            .as_deref()
            .is_some_and(|digest| digest != payload_digest)
        {
            return Err(ControlError::new("INSTANCE_OPERATION_ID_CONFLICT"));
        }
        self.db.execute(
            "INSERT INTO instance_operations(episode_id,attempt_id,operation_id,payload_digest,state,response,updated_at_ms) VALUES(?,?,?,?,?,?,?) ON CONFLICT(episode_id,attempt_id,operation_id) DO UPDATE SET state=excluded.state,response=excluded.response,updated_at_ms=excluded.updated_at_ms",
            params![episode_id, attempt_id, operation_id, payload_digest, state, response.map(encode).transpose()?, updated_at_ms],
        ).map_err(db_error)?;
        Ok(())
    }

    pub fn instance_operation(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
    ) -> Result<Option<Value>> {
        self.db
            .query_row(
                "SELECT payload_digest,state,response,updated_at_ms FROM instance_operations WHERE episode_id=? AND attempt_id=? AND operation_id=?",
                params![episode_id, attempt_id, operation_id],
                |row| {
                    let digest: String = row.get(0)?;
                    let state: String = row.get(1)?;
                    let response: Option<String> = row.get(2)?;
                    let updated: u64 = row.get(3)?;
                    Ok(json!({
                        "payload_digest": digest,
                        "state": state,
                        "response": response.map(decode).transpose().map_err(|_| rusqlite::Error::InvalidQuery)?,
                        "updated_at_ms": updated,
                    }))
                },
            )
            .optional()
            .map_err(db_error)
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
        self.claim_checked(
            dispatch,
            schema,
            worker_id,
            epoch,
            now,
            capacity,
            |_| Ok(()),
        )
    }

    pub fn claim_checked(
        &mut self,
        dispatch: &Value,
        schema: &ContractSchema,
        worker_id: &str,
        epoch: u64,
        now: u64,
        capacity: u64,
        admit: impl FnOnce(&[Value]) -> Result<()>,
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
        // Only failed attempt cleanups gate admission. instance_interaction
        // WORKER_RESTART orphans keep cleanup_status=pending on a separate
        // retry ledger and must not block new claims (see 261015 P0).
        let cleanup_pending:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE e.result IS NOT NULL AND json_extract(e.result,'$.cleanup_status')='failed' AND COALESCE(c.completed,0)=0)",[],|r|r.get(0)).map_err(db_error)?;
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
        let resource_admission = dispatch["admission_mode"] == "resources";
        if resource_admission && dispatch.get("scheduling_estimate").is_none() {
            return Err(ControlError::new("MISSING_SCHEDULING_ESTIMATE"));
        }
        if !resource_admission && active >= capacity {
            return Err(ControlError::new("WORKER_CAPACITY_EXCEEDED"));
        }
        if resource_admission {
            let mut query = tx
                .prepare("SELECT dispatch FROM executions WHERE result IS NULL")
                .map_err(db_error)?;
            let active = query
                .query_map([], |r| r.get::<_, String>(0))
                .map_err(db_error)?
                .map(|r| decode(r.map_err(db_error)?))
                .collect::<Result<Vec<_>>>()?;
            admit(&active)?;
        } else {
            admit(&[])?;
        }
        tx.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch) VALUES(?,?,?)",
            params![id, attempt, encode(dispatch)?],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO execution_schemas VALUES(?,?,?)",
            params![
                id,
                attempt,
                encode(&json!(schema.extensions().collect::<Vec<_>>()))?
            ],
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
        // Cancelling never imports or runs task content; ownership and sealed plan still apply.
        schema.validate_shape("DispatchRequest", dispatch)?;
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
        let mut result = json!({"run_id":p["run_id"],"episode_id":id,"attempt_id":attempt,
            "execution_status":if expired{"timeout"}else{"cancelled"},"cleanup_status":"completed",
            "finished_at_ms":now,"usage":dispatch["consumed_usage"]});
        if p["execution_kind"] == "instance_interaction" {
            result["execution_kind"] = p["execution_kind"].clone();
        } else {
            result["dataset"] = p["task"]["dataset"].clone();
            result["sample_id"] = p["task"]["sample_id"].clone();
        }
        validate_result_for_plan(&result, p, schema)?;
        tx.execute(
            "INSERT INTO executions(episode_id,attempt_id,dispatch,result) VALUES(?,?,?,?)",
            params![id, attempt, encode(dispatch)?, encode(&result)?],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO execution_schemas VALUES(?,?,?)",
            params![
                id,
                attempt,
                encode(&json!(schema.extensions().collect::<Vec<_>>()))?
            ],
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
        let mut pending: Vec<Value> = q.query_map([],|r|r.get::<_,String>(0)).map_err(db_error)?.map(|row|{
            let d=decode(row.map_err(db_error)?)?;
            Ok(json!({"episode_id":d["plan"]["episode_id"],"attempt_id":d["plan"]["attempt_id"],"lease":d["lease"]}))
        }).collect::<Result<Vec<_>>>()?;
        let mut orphan_query = self.db.prepare("SELECT e.dispatch,o.orphan_id,o.remote_cleanup_state FROM instance_orphans o JOIN executions e ON e.episode_id=o.episode_id AND e.attempt_id=o.attempt_id WHERE e.result IS NOT NULL AND e.acked=1").map_err(db_error)?;
        let orphans = orphan_query
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            })
            .map_err(db_error)?;
        for row in orphans {
            let (dispatch, orphan_id, remote_state) = row.map_err(db_error)?;
            let d = decode(dispatch)?;
            pending.push(json!({
                "episode_id": d["plan"]["episode_id"],
                "attempt_id": d["plan"]["attempt_id"],
                "lease": d["lease"],
                "local_cleanup_completed": true,
                "remote_cleanup_state": remote_state,
                "orphan_id": orphan_id,
            }));
        }
        Ok(pending)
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
        if c.get("orphan_id").is_some() {
            if c.get("remote_cleanup_state").and_then(Value::as_str) == Some("completed") {
                self.db
                    .execute(
                        "DELETE FROM instance_orphans WHERE episode_id=? AND attempt_id=?",
                        params![id, attempt],
                    )
                    .map_err(db_error)?;
            }
            return Ok(());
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
    pub fn validate_acknowledgement(&self, report: &Value) -> Result<()> {
        let result = &report["result"];
        let (dispatch, stored_result): (String, Option<String>) = self
            .db
            .query_row(
                "SELECT dispatch,result FROM executions WHERE episode_id=? AND attempt_id=?",
                params![
                    string(result, "episode_id")?,
                    u64_field(result, "attempt_id")?
                ],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .map_err(db_error)?;
        if decode(dispatch)?["lease"] != report["lease"] {
            return Err(ControlError::new("ACK_LEASE_MISMATCH"));
        }
        if stored_result.as_deref() != Some(encode(result)?.as_str()) {
            return Err(ControlError::new("ACK_RESULT_MISMATCH"));
        }
        Ok(())
    }
    pub fn acknowledge(&mut self, report: &Value) -> Result<()> {
        self.acknowledge_delivery(report, true)
    }
    pub fn acknowledge_delivery(&mut self, report: &Value, accepted: bool) -> Result<()> {
        self.validate_acknowledgement(report)?;
        let result = &report["result"];
        let changed = self
            .db
            .execute(
                "UPDATE executions SET acked=1,delivery_disposition=CASE WHEN delivery_disposition='accepted' THEN delivery_disposition ELSE ? END WHERE episode_id=? AND attempt_id=? AND result=?",
                params![
                    if accepted { "accepted" } else { "obsolete" },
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
    pub fn storage_identity(&self) -> Result<String> {
        self.db
            .query_row(
                "SELECT value FROM worker_metadata WHERE key='storage_identity'",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)
    }
    /// Export roots while the caller holds the daemon/database and store
    /// maintenance locks. ACK alone is deliberately not an upload proof.
    pub fn checkpoint_retention(
        &self,
    ) -> Result<(Vec<Value>, std::collections::BTreeSet<(String, u64)>)> {
        let blocked:bool=self.db.query_row("SELECT EXISTS(SELECT 1 FROM executions e WHERE result IS NULL OR acked=0 OR (json_extract(result,'$.cleanup_status')<>'completed' AND NOT EXISTS(SELECT 1 FROM resource_cleanup c WHERE c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id AND c.completed=1 AND c.reported=1))) OR EXISTS(SELECT 1 FROM preparations WHERE acked=0 OR json_extract(report,'$.state')='preparing')",[],|r|r.get(0)).map_err(db_error)?;
        if blocked {
            return Err(ControlError::new("CHECKPOINT_MAINTENANCE_BUSY"));
        }
        let mut accepted = std::collections::BTreeSet::new();
        let mut roots = Vec::new();
        let mut q = self
            .db
            .prepare(
                "SELECT episode_id,attempt_id,dispatch,result,delivery_disposition FROM executions",
            )
            .map_err(db_error)?;
        let rows = q
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, u64>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })
            .map_err(db_error)?;
        for row in rows {
            let (episode, attempt, dispatch, result, disposition) = row.map_err(db_error)?;
            if disposition == "accepted" {
                accepted.insert((episode, attempt));
            } else {
                roots.push(json!({"dispatch":decode(dispatch)?,"result":decode(result)?}));
            }
            if roots.len() + accepted.len() > 1_000_000 {
                return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
            }
        }
        Ok((roots, accepted))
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
