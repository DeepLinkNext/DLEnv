//! Quotas count the original queue and unreleased reservations, not a second ledger.
use super::*;
pub(super) fn initialize(db: &Connection) -> Result<()> {
    db.execute_batch("CREATE TABLE IF NOT EXISTS workspace_quotas(workspace_id TEXT PRIMARY KEY, policy TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workspace_turns(workspace_id TEXT PRIMARY KEY, turn INTEGER NOT NULL);").map_err(db_error)
}
pub(super) fn workspace(db: &Connection, run: &str) -> Result<Option<String>> {
    db.query_row("SELECT json_extract(registration,'$.workspace_id') FROM managed_records WHERE kind='run' AND id=?",[run],|r|r.get(0)).optional().map(|v|v.flatten()).map_err(db_error)
}
pub(super) fn policy(db: &Connection, workspace: &str) -> Result<Value> {
    db.query_row(
        "SELECT policy FROM workspace_quotas WHERE workspace_id=?",
        [workspace],
        |r| r.get(0),
    )
    .optional()
    .map_err(db_error)?
    .ok_or_else(|| ControlError::new("WORKSPACE_QUOTA_NOT_CONFIGURED"))
    .and_then(decode)
}
pub(super) fn usage(db: &Connection, workspace: &str) -> Result<Value> {
    let pending:u64=db.query_row("SELECT count(*) FROM managed_records m WHERE kind='run' AND stop_requested=0 AND json_extract(registration,'$.workspace_id')=? AND (SELECT count(*) FROM episodes e WHERE e.run_id=m.id AND e.state IN ('completed','failed','cancelled','timeout')) < json_extract(registration,'$.planned_episodes')",[workspace],|r|r.get(0)).map_err(db_error)?;
    let queued:u64=db.query_row("SELECT count(*) FROM episodes e JOIN managed_records m ON m.kind='run' AND m.id=e.run_id WHERE e.state IN ('queued','resuming') AND json_extract(m.registration,'$.workspace_id')=?",[workspace],|r|r.get(0)).map_err(db_error)?;
    let running:u64=db.query_row("SELECT count(*) FROM dispatches d JOIN episodes e ON e.episode_id=d.episode_id JOIN managed_records m ON m.kind='run' AND m.id=e.run_id WHERE d.released_at_ms IS NULL AND json_extract(m.registration,'$.workspace_id')=?",[workspace],|r|r.get(0)).map_err(db_error)?;
    Ok(
        json!({"workspace_id":workspace,"policy":policy(db,workspace)?,"pending_runs":pending,"queued_episodes":queued,"running_episodes":running}),
    )
}
pub(super) fn admission(db: &Connection, run: &str, added: usize) -> Result<()> {
    if let Some(space) = workspace(db, run)? {
        let value = usage(db, &space)?;
        if value["queued_episodes"]
            .as_u64()
            .unwrap()
            .saturating_add(added as u64)
            > u64_field(&value["policy"], "max_queued_episodes")?
        {
            return Err(ControlError::retryable("WORKSPACE_QUEUE_QUOTA"));
        }
    }
    Ok(())
}
pub(super) fn available(db: &Connection, run: &str) -> Result<bool> {
    let Some(space) = workspace(db, run)? else {
        return Ok(true);
    };
    let value = usage(db, &space)?;
    Ok(u64_field(&value, "running_episodes")?
        < u64_field(&value["policy"], "max_running_episodes")?)
}
pub(super) fn scheduled(db: &Connection, run: &str) -> Result<()> {
    let space = workspace(db, run)?.unwrap_or_default();
    db.execute("INSERT INTO workspace_turns(workspace_id,turn) VALUES (?,(SELECT COALESCE(MAX(turn),0)+1 FROM workspace_turns)) ON CONFLICT(workspace_id) DO UPDATE SET turn=excluded.turn",[space]).map_err(db_error)?;
    Ok(())
}
pub(super) fn preparation_available(db: &Connection, run: &str) -> Result<bool> {
    let Some(space) = workspace(db, run)? else {
        return Ok(true);
    };
    let limit = u64_field(&policy(db, &space)?, "max_preparing_episodes")?;
    let count: u64 = db.query_row("SELECT count(*) FROM preparation_waiters w JOIN preparations p ON p.preparation_id=w.preparation_id AND p.worker_id=w.worker_id JOIN episodes e ON e.episode_id=w.episode_id JOIN managed_records m ON m.kind='run' AND m.id=e.run_id WHERE p.state IN ('pending','preparing') AND json_extract(m.registration,'$.workspace_id')=?",[space],|r|r.get(0)).map_err(db_error)?;
    Ok(count < limit)
}
