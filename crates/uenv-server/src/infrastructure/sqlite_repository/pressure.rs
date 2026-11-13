//! Pressure policy uses the existing pause/resume/reservation transactions.
use super::*;
use crate::domain::placement_policy::PlacementStrategy;

pub(super) fn migrate(db: &Connection) -> Result<()> {
    db.execute_batch("CREATE TABLE IF NOT EXISTS worker_pressure_windows(worker_id TEXT PRIMARY KEY,instance TEXT NOT NULL,last_seen_ms INTEGER NOT NULL,normal_since_ms INTEGER);
      CREATE TABLE IF NOT EXISTS checkpoint_cost_observations(worker_id TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,generation INTEGER NOT NULL,phase TEXT NOT NULL,class TEXT NOT NULL,duration_us INTEGER NOT NULL,accepted_at_ms INTEGER NOT NULL,PRIMARY KEY(worker_id,episode_id,attempt_id,generation,phase));
      CREATE INDEX IF NOT EXISTS checkpoint_cost_class ON checkpoint_cost_observations(class,phase,accepted_at_ms DESC);
      CREATE TABLE IF NOT EXISTS episode_pressure_actions(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,worker_id TEXT NOT NULL,lease TEXT NOT NULL,requested_at_ms INTEGER NOT NULL,pause_timeout_at_ms INTEGER NOT NULL,boundary_timed_out INTEGER NOT NULL DEFAULT 0,resumed_attempt_id INTEGER,PRIMARY KEY(episode_id,attempt_id));
      CREATE TABLE IF NOT EXISTS pressure_diagnostics(worker_id TEXT PRIMARY KEY,observed_at_ms INTEGER NOT NULL,decision TEXT NOT NULL);") .map_err(db_error)
}
fn class(worker: &str, storage: &Value, plan: &Value) -> Result<String> {
    uenv_contracts::digest(
        &json!({"worker":worker,"storage":storage,"backend":plan["backend"],"format":2}),
    )
}
pub(super) fn heartbeat(
    tx: &rusqlite::Transaction<'_>,
    worker: &Value,
    hb: &Value,
    now: u64,
) -> Result<()> {
    let supported = worker["capabilities"]
        .as_array()
        .is_some_and(|caps| caps.iter().any(|c| c == "checkpoint_pressure.v1"));
    // Proto repeated fields decode to [] even when an older peer omitted them.
    if ["checkpoint_candidates", "checkpoint_cost_samples"]
        .iter()
        .any(|name| hb[*name].as_array().is_some_and(|items| !items.is_empty()))
    {
        if !supported || hb.get("resource_observation").is_none() {
            return Err(ControlError::new("WORKER_CHECKPOINT_EVIDENCE_UNNEGOTIATED"));
        }
    }
    if hb.get("resource_observation").is_none() {
        return Ok(());
    }
    let worker_id = string(worker, "worker_id")?;
    let fresh = hb["resource_observation"]["age_ms"]
        .as_u64()
        .is_some_and(|n| n <= 3000);
    let normal = fresh && hb["resource_observation"]["state"] == "normal";
    tx.execute("INSERT INTO worker_pressure_windows(worker_id,instance,last_seen_ms,normal_since_ms) VALUES(?,?,?,?) ON CONFLICT(worker_id) DO UPDATE SET normal_since_ms=CASE WHEN excluded.normal_since_ms IS NULL THEN NULL WHEN worker_pressure_windows.instance=excluded.instance AND excluded.last_seen_ms>=worker_pressure_windows.last_seen_ms AND excluded.last_seen_ms-worker_pressure_windows.last_seen_ms<=3000 THEN COALESCE(worker_pressure_windows.normal_since_ms,excluded.normal_since_ms) ELSE excluded.normal_since_ms END,instance=excluded.instance,last_seen_ms=excluded.last_seen_ms",params![worker_id,string(worker,"instance_id")?,now,normal.then_some(now)]).map_err(db_error)?;
    for candidate in hb["checkpoint_candidates"].as_array().into_iter().flatten() {
        let raw:Option<String>=tx.query_row("SELECT payload FROM dispatches WHERE worker_id=? AND episode_id=? AND attempt_id=? AND released_at_ms IS NULL",params![worker_id,string(candidate,"episode_id")?,u64_field(candidate,"attempt_id")?],|r|r.get(0)).optional().map_err(db_error)?;
        // An attempt may have completed between heartbeat creation and receipt.
        let Some(raw) = raw else {
            continue;
        };
        let dispatch = decode(raw)?;
        if dispatch["lease"] != candidate["lease"] {
            return Err(ControlError::new("STALE_CHECKPOINT_EVIDENCE"));
        }
    }
    for sample in hb["checkpoint_cost_samples"]
        .as_array()
        .into_iter()
        .flatten()
    {
        if sample["complete"] != true {
            continue;
        }
        let raw:Option<(String,String)>=tx.query_row("SELECT d.payload,a.result FROM dispatches d JOIN attempts a ON a.episode_id=d.episode_id AND a.attempt_id=d.attempt_id WHERE d.worker_id=? AND d.episode_id=? AND d.attempt_id=?",params![worker_id,string(sample,"episode_id")?,u64_field(sample,"attempt_id")?],|r|Ok((r.get(0)?,r.get(1)?))).optional().map_err(db_error)?;
        let Some((dispatch, result)) = raw else {
            continue;
        };
        let dispatch = decode(dispatch)?;
        let result = decode(result)?;
        if dispatch["lease"] != sample["lease"]
            || result["execution_status"] != "paused"
            || result["cleanup_status"] != "completed"
            || result["checkpoint"]["generation"] != sample["generation"]
        {
            continue;
        }
        let class = class(worker_id, &sample["storage_identity"], &dispatch["plan"])?;
        tx.execute("INSERT OR IGNORE INTO checkpoint_cost_observations(worker_id,episode_id,attempt_id,generation,phase,class,duration_us,accepted_at_ms) VALUES(?,?,?,?,?,?,?,?)",params![worker_id,string(sample,"episode_id")?,u64_field(sample,"attempt_id")?,u64_field(sample,"generation")?,string(sample,"phase")?,class,u64_field(sample,"duration_us")?,now]).map_err(db_error)?;
        tx.execute("DELETE FROM checkpoint_cost_observations WHERE class=? AND rowid NOT IN (SELECT rowid FROM checkpoint_cost_observations WHERE class=? ORDER BY accepted_at_ms DESC,rowid DESC LIMIT 1000)",params![class,class]).map_err(db_error)?;
    }
    Ok(())
}

pub(super) fn restore_in_progress(snapshot: &Value) -> bool {
    snapshot["reservations"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|dispatch| {
            dispatch["plan"].get("checkpoint_resume").is_some()
                && !snapshot["heartbeat"]["checkpoint_candidates"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .any(|candidate| {
                        candidate["lease"] == dispatch["lease"]
                            && matches!(
                                candidate["phase"].as_str(),
                                Some("execute" | "finalize" | "score")
                            )
                    })
        })
}
fn cost(tx: &rusqlite::Transaction<'_>, class: &str, phase: &str, now: u64) -> Result<Option<u64>> {
    let mut q=tx.prepare("SELECT duration_us FROM checkpoint_cost_observations WHERE class=? AND phase=? AND accepted_at_ms BETWEEN ? AND ? ORDER BY accepted_at_ms DESC,rowid DESC LIMIT 30").map_err(db_error)?;
    let mut values = q
        .query_map(
            params![class, phase, now.saturating_sub(7 * 86_400_000), now],
            |r| r.get::<_, u64>(0),
        )
        .map_err(db_error)?
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(db_error)?;
    if values.len() < 10 {
        return Ok(None);
    }
    values.sort_unstable();
    Ok(Some(if phase == "restore" {
        values[(values.len() * 95).div_ceil(100) - 1]
    } else {
        *values.last().unwrap()
    }))
}
fn bounds(
    tx: &rusqlite::Transaction<'_>,
    class: &str,
    candidate: &Value,
    now: u64,
) -> Result<Option<(u64, u64)>> {
    let (Some(save), Some(upload), Some(cleanup), Some(restore), Some(latest)) = (
        cost(tx, class, "save", now)?,
        cost(tx, class, "upload", now)?,
        cost(tx, class, "cleanup", now)?,
        cost(tx, class, "restore", now)?,
        candidate["save_us"].as_u64(),
    ) else {
        return Ok(None);
    };
    let save = (u128::from(save.max(latest)) * 2).max(1_000_000)
        + u128::from(upload) * 2
        + u128::from(cleanup) * 2;
    let restore = u128::from(restore).max(1_000_000);
    if save + restore > u128::from(i64::MAX as u64) {
        return Ok(None);
    }
    Ok(Some((save as u64, restore as u64)))
}

pub(super) fn tick(
    tx: &rusqlite::Transaction<'_>,
    files: &dyn uenv_common::ports::FileStore,
    schema: &ContractSchema,
    now: u64,
    epoch: u64,
    strategy: PlacementStrategy,
    ratio: f64,
    shadow: bool,
    capacity: usize,
) -> Result<()> {
    tx.execute("UPDATE episode_pressure_actions SET boundary_timed_out=1 WHERE pause_timeout_at_ms<=? AND resumed_attempt_id IS NULL AND EXISTS(SELECT 1 FROM episodes e WHERE e.episode_id=episode_pressure_actions.episode_id AND e.state='pause_requested')",[now]).map_err(db_error)?;
    let snapshots = worker_snapshots_in(tx)?;
    for snapshot in &snapshots {
        let worker = &snapshot["registration"];
        let hb = &snapshot["heartbeat"];
        let observation = &hb["resource_observation"];
        let id = string(worker, "worker_id")?;
        let age = now
            .checked_sub(u64_field(snapshot, "seen_at_ms")?)
            .and_then(|n| n.checked_add(observation["age_ms"].as_u64()?));
        if age.is_none_or(|n| n > 3000) || snapshot["draining"] == true || hb["draining"] == true {
            continue;
        }
        if observation["state"] == "critical" {
            let busy:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM episode_pressure_actions a JOIN episodes e ON e.episode_id=a.episode_id WHERE a.worker_id=? AND e.state IN ('pause_requested','paused','resuming') AND json_extract(e.plan,'$.attempt_id')=a.attempt_id)",[id],|r|r.get(0)).map_err(db_error)?;
            if busy || restore_in_progress(snapshot) {
                continue;
            }
            let mut candidates = Vec::new();
            let mut diagnostic = "no_eligible_boundary";
            for candidate in hb["checkpoint_candidates"].as_array().into_iter().flatten() {
                if candidate["eligible"] != true
                    || candidate["phase"] != "execute"
                    || candidate["checkpoint_age_ms"]
                        .as_u64()
                        .is_none_or(|n| n.saturating_add(age.unwrap_or(u64::MAX)) > 30_000)
                {
                    continue;
                }
                let Some(dispatch) = snapshot["reservations"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .find(|d| d["lease"] == candidate["lease"])
                else {
                    continue;
                };
                let plan = &dispatch["plan"];
                if uenv_common::validation::validate_checkpoint_execution(plan).is_err() {
                    continue;
                }
                let episode = string(plan, "episode_id")?;
                let state: String = tx
                    .query_row(
                        "SELECT state FROM episodes WHERE episode_id=?",
                        [episode],
                        |r| r.get(0),
                    )
                    .map_err(db_error)?;
                if state != "dispatched" {
                    continue;
                }
                let previous:Option<u64>=tx.query_row("SELECT MAX(requested_at_ms) FROM episode_pressure_actions WHERE episode_id=?",[episode],|r|r.get(0)).map_err(db_error)?;
                if previous
                    .is_some_and(|at| now.checked_sub(at).is_none_or(|elapsed| elapsed < 300_000))
                {
                    continue;
                }
                let class = class(id, &candidate["storage_identity"], plan)?;
                let Some((save, restore)) = bounds(tx, &class, candidate, now)? else {
                    diagnostic = "recovery_cost_unknown";
                    continue;
                };
                let remaining = u64_field(plan, "deadline_at_ms")?.saturating_sub(now);
                if u128::from(remaining) * 1000
                    <= 2 * (u128::from(save) + u128::from(restore)) + 30_000_000
                {
                    diagnostic = "deadline_insufficient";
                    continue;
                }
                let (Some(growth), Some(headroom), Some(memory)) = (
                    observation["growth_bytes_per_second"].as_u64(),
                    observation["available_bytes"].as_u64(),
                    candidate["memory_bytes"].as_u64(),
                ) else {
                    diagnostic = "memory_growth_unknown";
                    continue;
                };
                if memory == 0
                    || (growth > 0
                        && u128::from(headroom) * 1_000_000
                            <= u128::from(growth) * 2 * u128::from(save))
                {
                    diagnostic = "pressure_reaction_insufficient";
                    continue;
                }
                candidates.push((
                    memory,
                    save + restore,
                    u64_field(plan, "deadline_at_ms")?,
                    episode.to_owned(),
                    dispatch.clone(),
                    save,
                ));
            }
            candidates.sort_by(|a, b| {
                (u128::from(b.0) * u128::from(a.1))
                    .cmp(&(u128::from(a.0) * u128::from(b.1)))
                    .then(b.2.cmp(&a.2))
                    .then(a.3.cmp(&b.3))
            });
            if let Some((_, _, _, episode, dispatch, save)) = candidates.first() {
                pause_in(tx, episode)?;
                tx.execute("INSERT INTO episode_pressure_actions(episode_id,attempt_id,worker_id,lease,requested_at_ms,pause_timeout_at_ms) VALUES(?,?,?,?,?,?)",params![episode,u64_field(&dispatch["plan"],"attempt_id")?,id,encode(&dispatch["lease"])?,now,now.saturating_add((save.saturating_mul(2).div_ceil(1000)).max(5000))]).map_err(db_error)?;
                diagnostic = "pause_requested";
            }
            tx.execute("INSERT INTO pressure_diagnostics VALUES(?,?,?) ON CONFLICT(worker_id) DO UPDATE SET observed_at_ms=excluded.observed_at_ms,decision=excluded.decision",params![id,now,diagnostic]).map_err(db_error)?;
        } else if observation["state"] == "normal" && !restore_in_progress(snapshot) {
            let normal_since: Option<u64> = tx
                .query_row(
                    "SELECT normal_since_ms FROM worker_pressure_windows WHERE worker_id=?",
                    [id],
                    |r| r.get(0),
                )
                .optional()
                .map_err(db_error)?
                .flatten();
            if normal_since.is_none_or(|at| now.checked_sub(at).is_none_or(|n| n < 30_000)) {
                continue;
            }
            let paused:Option<(String,u64,String)>=tx.query_row("SELECT a.episode_id,a.attempt_id,e.checkpoint FROM episode_pressure_actions a JOIN episodes e ON e.episode_id=a.episode_id WHERE a.worker_id=? AND a.resumed_attempt_id IS NULL AND e.state='paused' AND json_extract(e.checkpoint,'$.attempt_id')=a.attempt_id ORDER BY a.requested_at_ms,a.episode_id LIMIT 1",[id],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).optional().map_err(db_error)?;
            if let Some((episode, attempt, raw)) = paused {
                let manifest = decode(raw)?;
                let state =
                    uenv_common::validation::read_checkpoint_state(files, &manifest["state_ref"])?;
                tx.execute_batch("SAVEPOINT pressure_resume")
                    .map_err(db_error)?;
                let outcome = (|| {
                    resume_in(tx, &episode, &state, schema, now, capacity)?;
                    let current = worker_snapshots_in(tx)?;
                    // First version restores on the evidence-owning Worker.
                    let candidates: Vec<_> = current
                        .into_iter()
                        .filter(|s| s["registration"]["worker_id"] == id)
                        .collect();
                    reserve_in(
                        tx,
                        &episode,
                        &candidates,
                        strategy,
                        true,
                        shadow,
                        ratio,
                        epoch,
                        now,
                        u64::MAX,
                    )
                })();
                match outcome {
                    Ok(Some(dispatch)) => {
                        tx.execute("UPDATE episode_pressure_actions SET resumed_attempt_id=? WHERE episode_id=? AND attempt_id=?",params![u64_field(&dispatch["plan"],"attempt_id")?,episode,attempt]).map_err(db_error)?;
                        tx.execute_batch("RELEASE pressure_resume")
                            .map_err(db_error)?;
                    }
                    Ok(None) | Err(_) => {
                        tx.execute_batch("ROLLBACK TO pressure_resume; RELEASE pressure_resume")
                            .map_err(db_error)?;
                    }
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn legacy_heartbeat_empty_wire_lists_do_not_require_new_capabilities() {
        let mut db = Connection::open_in_memory().unwrap();
        migrate(&db).unwrap();
        let tx = db.transaction().unwrap();
        let worker = json!({"worker_id":"old","capabilities":[]});
        let mut hb = json!({"checkpoint_candidates":[],"checkpoint_cost_samples":[]});
        heartbeat(&tx, &worker, &hb, 100).unwrap();
        hb["checkpoint_candidates"] = json!([{}]);
        assert_eq!(
            heartbeat(&tx, &worker, &hb, 100).unwrap_err().code,
            "WORKER_CHECKPOINT_EVIDENCE_UNNEGOTIATED"
        );
    }
    #[test]
    fn pressure_needs_cost_evidence_and_preserves_the_existing_pause_reservation() {
        let tmp = tempfile::tempdir().unwrap();
        let mut repo = SqliteEpisodeRepository::open(&tmp.path().join("server.db"), 10).unwrap();
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,"deadline_at_ms":1_000_000,"backend":{"implementation":{"id":"backends/process"}}});
        let lease = json!({"lease_id":"lease","worker_id":"w","epoch":1,"expires_at_ms":1_000_000});
        let worker = json!({"worker_id":"w","instance_id":"i","capacity":1,"capabilities":["checkpoint.v2","checkpoint_pressure.v1"]});
        let candidate = json!({"episode_id":"e","attempt_id":1,"lease":lease,"storage_identity":"store","phase":"execute","eligible":true,"reason":"safe","generation":1,"checkpoint_age_ms":1,"save_us":1000,"memory_bytes":1000000});
        let hb = json!({"active_leases":["lease"],"available_slots":0,"draining":false,"preparation_ready":true,
            "resource_observation":{"state":"critical","age_ms":0,"available_bytes":1000000,"growth_bytes_per_second":0},"checkpoint_candidates":[candidate]});
        repo.db
            .execute("INSERT INTO runs(run_id,spec) VALUES('r','{}')", [])
            .unwrap();
        repo.db.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state,worker_id,lease) VALUES('e','e','r','{}',?,'dispatched','w',?)",params![encode(&plan).unwrap(),encode(&lease).unwrap()]).unwrap();
        repo.db.execute("INSERT INTO workers(worker_id,registration,heartbeat,seen_at_ms) VALUES('w',?,?,1000)",params![encode(&worker).unwrap(),encode(&hb).unwrap()]).unwrap();
        repo.db.execute("INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload) VALUES('e',1,'w',?)",[encode(&json!({"plan":plan,"lease":lease})).unwrap()]).unwrap();
        let tx = repo.db.transaction().unwrap();
        let files = uenv_common::storage::LocalFileStore::open(&tmp.path().join("files")).unwrap();
        tick(
            &tx,
            &files,
            &ContractSchema::bundled(),
            1000,
            1,
            PlacementStrategy::LeastLoaded,
            0.15,
            true,
            10,
        )
        .unwrap();
        let state: String = tx
            .query_row("SELECT state FROM episodes", [], |r| r.get(0))
            .unwrap();
        assert_eq!(state, "dispatched");
        let key = class("w", &json!("store"), &plan).unwrap();
        for phase in ["save", "upload", "cleanup", "restore"] {
            for index in 0..10 {
                tx.execute(
                    "INSERT INTO checkpoint_cost_observations VALUES('w',?,1,1,?,?,1000,1000)",
                    params![format!("sample-{index}"), phase, key],
                )
                .unwrap();
            }
        }
        tick(
            &tx,
            &files,
            &ContractSchema::bundled(),
            1000,
            1,
            PlacementStrategy::LeastLoaded,
            0.15,
            true,
            10,
        )
        .unwrap();
        tick(
            &tx,
            &files,
            &ContractSchema::bundled(),
            1001,
            1,
            PlacementStrategy::LeastLoaded,
            0.15,
            true,
            10,
        )
        .unwrap();
        let state: String = tx
            .query_row("SELECT state FROM episodes", [], |r| r.get(0))
            .unwrap();
        assert_eq!(state, "pause_requested");
        assert_eq!(
            tx.query_row("SELECT COUNT(*) FROM episode_pressure_actions", [], |r| r
                .get::<_, u64>(
                0
            ))
            .unwrap(),
            1
        );
        tick(
            &tx,
            &files,
            &ContractSchema::bundled(),
            7000,
            1,
            PlacementStrategy::LeastLoaded,
            0.15,
            true,
            10,
        )
        .unwrap();
        assert_eq!(
            tx.query_row(
                "SELECT boundary_timed_out FROM episode_pressure_actions",
                [],
                |r| r.get::<_, u64>(0)
            )
            .unwrap(),
            1
        );
        assert_eq!(
            tx.query_row(
                "SELECT COUNT(*) FROM dispatches WHERE released_at_ms IS NULL",
                [],
                |r| r.get::<_, u64>(0)
            )
            .unwrap(),
            1
        );
    }
    #[test]
    fn restore_permit_requires_exact_lease_and_known_post_import_phase() {
        let mut snapshot = json!({"reservations":[{"plan":{"checkpoint_resume":{}},"lease":{"lease_id":"current"}}],"heartbeat":{}});
        assert!(restore_in_progress(&snapshot));
        snapshot["heartbeat"]["checkpoint_candidates"] =
            json!([{"lease":{"lease_id":"stale"},"phase":"execute"}]);
        assert!(restore_in_progress(&snapshot));
        snapshot["heartbeat"]["checkpoint_candidates"][0]["lease"]["lease_id"] = json!("current");
        assert!(!restore_in_progress(&snapshot));
        snapshot["heartbeat"]["checkpoint_candidates"][0]["phase"] = json!("cleanup");
        assert!(restore_in_progress(&snapshot));
    }
}
