//! Retention discovery from original attempts, grants and run policies.
use super::*;
pub(super) fn snapshot(
    db: &Connection,
    now: u64,
    all_results: bool,
) -> Result<crate::domain::retention::RetentionSnapshot> {
    use std::collections::BTreeSet;
    let tx = db.unchecked_transaction().map_err(db_error)?;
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
    let mut checkpoints = Vec::new();
    let mut q=tx.prepare("SELECT checkpoint FROM episodes WHERE checkpoint IS NOT NULL AND state IN ('paused','queued','resuming') UNION ALL SELECT json_extract(plan,'$.checkpoint_resume.manifest') FROM episodes WHERE json_extract(plan,'$.checkpoint_resume.manifest') IS NOT NULL AND state IN ('queued','resuming')").map_err(db_error)?;
    for raw in q
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(db_error)?
    {
        checkpoints.push(decode(raw.map_err(db_error)?)?);
        if checkpoints.len() > 100_000 {
            return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
        }
    }
    drop(q);
    let mut files = Vec::new();
    if all_results {
        for (reference, expired) in result_storage::references(&tx, now)? {
            if expired {
                files.push(reference);
            } else {
                collect(&reference)?;
            }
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
                u64_field(&decode(run)?, "trajectory_retention_days")?.saturating_mul(86_400_000),
            );
            if let Some(reference) = result.as_object_mut().unwrap().remove("trajectory_ref") {
                let mut identity = json!({"trajectory_ref":reference});
                for key in ["run_id", "episode_id", "attempt_id", "dataset", "sample_id"] {
                    identity[key] = result[key].clone();
                }
                let result_expiry = result_storage::expires(
                    &tx,
                    string(&result, "episode_id")?,
                    u64_field(&result, "attempt_id")?,
                )?;
                trajectories.push((
                    identity,
                    now >= expiry || (all_results && result_expiry.is_some_and(|e| now >= e)),
                ));
                if trajectories.len() > 100_000 {
                    return Err(ControlError::new("MAINTENANCE_TRAJECTORY_LIMIT"));
                }
            }
            let expiry = result_storage::expires(
                &tx,
                string(&result, "episode_id")?,
                u64_field(&result, "attempt_id")?,
            )?;
            if !all_results || expiry.is_none_or(|expiry| now < expiry) {
                collect(&result)?;
            }
        }
    }
    tx.commit().map_err(db_error)?;
    Ok(crate::domain::retention::RetentionSnapshot {
        protected_digests: protected,
        trajectories,
        files,
        checkpoints,
    })
}
