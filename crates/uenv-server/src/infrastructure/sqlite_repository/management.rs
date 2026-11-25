//! Management metadata shares the Server transaction boundary, never its own episode counters.
use super::*;
use crate::domain::run_management::RunManagementRepository;

pub(super) fn model_credential_workers(
    db: &Connection,
    run_id: &str,
) -> Result<Option<Vec<String>>> {
    let workers: Option<Option<String>> = db
        .query_row(
            "SELECT json_extract(registration,'$.model_credential_worker_ids') FROM managed_records WHERE kind='run' AND id=?",
            [run_id],
            |row| row.get(0),
        )
        .optional()
        .map_err(db_error)?;
    workers
        .flatten()
        .map(|workers| {
            serde_json::from_str(&workers)
                .map_err(|_| ControlError::new("INVALID_MODEL_CREDENTIAL_WORKERS"))
        })
        .transpose()
}

pub(super) fn model_credential_worker_allowed(workers: Option<&[String]>, worker: &Value) -> bool {
    workers.is_none_or(|workers| {
        worker["worker_id"]
            .as_str()
            .is_some_and(|id| workers.iter().any(|worker| worker == id))
    })
}

const LEASE_MS: u64 = 300_000;

pub(super) fn initialize(db: &Connection) -> Result<()> {
    db.execute_batch("CREATE TABLE IF NOT EXISTS managed_records(
      kind TEXT NOT NULL CHECK(kind IN ('run','training')), id TEXT NOT NULL,
      registration TEXT NOT NULL, managed INTEGER NOT NULL DEFAULT 1,
      created_at_ms INTEGER, stop_requested INTEGER NOT NULL DEFAULT 0,
      owner TEXT, epoch INTEGER NOT NULL DEFAULT 0, expires_at_ms INTEGER NOT NULL DEFAULT 0,
      sequence INTEGER NOT NULL DEFAULT 0, observation TEXT, observed_at_ms INTEGER,
      PRIMARY KEY(kind,id));
      CREATE INDEX IF NOT EXISTS managed_created ON managed_records(created_at_ms,id);
      CREATE INDEX IF NOT EXISTS managed_workspace ON managed_records(json_extract(registration,'$.workspace_id'),created_at_ms,id);
      CREATE INDEX IF NOT EXISTS managed_parent ON managed_records(json_extract(registration,'$.training_id')) WHERE kind='run';")
        .map_err(db_error)?;
    db.execute_batch("CREATE TABLE IF NOT EXISTS training_attempts(training_id TEXT NOT NULL,attempt_id TEXT NOT NULL,request TEXT NOT NULL,created_at_ms INTEGER NOT NULL,observation TEXT,PRIMARY KEY(training_id,attempt_id));").map_err(db_error)?;
    let ids: Vec<String> = db
        .prepare(
            "SELECT run_id FROM runs WHERE NOT EXISTS(
        SELECT 1 FROM managed_records WHERE kind='run' AND id=run_id)",
        )
        .map_err(db_error)?
        .query_map([], |r| r.get(0))
        .map_err(db_error)?
        .collect::<std::result::Result<_, _>>()
        .map_err(db_error)?;
    let tx = db.unchecked_transaction().map_err(db_error)?;
    for id in ids {
        index_run(&tx, &id, None)?;
    }
    tx.commit().map_err(db_error)
}

fn saved(db: &Connection, kind: &str, id: &str) -> Result<Value> {
    let row: Option<(String, Option<u64>, bool, Option<String>, Option<u64>)> = db
        .query_row(
            "SELECT registration,created_at_ms,stop_requested,observation,observed_at_ms
         FROM managed_records WHERE kind=? AND id=?",
            params![kind, id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .optional()
        .map_err(db_error)?;
    let (registration, created, stop, observation, observed) =
        row.ok_or_else(|| ControlError::new("MANAGED_RECORD_NOT_FOUND"))?;
    let mut value = json!({"target":{"kind":kind,"id":id},"stop_requested":stop});
    value[kind] = decode(registration)?;
    if let Some(v) = created {
        value["created_at_ms"] = json!(v);
    }
    if let Some(v) = observation {
        value["observation"] = decode(v)?;
    }
    if let Some(v) = observed {
        value["observed_at_ms"] = json!(v);
    }
    if kind == "training" {
        let rows:Vec<(String,u64,Option<String>)>=db.prepare("SELECT request,created_at_ms,observation FROM training_attempts WHERE training_id=? ORDER BY rowid").map_err(db_error)?.query_map([id],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
        if !rows.is_empty() {
            let mut attempts = Vec::new();
            for (request, created, observation) in rows {
                let request = decode(request)?;
                value["current_attempt_id"] = request["attempt_id"].clone();
                let mut item = json!({"request":request,"created_at_ms":created});
                if let Some(raw) = observation {
                    item["observation"] = decode(raw)?;
                }
                attempts.push(item);
            }
            value["attempts"] = json!(attempts);
        }
    }
    Ok(value)
}

pub(super) fn index_run(db: &Connection, id: &str, now: Option<u64>) -> Result<()> {
    let spec = decode(
        db.query_row("SELECT spec FROM runs WHERE run_id=?", [id], |r| r.get(0))
            .map_err(db_error)?,
    )?;
    // Legacy corrupt/minimal test fixtures are not promoted to invented valid metadata.
    if spec.get("dataset_package").is_none() || spec.get("purpose").is_none() {
        return Ok(());
    }
    let datasets: Vec<Value> = db
        .prepare(
            "SELECT DISTINCT json_extract(request,'$.task.dataset')
        FROM episodes WHERE run_id=? ORDER BY 1",
        )
        .map_err(db_error)?
        .query_map([id], |r| r.get::<_, String>(0))
        .map_err(db_error)?
        .map(|r| decode(r.map_err(db_error)?))
        .collect::<Result<_>>()?;
    let count: u64 = db
        .query_row("SELECT count(*) FROM episodes WHERE run_id=?", [id], |r| {
            r.get(0)
        })
        .map_err(db_error)?;
    let registration = json!({"run_id":id,"name":"","purpose":spec["purpose"],
        "dataset_package":spec["dataset_package"],"datasets":datasets,"planned_episodes":count});
    db.execute(
        "INSERT INTO managed_records(kind,id,registration,managed,created_at_ms)
        VALUES('run',?,?,0,?) ON CONFLICT(kind,id) DO UPDATE SET registration=excluded.registration
        WHERE managed_records.managed=0",
        params![id, encode(&registration)?, now],
    )
    .map_err(db_error)?;
    Ok(())
}

pub(super) fn validate_submission(db: &Connection, batch: &Value) -> Result<()> {
    let run = &batch["run_spec"];
    let metadata: Option<String> = db
        .query_row(
            "SELECT registration FROM managed_records
        WHERE kind='run' AND id=? AND managed=1",
            [string(run, "run_id")?],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    if let Some(metadata) = metadata {
        let metadata = decode(metadata)?;
        if metadata["purpose"] != run["purpose"]
            || metadata["dataset_package"] != run["dataset_package"]
        {
            return Err(ControlError::new("MANAGED_RUN_CONFIG_CONFLICT"));
        }
        for episode in uenv_contracts::array(batch, "episodes")? {
            if !uenv_contracts::array(&metadata, "datasets")?.contains(&episode["task"]["dataset"])
            {
                return Err(ControlError::new("MANAGED_DATASET_CONFLICT"));
            }
        }
        if let Some(parent) = metadata.get("training_id").and_then(Value::as_str) {
            let training = saved(db, "training", parent)?;
            if training["current_attempt_id"] != metadata["training_attempt_id"] {
                return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
            }
            if training["stop_requested"] == true {
                return Err(ControlError::new("TRAINING_STOP_REQUESTED"));
            }
        }
        let stop: bool = db
            .query_row(
                "SELECT stop_requested FROM managed_records WHERE kind='run' AND id=?",
                [string(run, "run_id")?],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if stop {
            return Err(ControlError::new("RUN_CANCELLED"));
        }
        let accepted: u64 = db
            .query_row(
                "SELECT count(*) FROM episodes WHERE run_id=?",
                [string(run, "run_id")?],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        let mut new = 0;
        for episode in uenv_contracts::array(batch, "episodes")? {
            let exists: bool = db
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM episodes WHERE episode_id=?)",
                    [string(episode, "episode_id")?],
                    |r| r.get(0),
                )
                .map_err(db_error)?;
            if !exists {
                new += 1;
            }
        }
        if accepted + new > u64_field(&metadata, "planned_episodes")? {
            return Err(ControlError::new("MANAGED_SAMPLE_COUNT_EXCEEDED"));
        }
    }
    Ok(())
}

impl RunManagementRepository for SqliteEpisodeRepository {
    fn register_managed(&mut self, kind: &str, registration: &Value, now: u64) -> Result<Value> {
        let id = string(
            registration,
            if kind == "run" {
                "run_id"
            } else {
                "training_id"
            },
        )?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let previous: Option<(String, bool)> = tx
            .query_row(
                "SELECT registration,managed FROM managed_records WHERE kind=? AND id=?",
                params![kind, id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        // Ownership is immutable even when promoting an unowned legacy run.
        if let Some((old, _)) = &previous {
            let old = decode(old.clone())?;
            if old["workspace_id"] != registration["workspace_id"]
                || old["submitted_by"] != registration["submitted_by"]
            {
                return Err(ControlError::new("MANAGEMENT_OWNERSHIP_CONFLICT"));
            }
        }
        if let Some((previous, true)) = &previous {
            let previous = decode(previous.clone())?;
            let mut comparable = registration.clone();
            // Before framework selection existed, this registration endpoint
            // was owned by the fixed VeRL launcher. Preserve its saved record
            // and fingerprint on retries from the upgraded launcher.
            if kind == "training"
                && previous.get("framework").is_none()
                && comparable["framework"] == "verl"
            {
                comparable.as_object_mut().unwrap().remove("framework");
            }
            if previous != comparable {
                return Err(ControlError::new("MANAGEMENT_IDEMPOTENCY_CONFLICT"));
            }
        } else {
            if let Some(space) = registration["workspace_id"].as_str() {
                let snapshot = quota::usage(&tx, space)?;
                if kind == "run"
                    && u64_field(&snapshot, "pending_runs")?
                        >= u64_field(&snapshot["policy"], "max_pending_runs")?
                {
                    return Err(ControlError::retryable("WORKSPACE_PENDING_QUOTA"));
                }
            }
            if kind == "run" {
                if let Some(parent) = registration.get("training_id").and_then(Value::as_str) {
                    let training = saved(&tx, "training", parent)?;
                    if registration["workspace_id"] != training["training"]["workspace_id"]
                        || registration["purpose"] != "training"
                        || registration["dataset_package"]
                            != training["training"]["dataset_package"]
                    {
                        return Err(ControlError::new("TRAINING_ASSOCIATION_CONFLICT"));
                    }
                    if uenv_contracts::array(registration, "datasets")?
                        .iter()
                        .any(|d| {
                            !training["training"]["datasets"]
                                .as_array()
                                .is_some_and(|items| items.contains(d))
                        })
                    {
                        return Err(ControlError::new("TRAINING_DATASET_CONFLICT"));
                    }
                    if training["current_attempt_id"] != registration["training_attempt_id"] {
                        return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
                    }
                    if training["stop_requested"] == true {
                        return Err(ControlError::new("TRAINING_STOP_REQUESTED"));
                    }
                }
                // A legacy run can be linked only after checking its stored immutable config and all datasets.
                if let Some((old, _)) = &previous {
                    let old = decode(old.clone())?;
                    if old["purpose"] != registration["purpose"]
                        || old["dataset_package"] != registration["dataset_package"]
                        || old["planned_episodes"].as_u64().unwrap_or(0)
                            > u64_field(registration, "planned_episodes")?
                        || uenv_contracts::array(&old, "datasets")?.iter().any(|d| {
                            !registration["datasets"]
                                .as_array()
                                .is_some_and(|items| items.contains(d))
                        })
                    {
                        return Err(ControlError::new("MANAGED_RUN_CONFIG_CONFLICT"));
                    }
                }
            }
            let created = if kind == "training" {
                registration["submitted_at_ms"].as_u64()
            } else {
                Some(now)
            };
            tx.execute(
                "INSERT INTO managed_records(kind,id,registration,created_at_ms) VALUES(?,?,?,?)
                ON CONFLICT(kind,id) DO UPDATE SET registration=excluded.registration,managed=1",
                params![kind, id, encode(registration)?, created],
            )
            .map_err(db_error)?;
        }
        let result = saved(&tx, kind, id)?;
        tx.commit().map_err(db_error)?;
        Ok(result)
    }
    fn managed_record(&self, target: &Value) -> Result<Value> {
        saved(&self.db, string(target, "kind")?, string(target, "id")?)
    }
    fn stop_managed(&mut self, target: &Value, now: u64) -> Result<Value> {
        let kind = string(target, "kind")?;
        let id = string(target, "id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let record = saved(&tx, kind, id)?;
        if let Some(attempt) = target.get("expected_training_attempt_id") {
            if kind != "training" || record["current_attempt_id"] != *attempt {
                return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
            }
        }
        tx.execute(
            "UPDATE managed_records SET stop_requested=1 WHERE kind=? AND id=?",
            params![kind, id],
        )
        .map_err(db_error)?;
        if kind == "training" && record["training"]["execution"] == "local" {
            cancel_training_sampling(&tx, id, now)?;
        }
        let result = saved(&tx, kind, id)?;
        tx.commit().map_err(db_error)?;
        Ok(result)
    }
    fn claim_management(&mut self, request: &Value, now: u64) -> Result<Value> {
        let kind = string(&request["target"], "kind")?;
        let id = string(&request["target"], "id")?;
        let owner = string(request, "owner")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        if kind == "training"
            && saved(&tx, kind, id)?["current_attempt_id"] != request["training_attempt_id"]
        {
            return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
        }
        let prior: Option<(Option<String>, u64, u64)> = tx
            .query_row(
                "SELECT owner,epoch,expires_at_ms FROM managed_records WHERE kind=? AND id=?",
                params![kind, id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()
            .map_err(db_error)?;
        let (old, epoch, until) =
            prior.ok_or_else(|| ControlError::new("MANAGED_RECORD_NOT_FOUND"))?;
        if old.as_deref() != Some(owner) && until > now {
            return Err(ControlError::retryable("MANAGEMENT_BUSY"));
        }
        let same = old.as_deref() == Some(owner) && until > now;
        let epoch = if same { epoch } else { epoch + 1 };
        tx.execute("UPDATE managed_records SET owner=?,epoch=?,expires_at_ms=?,sequence=CASE WHEN ? THEN sequence ELSE 0 END WHERE kind=? AND id=?",
            params![owner,epoch,now+LEASE_MS,same,kind,id]).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(
            json!({"target":request["target"],"owner":owner,"epoch":epoch,"expires_at_ms":now+LEASE_MS}),
        )
    }
    fn observe_management(&mut self, observation: &Value, now: u64) -> Result<Value> {
        let lease = &observation["lease"];
        let target = &lease["target"];
        let kind = string(target, "kind")?;
        let id = string(target, "id")?;
        let local =
            kind == "training" && saved(&self.db, kind, id)?["training"]["execution"] == "local";
        if (kind == "training" && observation["source"] != if local { "bridge" } else { "ray" })
            || (kind == "run" && observation["source"] != "bridge")
        {
            return Err(ControlError::new("OBSERVATION_SOURCE_CONFLICT"));
        }
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let current = saved(&tx, kind, id)?;
        if kind == "training" && current["current_attempt_id"] != observation["training_attempt_id"]
        {
            return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
        }
        let mut merged = observation.clone();
        // A failed read preserves confirmed state/metrics, but carries the new read error.
        for key in [
            "state",
            "metrics",
            "started_at_ms",
            "finished_at_ms",
            "outputs_complete",
            "sampling_cancelled",
        ] {
            if merged.get(key).is_none() {
                if let Some(value) = current["observation"].get(key) {
                    merged[key] = value.clone();
                }
            }
        }
        let old = current["observation"]["state"].as_str().unwrap_or("");
        if let (Some(old_step), Some(new_step)) = (
            current["observation"]["metrics"]["step"].as_u64(),
            merged["metrics"]["step"].as_u64(),
        ) {
            if new_step < old_step {
                return Err(ControlError::new("TRAINING_METRICS_REGRESSION"));
            }
        }
        if ["completed", "failed", "cancelled"].contains(&old)
            && merged["state"].as_str().is_some_and(|new| new != old)
        {
            return Err(ControlError::new("TRAINING_TERMINAL_CONFLICT"));
        }
        let changed = tx
            .execute(
                "UPDATE managed_records SET observation=?,observed_at_ms=?,sequence=?
            WHERE kind=? AND id=? AND owner=? AND epoch=? AND expires_at_ms>? AND sequence<?",
                params![
                    encode(&merged)?,
                    now,
                    u64_field(observation, "sequence")?,
                    kind,
                    id,
                    string(lease, "owner")?,
                    u64_field(lease, "epoch")?,
                    now,
                    u64_field(observation, "sequence")?
                ],
            )
            .map_err(db_error)?;
        if changed != 1 {
            return Err(ControlError::new("STALE_MANAGEMENT_OBSERVATION"));
        }
        if let Some(attempt) = observation["training_attempt_id"].as_str() {
            tx.execute(
                "UPDATE training_attempts SET observation=? WHERE training_id=? AND attempt_id=?",
                params![encode(&merged)?, id, attempt],
            )
            .map_err(db_error)?;
        }
        let result = saved(&tx, kind, id)?;
        tx.commit().map_err(db_error)?;
        Ok(result)
    }
    fn workspace_quota(&mut self, request: &Value) -> Result<Value> {
        let space = string(request, "workspace_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        if let Some(policy) = request.get("policy") {
            tx.execute("INSERT INTO workspace_quotas VALUES(?,?) ON CONFLICT(workspace_id) DO UPDATE SET policy=excluded.policy",params![space,encode(policy)?]).map_err(db_error)?;
        }
        let mut snapshot = quota::usage(&tx, space)?;
        snapshot["result_charged_bytes"] = json!(super::result_storage::charged(&tx, space)?);
        tx.commit().map_err(db_error)?;
        Ok(snapshot)
    }
    fn begin_training_attempt(&mut self, request: &Value, now: u64) -> Result<Value> {
        let id = string(request, "training_id")?;
        let attempt = string(request, "attempt_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let current = saved(&tx, "training", id)?;
        if current["training"]["execution"] != "local"
            || current["training"]["fingerprint"] != request["fingerprint"]
        {
            return Err(ControlError::new("TRAINING_RECOVERY_CONFIG_CONFLICT"));
        }
        let prior: Option<String> = tx
            .query_row(
                "SELECT request FROM training_attempts WHERE training_id=? AND attempt_id=?",
                params![id, attempt],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(prior) = prior {
            if decode(prior)? != *request {
                return Err(ControlError::new("TRAINING_ATTEMPT_CONFLICT"));
            }
            return Ok(current);
        }
        if current["current_attempt_id"] != request["previous_attempt_id"] {
            return Err(ControlError::new("STALE_TRAINING_ATTEMPT"));
        }
        if current.get("current_attempt_id").is_some() {
            if !["completed", "failed", "cancelled"]
                .contains(&current["observation"]["state"].as_str().unwrap_or(""))
            {
                return Err(ControlError::new(
                    "PREVIOUS_TRAINER_TERMINATION_UNCONFIRMED",
                ));
            }
            if request.get("checkpoint_path").is_none() || request.get("checkpoint_step").is_none()
            {
                return Err(ControlError::new("RECOVERY_CHECKPOINT_REQUIRED"));
            }
        } else if request.get("checkpoint_path").is_some()
            || request.get("checkpoint_step").is_some()
        {
            return Err(ControlError::new("UNEXPECTED_INITIAL_CHECKPOINT"));
        }
        cancel_training_sampling(&tx, id, now)?;
        tx.execute("INSERT INTO training_attempts(training_id,attempt_id,request,created_at_ms) VALUES(?,?,?,?)",params![id,attempt,encode(request)?,now]).map_err(db_error)?;
        tx.execute("UPDATE managed_records SET stop_requested=0,owner=NULL,epoch=epoch+1,expires_at_ms=0,sequence=0,observation=NULL,observed_at_ms=NULL WHERE kind='training' AND id=?",[id]).map_err(db_error)?;
        let result = saved(&tx, "training", id)?;
        tx.commit().map_err(db_error)?;
        Ok(result)
    }
    fn run_catalog(&self, query: &Value, now: u64) -> Result<Value> {
        catalog(&self.db, query, now)
    }
}

// The same SQL relation supplies filtering/count/page. Only the selected page is decoded.
const CATALOG: &str = "
 WITH counts AS (
 SELECT run_id, count(*) accepted,
 sum(state IN ('completed','failed','cancelled','timeout')) ended,
 sum(state='dispatched') dispatched, sum(state='queued') queued,
 sum(state='pause_requested') pausing, sum(state='paused') paused, sum(state='resuming') resuming,
 sum(state='cancel_requested') cancelling, sum(state='failed') failed,
 sum(state='timeout') timeout, sum(state='cancelled') cancelled,
 sum(json_extract(result,'$.score.status')='ok') scored,
 sum(json_extract(result,'$.score.status')='ok' AND json_type(result,'$.score.success') IN ('true','false')) judged,
 sum(json_extract(result,'$.score.status')='ok' AND json_extract(result,'$.score.success')=1) passed,
 sum(json_extract(result,'$.score.status') IS NOT NULL AND json_extract(result,'$.score.status')!='ok') score_errors,
 sum(json_type(result,'$.trajectory_ref')='object') trajectories,
 avg(CASE WHEN json_extract(result,'$.score.status')='ok' THEN json_extract(result,'$.score.reward') END) mean_reward
 FROM episodes GROUP BY run_id),
 catalog AS (
 SELECT m.kind,m.id,m.registration,m.created_at_ms,
 CASE WHEN m.kind='training' THEN 'training' ELSE json_extract(m.registration,'$.purpose') END purpose,
 CASE WHEN m.kind='training' THEN
   CASE WHEN m.stop_requested=1 AND coalesce(json_extract(m.observation,'$.state'),'unknown') NOT IN ('completed','failed','cancelled')
     THEN 'cancel_requested' ELSE coalesce(json_extract(m.observation,'$.state'),'unknown') END
 ELSE CASE WHEN coalesce(c.cancelling,0)>0 THEN 'cancel_requested'
   WHEN coalesce(c.pausing,0)>0 THEN 'pause_requested'
   WHEN coalesce(c.dispatched,0)>0 THEN 'dispatched' WHEN coalesce(c.resuming,0)>0 THEN 'resuming'
   WHEN coalesce(c.queued,0)>0 THEN 'queued' WHEN coalesce(c.paused,0)>0 THEN 'paused'
   WHEN m.stop_requested=1 AND NOT (
     coalesce(c.accepted,0)>0 AND coalesce(c.accepted,0)>=json_extract(m.registration,'$.planned_episodes')
     AND coalesce(c.ended,0)=coalesce(c.accepted,0)) THEN 'cancelled'
   WHEN coalesce(c.accepted,0)<json_extract(m.registration,'$.planned_episodes') THEN 'preparing'
   WHEN coalesce(c.failed,0)>0 THEN 'failed' WHEN coalesce(c.timeout,0)>0 THEN 'timeout'
   WHEN coalesce(c.cancelled,0)>0 THEN 'cancelled' WHEN coalesce(c.accepted,0)>0 THEN 'completed' ELSE 'preparing' END END state,
 coalesce(c.accepted,0) accepted,coalesce(c.ended,0) ended,
 coalesce(c.scored,0) scored,coalesce(c.judged,0) judged,coalesce(c.passed,0) passed,
 coalesce(c.score_errors,0) score_errors,coalesce(c.trajectories,0) trajectories,c.mean_reward
 FROM managed_records m LEFT JOIN counts c ON m.kind='run' AND c.run_id=m.id),
 filtered AS (SELECT * FROM catalog WHERE
 (?1='' OR purpose=?1) AND (?2='' OR state=?2)
 AND (?5='' OR json_extract(registration,'$.workspace_id')=?5)
 AND (?3='' OR instr(lower(id||' '||json_extract(registration,'$.name')||' '||coalesce(json_extract(registration,'$.datasets'),'[]')),lower(?3))>0)
 AND ((?4='' AND (kind='training' OR json_extract(registration,'$.training_id') IS NULL))
   OR (?4!='' AND kind='run' AND json_extract(registration,'$.training_id')=?4)))
 ";

fn catalog(db: &Connection, query: &Value, now: u64) -> Result<Value> {
    let field = |key| query[key].as_str().unwrap_or("");
    let tx = db.unchecked_transaction().map_err(db_error)?;
    let values = params![
        field("purpose"),
        field("state"),
        field("search"),
        field("training_id"),
        field("workspace_id")
    ];
    // Most list reads have no state filter: paginate metadata before touching Episode
    // rows. The run_episode_state index then limits aggregation to this page.
    let eligible = "WITH eligible AS (SELECT * FROM managed_records WHERE
      (?5='' OR json_extract(registration,'$.workspace_id')=?5) AND
      (?1='' OR CASE WHEN kind='training' THEN 'training' ELSE json_extract(registration,'$.purpose') END=?1)
      AND (?3='' OR instr(lower(id||' '||json_extract(registration,'$.name')||' '||coalesce(json_extract(registration,'$.datasets'),'[]')),lower(?3))>0)
      AND ((?4='' AND (kind='training' OR json_extract(registration,'$.training_id') IS NULL))
        OR (?4!='' AND kind='run' AND json_extract(registration,'$.training_id')=?4)))";
    let unfiltered_state = field("state").is_empty();
    let total_sql = if unfiltered_state {
        format!("{eligible} SELECT count(*) FROM eligible")
    } else {
        format!("{CATALOG} SELECT count(*) FROM filtered")
    };
    let total: u64 = tx
        .query_row(&total_sql, values, |r| r.get(0))
        .map_err(db_error)?;
    let order = match field("sort") {
        "name" => "lower(json_extract(registration,'$.name')),kind,id",
        "oldest" => "created_at_ms IS NULL,created_at_ms ASC,kind,id",
        _ => "created_at_ms IS NULL,created_at_ms DESC,kind,id",
    };
    let limit = u64_field(query, "limit")?;
    let offset = u64_field(query, "offset")?;
    let source = if unfiltered_state {
        format!("{eligible}, selected AS (SELECT * FROM eligible ORDER BY {order} LIMIT ?6 OFFSET ?7), {}",
          CATALOG.trim().strip_prefix("WITH ").unwrap()
            .replace("FROM episodes GROUP BY run_id", "FROM episodes WHERE run_id IN (SELECT id FROM selected WHERE kind='run') GROUP BY run_id")
            .replace("FROM managed_records m", "FROM selected m"))
    } else {
        CATALOG.to_owned()
    };
    let pagination = if unfiltered_state {
        ""
    } else {
        "LIMIT ?6 OFFSET ?7"
    };
    let mut stmt=tx.prepare(&format!("{source} SELECT kind,id,purpose,state,accepted,ended,scored,judged,passed,score_errors,trajectories,mean_reward
        FROM filtered ORDER BY {order} {pagination}")).map_err(db_error)?;
    let rows = stmt
        .query_map(
            params![
                field("purpose"),
                field("state"),
                field("search"),
                field("training_id"),
                field("workspace_id"),
                limit,
                offset
            ],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, u64>(4)?,
                    r.get::<_, u64>(5)?,
                    r.get::<_, u64>(6)?,
                    r.get::<_, u64>(7)?,
                    r.get::<_, u64>(8)?,
                    r.get::<_, u64>(9)?,
                    r.get::<_, u64>(10)?,
                    r.get::<_, Option<f64>>(11)?,
                ))
            },
        )
        .map_err(db_error)?;
    let mut items = Vec::new();
    for row in rows {
        let (
            kind,
            id,
            purpose,
            state,
            accepted,
            ended,
            scored,
            judged,
            passed,
            errors,
            trajectories,
            mean,
        ) = row.map_err(db_error)?;
        let record = saved(&tx, &kind, &id)?;
        let sampling: u64 = if kind == "training" {
            tx.query_row("SELECT count(*) FROM managed_records WHERE kind='run' AND json_extract(registration,'$.training_id')=?", [&id],|r|r.get(0)).map_err(db_error)?
        } else {
            0
        };
        let mut results = json!({"scored":scored,"judged":judged,"passed":passed,"score_errors":errors,"trajectories":trajectories});
        if let Some(mean) = mean {
            results["mean_reward"] = json!(mean);
        }
        let stale = record["observation"].get("error").is_some()
            || (kind == "training"
                && record["observed_at_ms"]
                    .as_u64()
                    .is_none_or(|seen| now.saturating_sub(seen) > 60_000)
                && !["completed", "failed", "cancelled"]
                    .contains(&record["observation"]["state"].as_str().unwrap_or("")));
        let terminal = ["completed", "failed", "cancelled", "timeout"].contains(&state.as_str());
        // Stop is an intention, not a new execution stage.
        let phase = if terminal {
            "ended"
        } else if state == "cancel_requested" {
            if kind == "run" {
                "dispatched"
            } else {
                record["observation"]["state"]
                    .as_str()
                    .filter(|s| ["preparing", "queued", "running"].contains(s))
                    .unwrap_or("unknown")
            }
        } else {
            state.as_str()
        };
        let mut item = json!({"record":record,"purpose":purpose,"state":state,"phase":phase,"accepted":accepted,"ended":ended,
            "results":results,"sampling_runs":sampling,"stale":stale});
        if terminal {
            item["termination_reason"] = json!(state);
        }
        items.push(item);
    }
    drop(stmt);
    tx.commit().map_err(db_error)?;
    let mut result = json!({"items":items,"total":total});
    if !field("workspace_id").is_empty() {
        result["workspace_id"] = json!(field("workspace_id"));
    }
    if offset.saturating_add(limit) < total {
        result["next_offset"] = json!(offset + limit);
    }
    Ok(result)
}

fn cancel_training_sampling(tx: &rusqlite::Transaction<'_>, id: &str, now: u64) -> Result<()> {
    let runs:Vec<String>=tx.prepare("SELECT id FROM managed_records WHERE kind='run' AND json_extract(registration,'$.training_id')=?").map_err(db_error)?.query_map([id],|r|r.get(0)).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
    for run in runs {
        tx.execute(
            "UPDATE managed_records SET stop_requested=1 WHERE kind='run' AND id=?",
            [&run],
        )
        .map_err(db_error)?;
        tx.execute(
            "UPDATE runs SET cancellation_requested=1 WHERE run_id=?",
            [&run],
        )
        .map_err(db_error)?;
        let rows:Vec<(String,String,String)>=tx.prepare("SELECT episode_id,state,plan FROM episodes WHERE run_id=? AND state IN ('queued','dispatched','pause_requested','paused','resuming')").map_err(db_error)?.query_map([&run],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
        for (episode, state, plan) in rows {
            cancel_in_transaction(&tx, &episode, &state, plan, now)?;
        }
    }
    Ok(())
}
