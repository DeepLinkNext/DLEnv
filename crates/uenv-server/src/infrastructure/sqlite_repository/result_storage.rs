//! Storage reservations belong to the original attempt-file grants.
use super::*;

pub(super) fn initialize(db: &Connection) -> Result<()> {
    for (column, definition) in [
        ("uploaded", "INTEGER NOT NULL DEFAULT 1"),
        ("reclaimed", "INTEGER NOT NULL DEFAULT 0"),
        ("retention_days", "INTEGER"),
    ] {
        let exists: bool = db
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('attempt_files') WHERE name=?)",
                [column],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if !exists {
            db.execute_batch(&format!(
                "ALTER TABLE attempt_files ADD COLUMN {column} {definition}"
            ))
            .map_err(db_error)?;
        }
    }
    Ok(())
}

pub(super) fn charged(db: &Connection, space: &str) -> Result<u64> {
    db.query_row("SELECT COALESCE(SUM(size),0) FROM (SELECT MAX(json_extract(f.reference,'$.size_bytes')) size FROM attempt_files f JOIN episodes e USING(episode_id) JOIN managed_records m ON m.kind='run' AND m.id=e.run_id WHERE f.reclaimed=0 AND json_extract(m.registration,'$.workspace_id')=? GROUP BY json_extract(f.reference,'$.digest'))", [space], |r| r.get(0)).map_err(db_error)
}

pub(super) fn reserve(db: &mut Connection, request: &Value) -> Result<()> {
    let episode = string(request, "episode_id")?;
    let attempt = u64_field(request, "attempt_id")?;
    let reference = encode(&request["artifact_ref"])?;
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let old: Option<bool> = tx.query_row("SELECT reclaimed FROM attempt_files WHERE episode_id=? AND attempt_id=? AND reference=?", params![episode,attempt,reference], |r|r.get(0)).optional().map_err(db_error)?;
    if old == Some(true) {
        return Err(ControlError::new("RESULT_FILE_RECLAIMED"));
    }
    if old == Some(false) {
        return Ok(());
    }
    let (run,released): (String,Option<u64>) = tx.query_row("SELECT e.run_id,d.released_at_ms FROM dispatches d JOIN episodes e USING(episode_id) WHERE d.episode_id=? AND d.attempt_id=?", params![episode,attempt], |r|Ok((r.get(0)?,r.get(1)?))).map_err(db_error)?;
    if released.is_some() {
        return Err(ControlError::new("ATTEMPT_ALREADY_RELEASED"));
    }
    let mut days = None;
    if let Some(space) = quota::workspace(&tx, &run)? {
        let policy = quota::policy(&tx, &space)?;
        // Policies created before the storage upgrade are upgraded by uenv-web.
        // Fail closed until that authoritative policy has arrived.
        let limit = policy["max_result_bytes"]
            .as_u64()
            .ok_or_else(|| ControlError::new("STORAGE_QUOTA_NOT_CONFIGURED"))?;
        days = Some(
            policy["result_retention_days"]
                .as_u64()
                .ok_or_else(|| ControlError::new("STORAGE_QUOTA_NOT_CONFIGURED"))?,
        );
        let run_spec: String = tx
            .query_row("SELECT spec FROM runs WHERE run_id=?", [&run], |r| r.get(0))
            .map_err(db_error)?;
        let run_days = u64_field(&decode(run_spec)?, "trajectory_retention_days")?;
        days = days.map(|d| d.min(run_days));
        let previous: Option<u64> = tx.query_row("SELECT MAX(json_extract(f.reference,'$.size_bytes')) FROM attempt_files f JOIN episodes e USING(episode_id) JOIN managed_records m ON m.kind='run' AND m.id=e.run_id WHERE f.reclaimed=0 AND json_extract(m.registration,'$.workspace_id')=? AND json_extract(f.reference,'$.digest')=?",params![space,string(&request["artifact_ref"],"digest")?],|r|r.get(0)).map_err(db_error)?;
        let size = u64_field(&request["artifact_ref"], "size_bytes")?;
        if previous.is_some_and(|old| old != size) {
            return Err(ControlError::new("RESULT_FILE_SIZE_CONFLICT"));
        }
        if previous.is_none() && charged(&tx, &space)?.saturating_add(size) > limit {
            return Err(ControlError::new("WORKSPACE_RESULT_STORAGE_QUOTA"));
        }
    }
    tx.execute("INSERT INTO attempt_files(episode_id,attempt_id,reference,uploaded,retention_days) VALUES(?,?,?,0,?)",params![episode,attempt,reference,days]).map_err(db_error)?;
    tx.commit().map_err(db_error)
}

pub(super) fn expires(db: &Connection, episode: &str, attempt: u64) -> Result<Option<u64>> {
    let row: Option<(u64,u64)> = db.query_row("SELECT a.accepted_at_ms,MIN(f.retention_days) FROM attempts a JOIN attempt_files f USING(episode_id,attempt_id) WHERE a.episode_id=? AND a.attempt_id=? AND f.retention_days IS NOT NULL GROUP BY a.episode_id,a.attempt_id",params![episode,attempt],|r|Ok((r.get(0)?,r.get(1)?))).optional().map_err(db_error)?;
    Ok(row.map(|(accepted, days)| accepted.saturating_add(days.saturating_mul(86_400_000))))
}

/// A null policy protects legacy grants; completed uploads and interrupted
/// reservations expire only after acceptance or confirmed attempt release.
pub(super) fn references(db: &Connection, now: u64) -> Result<Vec<(Value, bool)>> {
    let mut q=db.prepare("SELECT f.reference,COALESCE(a.accepted_at_ms,d.released_at_ms),f.retention_days FROM attempt_files f JOIN dispatches d USING(episode_id,attempt_id) LEFT JOIN attempts a USING(episode_id,attempt_id) WHERE f.reclaimed=0").map_err(db_error)?;
    let rows = q
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<u64>>(1)?,
                r.get::<_, Option<u64>>(2)?,
            ))
        })
        .map_err(db_error)?;
    let mut values = Vec::new();
    for row in rows {
        let (raw, base, days) = row.map_err(db_error)?;
        values.push((
            decode(raw)?,
            base.zip(days)
                .is_some_and(|(b, d)| now >= b.saturating_add(d.saturating_mul(86_400_000))),
        ));
        if values.len() > 1_000_000 {
            return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
        }
    }
    Ok(values)
}
