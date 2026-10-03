//! Server SQL transactions: tasks, workers, reservations and results.
use crate::application::plan::validate_batch_submission;
use rusqlite::Connection;
use rusqlite::OptionalExtension;
use rusqlite::TransactionBehavior;
use rusqlite::params;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeSet;
use std::path::Path;
use uenv_common::validation::validate_execution_plan;
use uenv_common::validation::validate_result_for_plan;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;
use uenv_contracts::digest;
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

fn accepted_report(db: &Connection, report: &Value) -> Result<bool> {
    let result = &report["result"];
    let accepted: Option<(String, String)> = db.query_row(
        "SELECT a.result,l.lease FROM attempts a JOIN attempt_leases l ON a.episode_id=l.episode_id AND a.attempt_id=l.attempt_id WHERE a.episode_id=? AND a.attempt_id=?",
        params![string(result,"episode_id")?, u64_field(result,"attempt_id")?],
        |row| Ok((row.get(0)?,row.get(1)?))
    ).optional().map_err(db_error)?;
    match accepted {
        None => Ok(false),
        Some((saved, lease))
            if uenv_contracts::same_json(&decode(saved.clone())?, result)?
                && decode(lease.clone())? == report["lease"] =>
        {
            Ok(true)
        }
        Some(_) => Err(ControlError::new("RESULT_ALREADY_ACCEPTED")),
    }
}

mod management;
use uenv_common::ports::Clock;

pub struct SqliteEpisodeRepository {
    db: Connection,
    capacity: usize,
}
impl SqliteEpisodeRepository {
    pub fn open(path: &Path, capacity: usize) -> Result<Self> {
        let db = open(path)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS input_files(reference TEXT PRIMARY KEY NOT NULL);
          CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,spec TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS batches(batch_id TEXT PRIMARY KEY,digest TEXT NOT NULL,receipt TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS episodes(episode_id TEXT PRIMARY KEY,request_id TEXT UNIQUE NOT NULL,run_id TEXT NOT NULL REFERENCES runs(run_id),request TEXT NOT NULL,plan TEXT NOT NULL,state TEXT NOT NULL,lease TEXT,worker_id TEXT,result TEXT);
          CREATE TABLE IF NOT EXISTS attempts(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,result TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,episode_id TEXT NOT NULL,payload TEXT NOT NULL,acked INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS retry_delays(episode_id TEXT PRIMARY KEY,not_before_ms INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS dispatches(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,worker_id TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS attempt_leases(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,lease TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS attempt_files(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,reference TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id,reference),FOREIGN KEY(episode_id,attempt_id) REFERENCES dispatches(episode_id,attempt_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS workers(worker_id TEXT PRIMARY KEY,registration TEXT NOT NULL,heartbeat TEXT,seen_at_ms INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS placement_cursor(id INTEGER PRIMARY KEY,last_worker TEXT);").map_err(db_error)?;
        // Remove retired user ownership while preserving runs and verified uploads.
        // This transaction is idempotent and also handles pre-cancellation databases.
        let tx = db.unchecked_transaction().map_err(db_error)?;
        for table in ["input_files", "runs", "batches"] {
            let has_owner: bool = tx
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?) WHERE name='owner')",
                    [table],
                    |r| r.get(0),
                )
                .map_err(db_error)?;
            if has_owner {
                if table == "input_files" {
                    tx.execute_batch("CREATE TABLE input_files_shared(reference TEXT PRIMARY KEY NOT NULL);
                        INSERT INTO input_files_shared SELECT DISTINCT reference FROM input_files;
                        DROP TABLE input_files; ALTER TABLE input_files_shared RENAME TO input_files;").map_err(db_error)?;
                } else {
                    tx.execute_batch(&format!("ALTER TABLE {table} DROP COLUMN owner;"))
                        .map_err(db_error)?;
                }
            }
        }
        tx.commit().map_err(db_error)?;
        let run_columns: Vec<String> = db
            .prepare("PRAGMA table_info(runs)")
            .map_err(db_error)?
            .query_map([], |r| r.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !run_columns
            .iter()
            .any(|column| column == "cancellation_requested")
        {
            db.execute_batch(
                "ALTER TABLE runs ADD COLUMN cancellation_requested INTEGER NOT NULL DEFAULT 0;",
            )
            .map_err(db_error)?;
        }
        db.execute_batch("CREATE INDEX IF NOT EXISTS run_episode_state ON episodes(run_id,state); CREATE INDEX IF NOT EXISTS notification_episode_sequence ON notifications(episode_id,id);")
            .map_err(db_error)?;
        let columns: Vec<String> = db
            .prepare("PRAGMA table_info(dispatches)")
            .map_err(db_error)?
            .query_map([], |r| r.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !columns.iter().any(|c| c == "released_at_ms") {
            db.execute_batch("ALTER TABLE dispatches ADD COLUMN released_at_ms INTEGER;
              UPDATE dispatches SET released_at_ms=(SELECT json_extract(a.result,'$.finished_at_ms') FROM attempts a WHERE a.episode_id=dispatches.episode_id AND a.attempt_id=dispatches.attempt_id AND json_extract(a.result,'$.cleanup_status')='completed');").map_err(db_error)?;
        }
        db.execute_batch("CREATE INDEX IF NOT EXISTS dispatch_worker_active ON dispatches(worker_id,released_at_ms); CREATE INDEX IF NOT EXISTS episode_queue ON episodes(state); CREATE INDEX IF NOT EXISTS dispatch_worker_lease ON dispatches(worker_id,json_extract(payload,'$.lease.lease_id'));").map_err(db_error)?;
        let attempt_columns: Vec<String> = db
            .prepare("PRAGMA table_info(attempts)")
            .map_err(db_error)?
            .query_map([], |row| row.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !attempt_columns.iter().any(|name| name == "accepted_at_ms") {
            db.execute_batch(
                "ALTER TABLE attempts ADD COLUMN accepted_at_ms INTEGER NOT NULL DEFAULT 0;
                UPDATE attempts SET accepted_at_ms=CAST(strftime('%s','now') AS INTEGER)*1000;",
            )
            .map_err(db_error)?;
        }
        db.execute_batch(
            "CREATE TABLE IF NOT EXISTS server_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);",
        )
        .map_err(db_error)?;
        db.execute("INSERT INTO server_metadata(key,value) VALUES('storage_identity',?) ON CONFLICT DO NOTHING",
            [uuid::Uuid::new_v4().to_string()]).map_err(db_error)?;
        management::initialize(&db)?;
        Ok(Self { db, capacity })
    }
}
impl crate::domain::ports::EpisodeRepository for SqliteEpisodeRepository {
    fn storage_identity(&self) -> Result<String> {
        self.db
            .query_row(
                "SELECT value FROM server_metadata WHERE key='storage_identity'",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)
    }
    fn retention_snapshot(&self, now: u64) -> Result<crate::domain::retention::RetentionSnapshot> {
        use std::collections::BTreeSet;
        let tx = self.db.unchecked_transaction().map_err(db_error)?;
        let active: u64 = tx
            .query_row(
                "SELECT COUNT(*) FROM dispatches WHERE released_at_ms IS NULL",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if active > 0 {
            return Err(ControlError::new("UNRELEASED_ATTEMPTS_BLOCK_MAINTENANCE"));
        }
        let mut protected = BTreeSet::new();
        let mut collect = |value: &Value| -> Result<()> {
            let mut refs = BTreeSet::new();
            uenv_common::references::collect_references(value, &mut refs);
            for reference in refs {
                let reference: Value = serde_json::from_slice(&reference)
                    .map_err(|_| ControlError::new("CORRUPT_DATABASE_RECORD"))?;
                protected.insert(string(&reference, "digest")?.to_owned());
            }
            if protected.len() > 1_000_000 {
                return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
            }
            Ok(())
        };
        for sql in [
            "SELECT reference FROM input_files",
            "SELECT request FROM episodes",
            "SELECT plan FROM episodes",
        ] {
            let mut query = tx.prepare(sql).map_err(db_error)?;
            let rows = query
                .query_map([], |r| r.get::<_, String>(0))
                .map_err(db_error)?;
            for raw in rows {
                collect(&decode(raw.map_err(db_error)?)?)?;
            }
        }
        let mut trajectories = Vec::new();
        {
            let mut query = tx.prepare("SELECT a.result,a.accepted_at_ms,r.spec FROM attempts a JOIN episodes e ON e.episode_id=a.episode_id JOIN runs r ON r.run_id=e.run_id").map_err(db_error)?;
            let rows = query
                .query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, u64>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })
                .map_err(db_error)?;
            for raw in rows {
                let (result, accepted, run) = raw.map_err(db_error)?;
                let mut result = decode(result)?;
                let expiry = accepted.saturating_add(
                    u64_field(&decode(run)?, "trajectory_retention_days")?
                        .saturating_mul(86_400_000),
                );
                if let Some(reference) = result.as_object_mut().unwrap().remove("trajectory_ref") {
                    let mut identity = json!({"trajectory_ref":reference});
                    for key in ["run_id", "episode_id", "attempt_id", "dataset", "sample_id"] {
                        identity[key] = result[key].clone();
                    }
                    trajectories.push((identity, now >= expiry));
                    if trajectories.len() > 100_000 {
                        return Err(ControlError::new("MAINTENANCE_TRAJECTORY_LIMIT"));
                    }
                }
                // Final answers, evidence and every non-trajectory reference remain live.
                collect(&result)?;
            }
        }
        tx.commit().map_err(db_error)?;
        Ok(crate::domain::retention::RetentionSnapshot {
            protected_digests: protected,
            trajectories,
        })
    }

    fn scheduling_metrics(&self) -> Result<crate::domain::monitoring::SchedulingMetrics> {
        let tx = self.db.unchecked_transaction().map_err(db_error)?;
        let episodes = {
            let mut query = tx
                .prepare("SELECT state,COUNT(*) FROM episodes GROUP BY state")
                .map_err(db_error)?;
            query
                .query_map([], |row| {
                    Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?))
                })
                .map_err(db_error)?
                .collect::<std::result::Result<_, _>>()
                .map_err(db_error)?
        };
        let registered_workers = tx
            .query_row("SELECT COUNT(*) FROM workers", [], |r| r.get(0))
            .map_err(db_error)?;
        let reserved_attempts = tx
            .query_row(
                "SELECT COUNT(*) FROM dispatches WHERE released_at_ms IS NULL",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        let pending_cleanup = tx.query_row("SELECT COUNT(*) FROM dispatches d JOIN attempts a ON a.episode_id=d.episode_id AND a.attempt_id=d.attempt_id WHERE d.released_at_ms IS NULL", [], |r| r.get(0)).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(crate::domain::monitoring::SchedulingMetrics {
            episodes,
            registered_workers,
            reserved_attempts,
            pending_cleanup,
        })
    }

    fn record_input_file(&mut self, reference: &Value) -> Result<()> {
        self.db
            .execute(
                "INSERT INTO input_files VALUES(?) ON CONFLICT DO NOTHING",
                params![encode(reference)?],
            )
            .map_err(db_error)?;
        Ok(())
    }
    fn has_input_file(&self, reference: &Value) -> Result<bool> {
        self.db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM input_files WHERE reference=?)",
                params![encode(reference)?],
                |r| r.get(0),
            )
            .map_err(db_error)
    }
    fn submission_snapshot(
        &self,
        batch: &Value,
        schema: &ContractSchema,
    ) -> Result<(Option<Value>, std::collections::BTreeMap<String, Value>)> {
        schema.validate("BatchRequest", batch)?;
        let previous: Option<(String, String)> = self
            .db
            .query_row(
                "SELECT digest,receipt FROM batches WHERE batch_id=?",
                [string(batch, "batch_id")?],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        if let Some((stored, receipt)) = previous {
            if stored != digest(batch)? {
                return Err(ControlError::new("BATCH_IDEMPOTENCY_CONFLICT"));
            }
            return Ok((Some(decode(receipt)?), Default::default()));
        }
        let run_id = string(&batch["run_spec"], "run_id")?;
        let old: Option<String> = self
            .db
            .query_row("SELECT spec FROM runs WHERE run_id=?", [run_id], |r| {
                r.get(0)
            })
            .optional()
            .map_err(db_error)?;
        if old.is_some()
            && self
                .db
                .query_row(
                    "SELECT cancellation_requested FROM runs WHERE run_id=?",
                    [run_id],
                    |r| r.get::<_, bool>(0),
                )
                .map_err(db_error)?
        {
            return Err(ControlError::new("RUN_CANCELLED"));
        }
        let old_spec = old.map(decode).transpose()?;
        validate_batch_submission(batch, old_spec.as_ref(), schema)?;
        management::validate_submission(&self.db, batch)?;
        let mut plans = std::collections::BTreeMap::new();
        for episode in uenv_contracts::array(batch, "episodes")? {
            let id = string(episode, "episode_id")?;
            let existing: Option<(String, String, String)> = self
                .db
                .query_row(
                    "SELECT run_id,request,plan FROM episodes WHERE request_id=? OR episode_id=?",
                    params![string(episode, "request_id")?, id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()
                .map_err(db_error)?;
            if let Some((old_run, request, plan)) = existing {
                if old_run != run_id || decode(request)? != *episode {
                    return Err(ControlError::new("EPISODE_IDEMPOTENCY_CONFLICT"));
                }
                plans.insert(id.to_owned(), decode(plan)?);
            }
        }
        let queued: usize = self.db.query_row(
            "SELECT count(*) FROM episodes WHERE state IN ('queued','dispatched','cancel_requested')",
            [], |r| r.get(0),
        ).map_err(db_error)?;
        let added = uenv_contracts::array(batch, "episodes")?
            .len()
            .saturating_sub(plans.len());
        if queued.saturating_add(added) > self.capacity {
            return Err(ControlError::retryable("QUEUE_CAPACITY_EXCEEDED"));
        }
        Ok((None, plans))
    }
    fn submit(
        &mut self,
        batch: &Value,
        schema: &ContractSchema,
        resolve: &dyn Fn(&Value, &Value) -> Result<Value>,
    ) -> Result<Value> {
        schema.validate("BatchRequest", batch)?;
        let run = &batch["run_spec"];
        let run_id = string(run, "run_id")?;
        let batch_id = string(batch, "batch_id")?;
        let hash = digest(batch)?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let previous: Option<(String, String)> = tx
            .query_row(
                "SELECT digest,receipt FROM batches WHERE batch_id=?",
                [batch_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        if let Some((stored, receipt)) = previous {
            if stored != hash {
                return Err(ControlError::new("BATCH_IDEMPOTENCY_CONFLICT"));
            }
            return decode(receipt);
        }
        let old: Option<String> = tx
            .query_row("SELECT spec FROM runs WHERE run_id=?", [run_id], |r| {
                r.get(0)
            })
            .optional()
            .map_err(db_error)?;
        let old_spec = old.as_ref().map(|s| decode(s.clone())).transpose()?;
        if old.is_some()
            && tx
                .query_row(
                    "SELECT cancellation_requested FROM runs WHERE run_id=?",
                    [run_id],
                    |r| r.get::<_, bool>(0),
                )
                .map_err(db_error)?
        {
            return Err(ControlError::new("RUN_CANCELLED"));
        }
        validate_batch_submission(batch, old_spec.as_ref(), schema)?;
        management::validate_submission(&tx, batch)?;
        let queued:usize=tx.query_row("SELECT count(*) FROM episodes WHERE state IN ('queued','dispatched','cancel_requested')",[],|r|r.get(0)).map_err(db_error)?;
        let episodes = uenv_contracts::array(batch, "episodes")?;
        let mut added = 0;
        if old.is_none() {
            tx.execute(
                "INSERT INTO runs(run_id,spec) VALUES(?,?)",
                params![run_id, encode(run)?],
            )
            .map_err(db_error)?;
        }
        let mut ids = Vec::new();
        for episode in episodes {
            let id = string(episode, "episode_id")?;
            let request_id = string(episode, "request_id")?;
            let existing: Option<(String, String)> = tx
                .query_row(
                    "SELECT run_id,request FROM episodes WHERE request_id=? OR episode_id=?",
                    params![request_id, id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()
                .map_err(db_error)?;
            if let Some((old_run, request)) = existing {
                if old_run != run_id || decode(request)? != *episode {
                    return Err(ControlError::new("EPISODE_IDEMPOTENCY_CONFLICT"));
                }
            } else {
                added += 1;
                if queued.saturating_add(added) > self.capacity {
                    return Err(ControlError::retryable("QUEUE_CAPACITY_EXCEEDED"));
                }
                let plan = resolve(episode, run)?;
                schema.validate("ExecutionPlan", &plan)?;
                validate_execution_plan(&plan, schema)?;
                tx.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state) VALUES(?,?,?,?,?,'queued')",
                    params![id,request_id,run_id,encode(episode)?,encode(&plan)?]).map_err(db_error)?;
            }
            ids.push(id);
        }
        let receipt = json!({"batch_id":batch_id,"episode_ids":ids});
        management::index_run(&tx, run_id, Some(uenv_common::ports::SystemClock.unix_time_ms()))?;
        tx.execute(
            "INSERT INTO batches VALUES(?,?,?)",
            params![batch_id, hash, encode(&receipt)?],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(receipt)
    }

    /// Reservation and lease become durable before any Worker side effect.
    fn dispatch(
        &mut self,
        episode_id: &str,
        worker: &Value,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Value> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let dispatch = dispatch_in(&tx, episode_id, worker, epoch, now, lease_ms)?;
        tx.commit().map_err(db_error)?;
        Ok(dispatch)
    }

    fn reserve(
        &mut self,
        episode_id: &str,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Option<Value>> {
        let tx = self.db.transaction_with_behavior(TransactionBehavior::Immediate).map_err(db_error)?;
        let snapshots = worker_snapshots_in(&tx)?;
        let dispatch = reserve_in(&tx, episode_id, &snapshots, strategy, epoch, now, lease_ms)?;
        tx.commit().map_err(db_error)?;
        Ok(dispatch)
    }

    fn register_worker(&mut self, worker: &Value) -> Result<bool> {
        let id = string(worker, "worker_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let old: Option<String> = tx
            .query_row(
                "SELECT registration FROM workers WHERE worker_id=?",
                [id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(raw) = old.as_ref()
            && uenv_contracts::same_json(&decode(raw.clone())?, worker)?
        {
            return Ok(false);
        }
        if old.is_some() {
            let active: u64 = tx
                .query_row(
                    "SELECT count(*) FROM dispatches WHERE worker_id=? AND released_at_ms IS NULL",
                    [id],
                    |r| r.get(0),
                )
                .map_err(db_error)?;
            if active > 0 {
                return Err(ControlError::new(
                    "WORKER_REGISTRATION_CHANGED_WITH_RESERVATIONS",
                ));
            }
        }
        tx.execute("INSERT INTO workers(worker_id,registration) VALUES(?,?) ON CONFLICT(worker_id) DO UPDATE SET registration=excluded.registration,heartbeat=NULL,seen_at_ms=0",params![id,encode(worker)?]).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(true)
    }

    fn heartbeat_worker(&mut self, hb: &Value, now: u64) -> Result<bool> {
        let id = string(hb, "worker_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let (registration, old, seen): (String, Option<String>, u64) = tx
            .query_row(
                "SELECT registration,heartbeat,seen_at_ms FROM workers WHERE worker_id=?",
                [id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .map_err(db_error)?;
        let worker = decode(registration)?;
        if u64_field(hb, "available_slots")? > u64_field(&worker, "capacity")? {
            return Err(ControlError::new("INVALID_REPORTED_CAPACITY"));
        }
        let leases = hb["active_leases"]
            .as_array()
            .ok_or_else(|| ControlError::new("INVALID_REPORTED_LEASES"))?;
        let mut normalized = leases
            .iter()
            .map(|v| {
                v.as_str()
                    .ok_or_else(|| ControlError::new("INVALID_REPORTED_LEASES"))
            })
            .collect::<Result<Vec<_>>>()?;
        normalized.sort();
        normalized.dedup();
        if normalized.len() != leases.len() {
            return Err(ControlError::new("DUPLICATE_REPORTED_LEASE"));
        }
        let mut current = hb.clone();
        current["active_leases"] = json!(normalized);
        let old = old.map(decode).transpose()?;
        let changed = old.is_none()
            || now.saturating_sub(seen) > 15000
            || [
                "active_leases",
                "available_slots",
                "draining",
                "ready_preparations",
                "preparation_ready",
            ]
            .iter()
            .any(|k| old.as_ref().unwrap()[*k] != current[*k]);
        tx.execute(
            "UPDATE workers SET heartbeat=?,seen_at_ms=? WHERE worker_id=?",
            params![encode(&current)?, now, id],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(changed)
    }
    fn workers(&self) -> Result<Vec<Value>> {
        worker_snapshots_in(&self.db)
    }
    fn next_scheduling_wakeup(&self, now: u64) -> Result<Option<u64>> {
        self.db.query_row("SELECT MIN(CASE WHEN r.not_before_ms>? THEN MIN(r.not_before_ms,json_extract(e.plan,'$.deadline_at_ms')) ELSE json_extract(e.plan,'$.deadline_at_ms') END) FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id WHERE e.state IN ('queued','dispatched','cancel_requested')",[now],|r|r.get(0)).map_err(db_error)
    }
    fn reserve_waiting(
        &mut self,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<()> {
        // One consistent capacity snapshot per transaction. Reservations below
        // update this local view; no cache survives commit or a competing writer.
        let tx = self.db.transaction_with_behavior(TransactionBehavior::Immediate).map_err(db_error)?;
        let ids: Vec<String> = {
            let mut q = tx.prepare("SELECT e.episode_id FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id WHERE state='queued' AND COALESCE(r.not_before_ms,0)<=? AND json_extract(plan,'$.deadline_at_ms')>? ORDER BY e.rowid").map_err(db_error)?;
            q.query_map(params![now, now], |r| r.get(0)).map_err(db_error)?
                .collect::<std::result::Result<_, _>>().map_err(db_error)?
        };
        if ids.is_empty() { return Ok(()); }
        let mut snapshots = worker_snapshots_in(&tx)?;
        for id in ids {
            let mut slots = false;
            for snapshot in &snapshots {
                if let Some(capacity) = crate::domain::worker_capacity::current_capacity(snapshot, now)? {
                    slots |= capacity.effective_load < u64_field(capacity.registration, "capacity")?;
                }
            }
            if !slots { break; }
            if let Some(dispatch) = reserve_in(&tx, &id, &snapshots, strategy, epoch, now, lease_ms)? {
                let snapshot = snapshots.iter_mut().find(|s| s["registration"]["worker_id"] == dispatch["lease"]["worker_id"]).unwrap();
                snapshot["known_leases"].as_array_mut().unwrap().push(dispatch["lease"]["lease_id"].clone());
                snapshot["reservations"].as_array_mut().unwrap().push(dispatch);
            }
        }
        tx.commit().map_err(db_error)?;
        Ok(())
    }

    fn confirm_cleanup(&mut self, worker_id: &str, c: &Value, now: u64) -> Result<bool> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let id = string(c, "episode_id")?;
        let attempt = u64_field(c, "attempt_id")?;
        let (owner,payload,result):(String,String,Option<String>)=tx.query_row(
            "SELECT d.worker_id,d.payload,a.result FROM dispatches d LEFT JOIN attempts a ON a.episode_id=d.episode_id AND a.attempt_id=d.attempt_id WHERE d.episode_id=? AND d.attempt_id=?",
            params![id,attempt],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).map_err(db_error)?;
        if owner != worker_id || decode(payload)?["lease"] != c["lease"] {
            return Err(ControlError::new("CLEANUP_OWNERSHIP_MISMATCH"));
        }
        if result.is_none() {
            return Err(ControlError::new("RESULT_NOT_ACCEPTED"));
        }
        let changed=tx.execute("UPDATE dispatches SET released_at_ms=? WHERE episode_id=? AND attempt_id=? AND released_at_ms IS NULL",params![now,id,attempt]).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(changed > 0)
    }
    fn accept_result(&mut self, report: &Value, schema: &ContractSchema, now: u64) -> Result<()> {
        schema.validate("ResultReport", report)?;
        let result = &report["result"];
        let episode_id = string(result, "episode_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        if accepted_report(&tx, report)? {
            return Ok(());
        }
        let (plan, state, lease, previous): (String, String, Option<String>, Option<String>) = tx
            .query_row(
                "SELECT plan,state,lease,result FROM episodes WHERE episode_id=?",
                [episode_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .map_err(db_error)?;
        let plan = decode(plan)?;
        if lease.map(decode).transpose()?.as_ref() != Some(&report["lease"]) {
            return Err(ControlError::new("STALE_RESULT_LEASE"));
        }
        let server_closed = matches!(state.as_str(), "timeout" | "cancelled")
            && previous
                .as_ref()
                .map(|raw| decode(raw.clone()))
                .transpose()?
                .is_some_and(|v| v["error"]["code"] == "WORKER_RESULT_TIMEOUT");
        if let Some(previous) = previous.filter(|_| !server_closed) {
            return if uenv_contracts::same_json(&decode(previous)?, result)? {
                Ok(())
            } else {
                Err(ControlError::new("RESULT_ALREADY_ACCEPTED"))
            };
        }
        // Exact saved lease fences result ownership. Expiry prevents new
        // admission; it must not discard an already running attempt's cleanup
        // report merely because the network or cleanup finished after expiry.
        if state != "dispatched" && state != "cancel_requested" && !server_closed {
            return Err(ControlError::new("INVALID_EPISODE_STATE"));
        }
        validate_result_for_plan(result, &plan, schema)?;
        let encoded = encode(result)?;
        tx.execute(
            "INSERT INTO attempts(episode_id,attempt_id,result,accepted_at_ms) VALUES(?,?,?,?)",
            params![episode_id, u64_field(result, "attempt_id")?, encoded, now],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO attempt_leases VALUES(?,?,?)",
            params![
                episode_id,
                u64_field(result, "attempt_id")?,
                encode(&report["lease"])?
            ],
        )
        .map_err(db_error)?;
        if result["cleanup_status"] == "completed" {
            tx.execute("UPDATE dispatches SET released_at_ms=? WHERE episode_id=? AND attempt_id=? AND released_at_ms IS NULL",
                params![now,episode_id,u64_field(result,"attempt_id")?]).map_err(db_error)?;
        }
        // Late reports supply real usage, evidence and cleanup, but cannot reopen
        // a terminal episode or publish a second terminal notification.
        if server_closed {
            return tx.commit().map_err(db_error);
        }
        let run: String = tx
            .query_row(
                "SELECT spec FROM runs WHERE run_id=?",
                [string(&plan, "run_id")?],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        let run = decode(run)?;
        let retry = &run["retry"];
        let attempt = u64_field(&plan, "attempt_id")?;
        let delay = u64_field(retry, "initial_backoff_ms")?
            .saturating_mul(2_u64.saturating_pow(attempt.saturating_sub(1).min(63) as u32))
            .min(u64_field(retry, "max_backoff_ms")?);
        if state == "dispatched"
            && result["execution_status"] == "failed"
            && result["error"]["retryable"] == true
            && result["cleanup_status"] == "completed"
            && attempt < u64_field(retry, "max_attempts")?
            && now.saturating_add(delay) < u64_field(&plan, "deadline_at_ms")?
        {
            let next = crate::application::plan::retry_execution_plan(
                &plan,
                schema,
                u64_field(retry, "max_attempts")?,
            )?;
            tx.execute("UPDATE episodes SET plan=?,state='queued',lease=NULL,worker_id=NULL,result=NULL WHERE episode_id=?",params![encode(&next)?,episode_id]).map_err(db_error)?;
            tx.execute(
                "INSERT OR REPLACE INTO retry_delays VALUES(?,?)",
                params![episode_id, now.saturating_add(delay)],
            )
            .map_err(db_error)?;
            return tx.commit().map_err(db_error);
        }
        let mut terminal = result.clone();
        if state == "cancel_requested" {
            terminal["execution_status"] = json!("cancelled");
            terminal.as_object_mut().unwrap().remove("score");
            terminal
                .as_object_mut()
                .unwrap()
                .remove("termination_reason");
        }
        let encoded = encode(&terminal)?;
        tx.execute(
            "UPDATE episodes SET state=?,result=? WHERE episode_id=?",
            params![string(&terminal, "execution_status")?, encoded, episode_id],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO notifications(episode_id,payload) VALUES(?,?)",
            params![episode_id, encoded],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)
    }

    /// Scheduling reads use durable rows, so a restart cannot lose dispatches.
    fn expire_deadlines(&mut self, now: u64) -> Result<usize> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let plans: Vec<String> = {
            let mut q=tx.prepare("SELECT plan FROM episodes WHERE state IN ('queued','dispatched','cancel_requested') AND json_extract(plan,'$.deadline_at_ms')<=?").map_err(db_error)?;
            q.query_map([now], |r| r.get(0))
                .map_err(db_error)?
                .collect::<std::result::Result<_, _>>()
                .map_err(db_error)?
        };
        for raw in &plans {
            let plan = decode(raw.clone())?;
            let id = string(&plan, "episode_id")?;
            let previous:Option<String>=tx.query_row("SELECT result FROM attempts WHERE episode_id=? ORDER BY attempt_id DESC LIMIT 1",[id],|r|r.get(0)).optional().map_err(db_error)?;
            let usage = match previous {
                Some(raw) => decode(raw)?["usage"].clone(),
                None => json!({"generation_count":0,"tool_call_count":0,"output_token_count":0}),
            };
            let state: String = tx
                .query_row("SELECT state FROM episodes WHERE episode_id=?", [id], |r| {
                    r.get(0)
                })
                .map_err(db_error)?;
            let mut result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"timeout","cleanup_status":"completed","finished_at_ms":now,"usage":usage,"error":{"code":"QUEUE_TIMEOUT","phase":"queue","message":"Deadline reached before dispatch","retryable":false}});
            if state != "queued" {
                let payload: String = tx
                    .query_row(
                        "SELECT payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                        params![id, u64_field(&plan, "attempt_id")?],
                        |r| r.get(0),
                    )
                    .map_err(db_error)?;
                result["usage"] = decode(payload)?["consumed_usage"].clone();
                result["cleanup_status"] = json!("pending");
                result["execution_status"] = json!(if state == "cancel_requested" {
                    "cancelled"
                } else {
                    "timeout"
                });
                result["error"] = json!({"code":"WORKER_RESULT_TIMEOUT","phase":"agent",
                    "message":"Deadline reached before Worker result; usage is the last confirmed usage and resources remain reserved","retryable":false});
            }
            let encoded = encode(&result)?;
            tx.execute(
                "UPDATE episodes SET state=?,result=? WHERE episode_id=?",
                params![string(&result, "execution_status")?, encoded, id],
            )
            .map_err(db_error)?;
            tx.execute(
                "INSERT INTO notifications(episode_id,payload) VALUES(?,?)",
                params![id, encoded],
            )
            .map_err(db_error)?;
        }
        tx.commit().map_err(db_error)?;
        Ok(plans.len())
    }
    fn queued(&self, now: u64, limit: usize) -> Result<Vec<String>> {
        let mut q=self.db.prepare("SELECT e.episode_id FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id WHERE e.state='queued' AND COALESCE(r.not_before_ms,0)<=? ORDER BY e.rowid LIMIT ?").map_err(db_error)?;
        q.query_map(params![now, limit as u64], |r| r.get(0))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)
    }
    fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool)>> {
        let mut q=self.db.prepare("SELECT d.payload,e.state FROM dispatches d JOIN episodes e ON e.episode_id=d.episode_id WHERE d.worker_id=? AND d.released_at_ms IS NULL AND (e.state IN ('dispatched','cancel_requested') OR json_extract(e.result,'$.error.code')='WORKER_RESULT_TIMEOUT') AND d.attempt_id=json_extract(e.plan,'$.attempt_id')").map_err(db_error)?;
        q.query_map([worker_id], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })
        .map_err(db_error)?
        .map(|row| {
            let (raw, state) = row.map_err(db_error)?;
            Ok((decode(raw)?, state != "dispatched"))
        })
        .collect()
    }
    fn file_dispatch(&self, worker_id: &str, request: &Value) -> Result<Value> {
        let row: Option<(String, String)> = self
            .db
            .query_row(
                "SELECT worker_id,payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![
                    string(request, "episode_id")?,
                    u64_field(request, "attempt_id")?
                ],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        let (assigned, raw) =
            row.ok_or_else(|| ControlError::new("FILE_TRANSFER_ACCESS_DENIED"))?;
        let dispatch = decode(raw)?;
        if assigned != worker_id || dispatch["lease"] != request["lease"] {
            return Err(ControlError::new("FILE_TRANSFER_ACCESS_DENIED"));
        }
        Ok(dispatch)
    }
    fn grant_attempt_file(&mut self, worker_id: &str, request: &Value) -> Result<()> {
        self.file_dispatch(worker_id, request)?;
        self.db
            .execute(
                "INSERT INTO attempt_files VALUES(?,?,?) ON CONFLICT DO NOTHING",
                params![
                    string(request, "episode_id")?,
                    u64_field(request, "attempt_id")?,
                    encode(&request["artifact_ref"])?
                ],
            )
            .map_err(db_error)?;
        Ok(())
    }
    fn attempt_file_references(
        &self,
        episode_id: &str,
        attempt_id: u64,
    ) -> Result<BTreeSet<Vec<u8>>> {
        let mut allowed = BTreeSet::new();
        let dispatch: Option<String> = self
            .db
            .query_row(
                "SELECT payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![episode_id, attempt_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(raw) = dispatch {
            // Private scoring inputs never become client-readable through their presence in a plan.
            uenv_common::references::collect_references(
                &decode(raw)?["plan"]["task"]["input"],
                &mut allowed,
            );
        }
        let mut query = self
            .db
            .prepare("SELECT reference FROM attempt_files WHERE episode_id=? AND attempt_id=?")
            .map_err(db_error)?;
        for raw in query
            .query_map(params![episode_id, attempt_id], |r| r.get::<_, String>(0))
            .map_err(db_error)?
        {
            allowed.insert(canonical_bytes(&decode(raw.map_err(db_error)?)?)?);
        }
        Ok(allowed)
    }
    fn verify_report_worker(&self, worker_id: &str, report: &Value) -> Result<()> {
        let saved: String = self
            .db
            .query_row(
                "SELECT worker_id FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![
                    string(&report["result"], "episode_id")?,
                    u64_field(&report["result"], "attempt_id")?
                ],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if saved != worker_id {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        Ok(())
    }

    fn attempt_dispatch(&self, episode_id: &str, attempt_id: u64) -> Result<Value> {
        let raw: Option<String> = self
            .db
            .query_row(
                "SELECT payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![episode_id, attempt_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        decode(raw.ok_or_else(|| ControlError::new("ATTEMPT_DISPATCH_UNAVAILABLE"))?)
    }

    fn attempt_result(&self, episode_id: &str, attempt_id: u64) -> Result<Value> {
        let raw: Option<String> = self
            .db
            .query_row(
                "SELECT result FROM attempts WHERE episode_id=? AND attempt_id=?",
                params![episode_id, attempt_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        decode(raw.ok_or_else(|| ControlError::new("ATTEMPT_RESULT_UNAVAILABLE"))?)
    }

    fn trajectory_expires_at(&self, episode_id: &str, attempt_id: u64) -> Result<u64> {
        // Require an accepted attempt before computing trajectory expiry.
        let _ = self.attempt_result(episode_id, attempt_id)?;
        let (accepted, raw): (u64, String) = self.db.query_row(
            "SELECT a.accepted_at_ms,r.spec FROM attempts a JOIN episodes e ON e.episode_id=a.episode_id JOIN runs r ON r.run_id=e.run_id WHERE a.episode_id=? AND a.attempt_id=?",
            params![episode_id, attempt_id], |row| Ok((row.get(0)?,row.get(1)?))
        ).map_err(db_error)?;
        let days = u64_field(&decode(raw)?, "trajectory_retention_days")?;
        Ok(accepted.saturating_add(days.saturating_mul(86_400_000)))
    }

    fn is_report_accepted(&self, report: &Value) -> Result<bool> {
        accepted_report(&self.db, report)
    }

    fn result_events(&self, query: &Value) -> Result<Vec<Value>> {
        let run_id = string(query, "run_id")?;
        let _ = self.statuses(run_id)?;
        let after = query
            .get("after_sequence")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        let limit = u64_field(query, "limit")?;
        if limit == 0 || limit > 1000 || after > i64::MAX as u64 {
            return Err(ControlError::new("INVALID_RESULT_CURSOR"));
        }
        let episode = query.get("episode_id").and_then(Value::as_str);
        let mut q = self.db.prepare("SELECT n.id,n.payload FROM notifications n JOIN episodes e ON e.episode_id=n.episode_id WHERE e.run_id=? AND n.id>? AND (? IS NULL OR e.episode_id=?) ORDER BY n.id LIMIT ?").map_err(db_error)?;
        q.query_map(params![run_id, after, episode, episode, limit], |r| {
            Ok((r.get::<_, u64>(0)?, r.get::<_, String>(1)?))
        })
        .map_err(db_error)?
        .map(|row| {
            let (sequence, payload) = row.map_err(db_error)?;
            Ok(json!({"sequence":sequence,"result":decode(payload)?}))
        })
        .collect()
    }

    /// A queued cancellation creates no model output or invented trajectory.
    /// Running work must terminate through the Worker cleanup/result path.
    fn cancel_episode(&mut self, request: &Value, now: u64) -> Result<()> {
        let episode_id = string(request, "episode_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let (state, raw): (String, String) = tx
            .query_row(
                "SELECT state,plan FROM episodes WHERE episode_id=?",
                [episode_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .map_err(db_error)?;
        cancel_in_transaction(&tx, episode_id, &state, raw, now)?;
        tx.commit().map_err(db_error)
    }
    fn cancel_run(&mut self, run_id: &str, now: u64) -> Result<()> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let exists: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM runs WHERE run_id=?)",
                [run_id],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if !exists {
            return Err(ControlError::new("RUN_NOT_FOUND"));
        }
        tx.execute(
            "UPDATE runs SET cancellation_requested=1 WHERE run_id=?",
            [run_id],
        )
        .map_err(db_error)?;
        let rows: Vec<(String, String, String)> = {
            let mut q = tx.prepare("SELECT episode_id,state,plan FROM episodes WHERE run_id=? AND state IN ('queued','dispatched')").map_err(db_error)?;
            q.query_map([run_id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
                .map_err(db_error)?
                .collect::<std::result::Result<_, _>>()
                .map_err(db_error)?
        };
        for (id, state, plan) in rows {
            cancel_in_transaction(&tx, &id, &state, plan, now)?;
        }
        tx.commit().map_err(db_error)
    }

    fn run_ids(&self, limit: usize, offset: usize) -> Result<Vec<String>> {
        if limit == 0 || limit > 101 {
            return Err(ControlError::new("INVALID_RUN_PAGE_SIZE"));
        }
        let mut query = self
            .db
            .prepare("SELECT run_id FROM runs ORDER BY run_id LIMIT ? OFFSET ?")
            .map_err(db_error)?;
        query
            .query_map(
                params![
                    limit as i64,
                    i64::try_from(offset).map_err(|_| ControlError::new("INVALID_RUN_OFFSET"))?
                ],
                |row| row.get(0),
            )
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)
    }

    fn run_spec(&self, run_id: &str) -> Result<Value> {
        let record: Option<String> = self
            .db
            .query_row("SELECT spec FROM runs WHERE run_id=?", [run_id], |row| row.get(0))
            .optional()
            .map_err(db_error)?;
        let spec = record.ok_or_else(|| ControlError::new("RUN_NOT_FOUND"))?;
        decode(spec)
    }

    fn run_status(&self, run_id: &str) -> Result<Value> {
        let tx = self.db.unchecked_transaction().map_err(db_error)?;
        let record: Option<bool> = tx
            .query_row(
                "SELECT cancellation_requested FROM runs WHERE run_id=?",
                [run_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        let Some(cancellation_requested) = record else {
            return Err(ControlError::new("RUN_NOT_FOUND"));
        };
        let mut query = tx
            .prepare(
                "SELECT state,count(*) FROM episodes WHERE run_id=? GROUP BY state ORDER BY state",
            )
            .map_err(db_error)?;
        let counts = query
            .query_map([run_id], |r| {
                Ok(json!({"state":r.get::<_, String>(0)?, "episode_count":r.get::<_, u64>(1)?}))
            })
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?;
        Ok(
            json!({"run_id":run_id, "cancellation_requested":cancellation_requested, "counts":counts}),
        )
    }

    fn statuses(&self, run_id: &str) -> Result<Vec<(String, String)>> {
        let exists: bool = self
            .db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM runs WHERE run_id=?)",
                [run_id],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if !exists {
            return Err(ControlError::new("RUN_NOT_FOUND"));
        }
        let mut q = self
            .db
            .prepare("SELECT episode_id,state FROM episodes WHERE run_id=? ORDER BY episode_id")
            .map_err(db_error)?;
        q.query_map([run_id], |r| Ok((r.get(0)?, r.get(1)?)))
            .map_err(db_error)?
            .map(|r| r.map_err(db_error))
            .collect()
    }

    fn results(&self, run_id: &str) -> Result<Vec<Value>> {
        let exists: bool = self
            .db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM runs WHERE run_id=?)",
                [run_id],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if !exists {
            return Err(ControlError::new("RUN_NOT_FOUND"));
        }
        let mut query=self.db.prepare("SELECT result FROM episodes WHERE run_id=? AND result IS NOT NULL ORDER BY episode_id").map_err(db_error)?;
        query
            .query_map([run_id], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|v| decode(v.map_err(db_error)?))
            .collect()
    }
}

fn cancel_in_transaction(
    tx: &rusqlite::Transaction<'_>,
    episode_id: &str,
    state: &str,
    raw: String,
    now: u64,
) -> Result<()> {
    if state == "queued" {
        let plan = decode(raw)?;
        let mut result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":now,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
        let previous: Option<String> = tx.query_row(
            "SELECT result FROM attempts WHERE episode_id=? AND result IS NOT NULL ORDER BY attempt_id DESC LIMIT 1",
            [episode_id], |r| r.get(0),
        ).optional().map_err(db_error)?;
        if let Some(previous) = previous {
            result["usage"] = decode(previous)?["usage"].clone();
        }
        let encoded = encode(&result)?;
        tx.execute(
            "UPDATE episodes SET state='cancelled',result=? WHERE episode_id=?",
            params![encoded, episode_id],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO notifications(episode_id,payload) VALUES(?,?)",
            params![episode_id, encoded],
        )
        .map_err(db_error)?;
    } else if state == "dispatched" {
        tx.execute(
            "UPDATE episodes SET state='cancel_requested' WHERE episode_id=?",
            [episode_id],
        )
        .map_err(db_error)?;
    }
    Ok(())
}

fn dispatch_in(
    tx: &rusqlite::Transaction<'_>,
    episode_id: &str,
    worker: &Value,
    epoch: u64,
    now: u64,
    lease_ms: u64,
) -> Result<Value> {
    let (plan, state): (String, String) = tx
        .query_row(
            "SELECT plan,state FROM episodes WHERE episode_id=?",
            [episode_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(db_error)?;
    if state != "queued" {
        return Err(ControlError::new("EPISODE_NOT_QUEUED"));
    }
    let not_before: Option<u64> = tx
        .query_row(
            "SELECT not_before_ms FROM retry_delays WHERE episode_id=?",
            [episode_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    if not_before.is_some_and(|value| now < value) {
        return Err(ControlError::new("RETRY_BACKOFF_ACTIVE"));
    }
    let plan = decode(plan)?;
    let required = uenv_contracts::array(&plan, "required_capabilities")?;
    let available = uenv_contracts::array(worker, "capabilities")?;
    if required.iter().any(|c| !available.contains(c)) {
        return Err(ControlError::new("WORKER_CAPABILITY_MISMATCH"));
    }
    let components = uenv_contracts::array(worker, "components")?;
    for selected in [
        &plan["dataset_package"],
        &plan["agent"]["implementation"],
        &plan["backend"]["implementation"],
    ]
    .into_iter()
    .chain(
        uenv_contracts::array(&plan, "tools")?
            .iter()
            .map(|v| &v["implementation"]),
    ) {
        if !components.contains(selected) {
            return Err(ControlError::new("WORKER_COMPONENT_UNAVAILABLE"));
        }
    }
    let worker_id = string(worker, "worker_id")?;
    let mut statement=tx.prepare("SELECT json_extract(payload,'$.plan') FROM dispatches WHERE worker_id=? AND released_at_ms IS NULL").map_err(db_error)?;
    let active = statement
        .query_map([worker_id], |r| r.get::<_, String>(0))
        .map_err(db_error)?
        .map(|v| decode(v.map_err(db_error)?))
        .collect::<Result<Vec<_>>>()?;
    if active.len() as u64 >= u64_field(worker, "capacity")? {
        return Err(ControlError::new("WORKER_CAPACITY_EXCEEDED"));
    }
    let allocations = active
        .iter()
        .map(|p| p["backend"]["resources"].clone())
        .chain([plan["backend"]["resources"].clone()])
        .collect::<Vec<_>>();
    if !crate::domain::resource_fit::fits(&worker["resource_capacity"], &allocations)? {
        return Err(ControlError::new("WORKER_RESOURCES_EXCEEDED"));
    }
    drop(statement);
    // A scheduling tick can predate a concurrently accepted submission.
    // Never enlarge its budget; the original absolute deadline remains intact.
    let remaining = u64_field(&plan, "deadline_at_ms")?
        .saturating_sub(now)
        .min(u64_field(&plan["limits"], "total_timeout_ms")?);
    if remaining == 0 {
        return Err(ControlError::new("EPISODE_TIMEOUT"));
    }
    let previous: Option<String> = tx
        .query_row(
            "SELECT result FROM attempts WHERE episode_id=? ORDER BY attempt_id DESC LIMIT 1",
            [episode_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    let usage = match previous {
        Some(value) => decode(value)?["usage"].clone(),
        None => json!({"generation_count":0,"tool_call_count":0,"output_token_count":0}),
    };
    let lease = crate::application::lease::issue(
        worker_id,
        epoch,
        now.saturating_add(lease_ms)
            .min(u64_field(&plan, "deadline_at_ms")?),
    )?;
    tx.execute(
        "UPDATE episodes SET state='dispatched',lease=?,worker_id=? WHERE episode_id=?",
        params![encode(&lease)?, worker_id, episode_id],
    )
    .map_err(db_error)?;
    let dispatch =
        json!({"plan":plan,"lease":lease,"remaining_timeout_ms":remaining,"consumed_usage":usage});
    tx.execute(
        "INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload) VALUES(?,?,?,?)",
        params![
            episode_id,
            u64_field(&plan, "attempt_id")?,
            worker_id,
            encode(&dispatch)?
        ],
    )
    .map_err(db_error)?;
    Ok(dispatch)
}

fn reserve_in(
    tx: &rusqlite::Transaction<'_>,
    episode_id: &str,
    snapshots: &[Value],
    strategy: crate::domain::placement_policy::PlacementStrategy,
    epoch: u64,
    now: u64,
    lease_ms: u64,
) -> Result<Option<Value>> {
    use crate::domain::placement_policy::{Candidate, rank_candidates};
    use crate::domain::resource_fit;
    let raw: Option<String> = tx
        .query_row(
            "SELECT plan FROM episodes WHERE episode_id=? AND state='queued'",
            [episode_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    let Some(raw) = raw else { return Ok(None) };
    let plan = decode(raw)?;
    if u64_field(&plan, "deadline_at_ms")? <= now {
        return Ok(None);
    }
    let mut candidates = Vec::new();
    for snapshot in snapshots {
        let Some(current) = crate::domain::worker_capacity::current_capacity(snapshot, now)?
        else {
            continue;
        };
        let worker = current.registration;
        let hb = &snapshot["heartbeat"];
        let effective = current.effective_load;
        if !resource_fit::compatible(worker, &plan)
            || effective >= u64_field(worker, "capacity")?
        {
            continue;
        }
        let mut allocations = current.allocations;
        allocations.push(plan["backend"]["resources"].clone());
        if !resource_fit::fits(&worker["resource_capacity"], &allocations)? {
            continue;
        }
        candidates.push(Candidate {
            registration: worker.clone(),
            effective_load: effective,
            projected_resource_utilization: resource_fit::dominant_utilization(
                &worker["resource_capacity"],
                &allocations,
            )?,
            preparation_ready: plan.get("preparation_key").is_some_and(|key| {
                hb["ready_preparations"]
                    .as_array()
                    .is_some_and(|ready| ready.contains(key))
            }),
        });
    }
    let after: Option<String> = tx
        .query_row(
            "SELECT last_worker FROM placement_cursor WHERE id=1",
            [],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    let ranked = rank_candidates(&candidates, strategy, after.as_deref());
    let Some(id) = ranked.first() else {
        return Ok(None);
    };
    let worker = &candidates
        .iter()
        .find(|c| c.registration["worker_id"] == *id)
        .unwrap()
        .registration;
    let dispatch = dispatch_in(tx, episode_id, worker, epoch, now, lease_ms)?;
    tx.execute("INSERT INTO placement_cursor VALUES(1,?) ON CONFLICT(id) DO UPDATE SET last_worker=excluded.last_worker",[id]).map_err(db_error)?;
    Ok(Some(dispatch))
}

fn worker_snapshots_in(db: &Connection) -> Result<Vec<Value>> {
    let rows: Vec<(String, Option<String>, u64)> = db
        .prepare("SELECT registration,heartbeat,seen_at_ms FROM workers ORDER BY worker_id")
        .map_err(db_error)?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
        .map_err(db_error)?
        .collect::<std::result::Result<_, _>>()
        .map_err(db_error)?;
    rows.into_iter().map(|(raw, hb, seen)| {
        let registration = decode(raw)?;
        let heartbeat = hb.map(decode).transpose()?;
        let draining = heartbeat.as_ref().is_some_and(|h| h["draining"] == true);
        let worker_id = string(&registration, "worker_id")?;
        let mut query = db.prepare(
            "SELECT payload FROM dispatches WHERE worker_id=? AND released_at_ms IS NULL"
        ).map_err(db_error)?;
        let reservations = query.query_map([worker_id], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|row| decode(row.map_err(db_error)?))
            .collect::<Result<Vec<_>>>()?;
        let mut known: Vec<Value> = reservations.iter().map(|d| d["lease"]["lease_id"].clone()).collect();
        // Old heartbeats may still name a just-released lease. Validate only
        // those IDs through the index; never deserialize all historical plans
        // (including their private material) on every scheduling tick.
        if let Some(active) = heartbeat.as_ref().and_then(|h| h["active_leases"].as_array()) {
            for lease in active {
                if known.contains(lease) { continue; }
                let exists: bool = db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM dispatches WHERE worker_id=? AND json_extract(payload,'$.lease.lease_id')=?)",
                    params![worker_id, lease.as_str().ok_or_else(|| ControlError::new("CORRUPT_HEARTBEAT"))?],
                    |r| r.get(0)
                ).map_err(db_error)?;
                if exists { known.push(lease.clone()); }
            }
        }
        Ok(json!({"registration":registration,"heartbeat":heartbeat,"seen_at_ms":seen,
            "draining":draining,"reservations":reservations,"known_leases":known}))
    }).collect()
}

#[cfg(test)]
mod monitoring_tests {
    use super::*;
    use crate::domain::ports::EpisodeRepository;
    #[test]
    fn result_pages_keep_global_cursors_and_run_scope_after_reopen() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("pages.db");
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        for id in ["a", "b"] {
            repository.db.execute("INSERT INTO runs(run_id,spec) VALUES(?,'{}')", [id]).unwrap();
            repository.db.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state) VALUES(?1,?1,?1,'{}','{}','completed')", [id]).unwrap();
        }
        for id in ["a", "b", "a", "b", "a"] {
            repository.db.execute("INSERT INTO notifications(episode_id,payload) VALUES(?1,json_object('episode_id',?1))", [id]).unwrap();
        }
        // An existing database acquires the access path at normal startup.
        repository.db.execute_batch("DROP INDEX notification_episode_sequence").unwrap();
        drop(repository);
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        let first = repository.result_events(&json!({"run_id":"a","limit":2})).unwrap();
        assert_eq!(first.iter().map(|v| v["sequence"].as_u64().unwrap()).collect::<Vec<_>>(), vec![1,3]);
        let next = repository.result_events(&json!({"run_id":"a","after_sequence":3,"limit":2})).unwrap();
        assert_eq!(next.len(), 1);
        assert_eq!(next[0]["sequence"], 5);
        assert!(repository.result_events(&json!({"run_id":"a","episode_id":"b","limit":2})).unwrap().is_empty());
    }

    #[test]
    fn accepted_result_does_not_release_cleanup_reservation_in_metrics() {
        let temp = tempfile::tempdir().unwrap();
        let repository =
            SqliteEpisodeRepository::open(&temp.path().join("metrics.db"), 10).unwrap();
        repository.db.execute("INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload) VALUES('episode',1,'worker','{}')", []).unwrap();
        let metrics = repository.scheduling_metrics().unwrap();
        assert_eq!(metrics.reserved_attempts, 1);
        assert_eq!(metrics.pending_cleanup, 0);
        repository
            .db
            .execute(
                "INSERT INTO attempts(episode_id,attempt_id,result) VALUES('episode',1,'{}')",
                [],
            )
            .unwrap();
        let metrics = repository.scheduling_metrics().unwrap();
        assert_eq!(metrics.reserved_attempts, 1);
        assert_eq!(metrics.pending_cleanup, 1);
        repository
            .db
            .execute("UPDATE dispatches SET released_at_ms=100", [])
            .unwrap();
        let metrics = repository.scheduling_metrics().unwrap();
        assert_eq!(metrics.reserved_attempts, 0);
        assert_eq!(metrics.pending_cleanup, 0);
    }
}
