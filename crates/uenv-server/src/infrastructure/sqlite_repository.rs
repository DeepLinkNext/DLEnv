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

fn normalize_resource_telemetry(report: &Value, schema: &ContractSchema) -> (Value, bool) {
    let mut normalized = report.clone();
    let invalid = normalized["result"]
        .get("resource_sample")
        .is_some_and(|sample| schema.validate("ResourceSample", sample).is_err());
    if invalid && let Some(result) = normalized["result"].as_object_mut() {
        result.remove("resource_sample");
    }
    (normalized, invalid)
}

fn prune_resource_sample_events(tx: &rusqlite::Transaction<'_>) -> Result<()> {
    let newest: u64 = tx
        .query_row(
            "SELECT COALESCE(MAX(rowid),0) FROM resource_sample_events",
            [],
            |row| row.get(0),
        )
        .map_err(db_error)?;
    if newest > 100_000 && newest % 1_000 == 0 {
        tx.execute("DELETE FROM resource_sample_events WHERE rowid NOT IN (SELECT rowid FROM resource_sample_events ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 100000)", []).map_err(db_error)?;
    }
    Ok(())
}

fn freeze_profile_in(
    tx: &rusqlite::Transaction<'_>,
    profile_key: &str,
    actor: &str,
    reason: &str,
    details: &Value,
    now: u64,
) -> Result<bool> {
    let frozen: Option<bool> = tx
        .query_row(
            "SELECT frozen FROM online_profiles WHERE profile_key=?",
            [profile_key],
            |row| row.get(0),
        )
        .optional()
        .map_err(db_error)?;
    if frozen == Some(true) {
        return Ok(false);
    }
    tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,frozen,freeze_reason,low_windows,canary_target_memory_bytes,canary_remaining) VALUES(?,0,1073741824,0,1,?,1,?,0,NULL,0) ON CONFLICT(profile_key) DO UPDATE SET frozen=1,freeze_reason=excluded.freeze_reason,version=online_profiles.version+1,updated_at_ms=excluded.updated_at_ms,low_windows=0,canary_target_memory_bytes=NULL,canary_remaining=0", params![profile_key,now,reason]).map_err(db_error)?;
    tx.execute(
        "INSERT INTO online_profile_audit(profile_key,action,actor,reason,details,created_at_ms) VALUES(?,'freeze',?,?,?,?)",
        params![profile_key, actor, reason, encode(details)?, now],
    )
    .map_err(db_error)?;
    tx.execute(
        "INSERT INTO profile_dimension_freezes(profile_key,dimension,frozen,freeze_reason,updated_at_ms) VALUES(?,'memory',1,?,?) ON CONFLICT(profile_key,dimension) DO UPDATE SET frozen=1,freeze_reason=excluded.freeze_reason,updated_at_ms=excluded.updated_at_ms",
        params![profile_key, reason, now],
    )
    .map_err(db_error)?;
    Ok(true)
}

/// Freeze only one resource dimension. A process/disk contradiction must not
/// freeze the memory profile or block the memory shadow gate.
fn freeze_dimension_in(
    tx: &rusqlite::Transaction<'_>,
    profile_key: &str,
    dimension: &str,
    reason: &str,
    now: u64,
) -> Result<()> {
    tx.execute(
        "INSERT INTO profile_dimension_freezes(profile_key,dimension,frozen,freeze_reason,updated_at_ms) VALUES(?,?,1,?,?) ON CONFLICT(profile_key,dimension) DO UPDATE SET frozen=1,freeze_reason=excluded.freeze_reason,updated_at_ms=excluded.updated_at_ms",
        params![profile_key, dimension, reason, now],
    )
    .map_err(db_error)?;
    Ok(())
}

fn record_dimension_event(
    tx: &rusqlite::Transaction<'_>,
    profile_key: &str,
    episode_id: &str,
    attempt_id: u64,
    dimension: &str,
    disposition: &str,
    reason: &str,
    now: u64,
) -> Result<()> {
    tx.execute(
        "INSERT OR IGNORE INTO resource_dimension_events(profile_key,episode_id,attempt_id,dimension,disposition,reason,created_at_ms) VALUES(?,?,?,?,?,?,?)",
        params![profile_key, episode_id, attempt_id, dimension, disposition, reason, now],
    )
    .map_err(db_error)?;
    Ok(())
}

fn record_cohort_health(
    tx: &rusqlite::Transaction<'_>,
    profile_key: &str,
    result: &Value,
    now: u64,
) -> Result<()> {
    let completed = result.get("execution_status").and_then(Value::as_str) == Some("completed");
    let failed = result.get("execution_status").and_then(Value::as_str) == Some("failed");
    let cleanup_failed = result.get("cleanup_status").and_then(Value::as_str) == Some("failed");
    let outcome = if completed && !cleanup_failed {
        Some(0_i64)
    } else if failed || cleanup_failed {
        Some(1_i64)
    } else {
        None
    };
    let Some(unhealthy) = outcome else {
        return Ok(());
    };
    let episode_id = string(result, "episode_id")?;
    let attempt_id = u64_field(result, "attempt_id")?;
    let inserted = tx.execute(
        "INSERT OR IGNORE INTO profile_health_events(profile_key,episode_id,attempt_id,unhealthy,created_at_ms) VALUES(?,?,?,?,?)",
        params![profile_key, episode_id, attempt_id, unhealthy, now],
    ).map_err(db_error)?;
    if inserted == 0 {
        return Ok(());
    }
    tx.execute(
        "DELETE FROM profile_health_events WHERE profile_key=? AND rowid NOT IN (SELECT rowid FROM profile_health_events WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000)",
        params![profile_key, profile_key],
    )
    .map_err(db_error)?;
    let (outcomes, failures): (u64, u64) = tx
        .query_row(
            "SELECT COUNT(*),COALESCE(SUM(unhealthy),0) FROM (SELECT unhealthy FROM profile_health_events WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT ?)",
            params![profile_key, crate::domain::monitoring::PROFILE_HEALTH_WINDOW],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .map_err(db_error)?;
    if outcomes >= crate::domain::monitoring::PROFILE_HEALTH_MIN_OUTCOMES
        && failures.saturating_mul(100)
            >= outcomes
                .saturating_mul(crate::domain::monitoring::PROFILE_HEALTH_FREEZE_ERROR_PERCENT)
    {
        freeze_profile_in(
            tx,
            profile_key,
            "system",
            "cohort_health_error_rate",
            &json!({
                "window": crate::domain::monitoring::PROFILE_HEALTH_WINDOW,
                "outcomes": outcomes,
                "failures": failures,
                "error_percent": failures.saturating_mul(100) / outcomes,
            }),
            now,
        )?;
    }
    Ok(())
}

fn record_memory_sample(
    tx: &rusqlite::Transaction<'_>,
    plan: &Value,
    result: &Value,
    now: u64,
    invalid_telemetry: bool,
) -> Result<()> {
    let profile_key = match crate::domain::resource_estimate::scheduling_profile_key(plan) {
        Ok(key) => key,
        // Incomplete instance plans (no image) cannot join the global image
        // profile; skip quietly rather than failing result acceptance.
        Err(error) if error.code == "MISSING_INSTANCE_IMAGE" => return Ok(()),
        Err(error) => return Err(error),
    };
    let initial_memory = if plan["execution_kind"] == "instance_interaction" {
        crate::domain::resource_estimate::scheduling_estimate_ceiling(plan).unwrap_or(0)
    } else {
        crate::domain::resource_estimate::resolve_estimate(plan, true)?.resources["memory_bytes"]
            .as_u64()
            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?
    };
    if initial_memory == 0 {
        return Ok(());
    }
    let episode_id = string(result, "episode_id")?;
    let attempt_id = u64_field(result, "attempt_id")?;
    record_cohort_health(tx, &profile_key, result, now)?;
    if invalid_telemetry || result.get("resource_sample").is_none() {
        tx.execute("UPDATE online_profiles SET low_windows=0,canary_target_memory_bytes=NULL,canary_remaining=0 WHERE profile_key=?", [&profile_key]).map_err(db_error)?;
    }
    if invalid_telemetry {
        tx.execute("INSERT OR IGNORE INTO resource_sample_events(profile_key,episode_id,attempt_id,disposition,reason,created_at_ms) VALUES(?,?,?,'invalid','schema',?)", params![profile_key,episode_id,attempt_id,now]).map_err(db_error)?;
        prune_resource_sample_events(tx)?;
        tx.execute("UPDATE placement_shadow_observations SET actual_disposition='invalid' WHERE episode_id=? AND attempt_id=? AND selected=1", params![episode_id,attempt_id]).map_err(db_error)?;
        return Ok(());
    }
    let Some(sample) = result.get("resource_sample") else {
        return Ok(());
    };
    // Every dimension is judged independently: a missing, censored or
    // contradictory dimension never discards the other dimensions, and a
    // successful attempt that hit a limit is censored evidence for that
    // dimension, not an untruncated trusted value.
    let duration = sample.get("duration_ms").and_then(Value::as_u64);
    let peak = sample
        .get("memory_peak_bytes")
        .and_then(Value::as_u64)
        .filter(|peak| *peak > 0);
    let cpu_usage_usec = sample.get("cpu_usage_usec").and_then(Value::as_u64);
    let cpu_throttled = sample
        .get("cpu_throttled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let pids_peak = sample
        .get("pids_peak")
        .and_then(Value::as_u64)
        .filter(|peak| *peak > 0);
    let reported_disk_pair = sample
        .get("disk_used_bytes")
        .and_then(Value::as_u64)
        .zip(sample.get("disk_quota_bytes").and_then(Value::as_u64))
        .filter(|(_, quota)| *quota > 0);
    let disk_quota_hit = reported_disk_pair.is_some()
        && sample
            .get("disk_quota_hit")
            .and_then(Value::as_bool)
            .unwrap_or(false);
    let oom_killed = sample
        .get("oom_killed")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let pids_limit_hit = sample
        .get("pids_limit_hit")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let execution_resources = if plan["execution_kind"] == "instance_interaction" {
        &plan["instance"]["resources"]
    } else {
        &plan["backend"]["resources"]
    };
    let process_limit = execution_resources["process_limit"].as_u64();
    let resource_limit = execution_resources["memory_bytes"].as_u64();
    let completed = result["execution_status"] == "completed";
    let cleanup_completed = result["cleanup_status"] == "completed";
    let incomplete = !completed || !cleanup_completed;
    let memory_dim = match peak {
        None => ("missing", "memory_peak_missing"),
        Some(observed) if resource_limit.is_some_and(|limit| observed > limit) => {
            ("quarantined", "peak_exceeds_execution_limit")
        }
        Some(_) if sample["workspace_memory_accounting"] != "task_cgroup_v1" => {
            ("missing", "workspace_accounting_incomplete")
        }
        Some(_) if completed && oom_killed => ("quarantined", "oom_conflicts_with_success"),
        Some(_) if oom_killed => ("censored", "oom_kill"),
        Some(_) if incomplete => ("risk_only", "incomplete_attempt"),
        Some(_) => ("trusted", ""),
    };
    let cpu_dim = if cpu_throttled {
        ("censored", "cpu_throttled")
    } else if cpu_usage_usec.is_none() || duration.is_none_or(|value| value == 0) {
        ("missing", "cpu_usage_missing")
    } else if incomplete {
        ("risk_only", "incomplete_attempt")
    } else {
        ("trusted", "")
    };
    let process_status_unavailable = sample
        .get("process_status")
        .and_then(Value::as_str)
        .is_some_and(|status| status != "observed");
    let process_dim = match pids_peak {
        Some(observed) if process_limit.is_some_and(|limit| observed > limit) => {
            ("quarantined", "pids_peak_exceeds_execution_limit")
        }
        _ if process_status_unavailable => ("missing", "process_sample_unavailable"),
        _ if pids_limit_hit => ("censored", "pids_limit"),
        None => ("missing", "pids_peak_missing"),
        Some(_) if incomplete => ("risk_only", "incomplete_attempt"),
        Some(_) => ("trusted", ""),
    };
    let disk_dim = match reported_disk_pair {
        None => ("missing", "disk_usage_missing"),
        Some((used, quota)) if used > quota => ("quarantined", "disk_usage_exceeds_quota"),
        Some(_) if disk_quota_hit => ("censored", "disk_quota"),
        Some(_) if incomplete => ("risk_only", "incomplete_attempt"),
        Some(_) => ("trusted", ""),
    };
    if memory_dim.0 != "trusted" {
        tx.execute("UPDATE online_profiles SET low_windows=0,canary_target_memory_bytes=NULL,canary_remaining=0 WHERE profile_key=?", [&profile_key]).map_err(db_error)?;
    }
    let dimensions = [
        ("memory", memory_dim),
        ("cpu", cpu_dim),
        ("process", process_dim),
        ("disk", disk_dim),
    ];
    // The legacy whole-sample event keeps carrying the memory dimension,
    // which is what the memory shadow gate measures.
    let (disposition, reason) = memory_dim;
    let inserted = tx.execute(
        "INSERT OR IGNORE INTO resource_sample_events(profile_key,episode_id,attempt_id,disposition,reason,memory_peak_bytes,created_at_ms) VALUES(?,?,?,?,?,?,?)",
        params![profile_key, episode_id, attempt_id, disposition, reason, peak, now],
    ).map_err(db_error)?;
    if inserted == 0 {
        return Ok(());
    }
    for (dimension, (dimension_disposition, dimension_reason)) in dimensions {
        record_dimension_event(
            tx,
            &profile_key,
            &episode_id,
            attempt_id,
            dimension,
            dimension_disposition,
            dimension_reason,
            now,
        )?;
    }
    prune_resource_sample_events(tx)?;
    tx.execute("UPDATE placement_shadow_observations SET actual_memory_peak_bytes=?,actual_disposition=? WHERE episode_id=? AND attempt_id=? AND selected=1", params![peak,disposition,episode_id,attempt_id]).map_err(db_error)?;
    for (dimension, (dimension_disposition, dimension_reason)) in dimensions {
        if dimension_disposition != "quarantined" {
            continue;
        }
        if dimension == "memory" {
            freeze_profile_in(
                tx,
                &profile_key,
                "system",
                dimension_reason,
                &json!({"episode_id":episode_id,"attempt_id":attempt_id,"disposition":dimension_disposition}),
                now,
            )?;
        } else {
            freeze_dimension_in(tx, &profile_key, dimension, dimension_reason, now)?;
        }
    }
    // A truncated (OOM/censored) or incomplete (risk_only) peak is not a
    // complete observation: it only proves the workload needed at least that
    // much memory, so it raises the lower bound and nothing else.
    if matches!(memory_dim.0, "censored" | "risk_only")
        && let Some(observed) = peak
    {
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,failure_lower_bound_memory_bytes) VALUES(?,0,?,0,1,?,?) ON CONFLICT(profile_key) DO UPDATE SET failure_lower_bound_memory_bytes=MAX(online_profiles.failure_lower_bound_memory_bytes,excluded.failure_lower_bound_memory_bytes),version=online_profiles.version+1,updated_at_ms=excluded.updated_at_ms", params![profile_key,initial_memory,now,observed]).map_err(db_error)?;
    }
    // Only a trusted (complete) peak may feed the provisional margin base.
    if memory_dim.0 == "trusted"
        && let Some(observed) = peak
    {
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,observed_peak_memory_bytes) VALUES(?,0,?,0,1,?,?) ON CONFLICT(profile_key) DO UPDATE SET observed_peak_memory_bytes=MAX(online_profiles.observed_peak_memory_bytes,excluded.observed_peak_memory_bytes),updated_at_ms=excluded.updated_at_ms", params![profile_key,initial_memory,now,observed]).map_err(db_error)?;
    }
    let trusted = |dimension: &str| {
        dimensions
            .iter()
            .any(|(name, (value, _))| *name == dimension && *value == "trusted")
    };
    if !dimensions.iter().any(|(_, (value, _))| *value == "trusted") {
        return Ok(());
    }
    let inserted = tx.execute(
        "INSERT OR IGNORE INTO resource_samples(profile_key,episode_id,attempt_id,memory_peak_bytes,memory_trusted,duration_ms,cpu_usage_usec,pids_peak,disk_used_bytes,disk_quota_bytes,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        params![
            profile_key,
            episode_id,
            attempt_id,
            peak.unwrap_or(0),
            trusted("memory"),
            duration.unwrap_or(0),
            trusted("cpu").then_some(cpu_usage_usec).flatten(),
            trusted("process").then_some(pids_peak).flatten(),
            trusted("disk")
                .then_some(reported_disk_pair.map(|(used, _)| used))
                .flatten(),
            trusted("disk")
                .then_some(reported_disk_pair.map(|(_, quota)| quota))
                .flatten(),
            now
        ],
    ).map_err(db_error)?;
    if inserted == 0 {
        return Ok(());
    }

    let mut statement = tx.prepare("SELECT memory_peak_bytes FROM resource_samples WHERE profile_key=? AND memory_trusted=1 ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000").map_err(db_error)?;
    let mut peaks = statement
        .query_map([&profile_key], |row| row.get::<_, u64>(0))
        .map_err(db_error)?
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(db_error)?;
    peaks.sort_unstable();
    let percentile = |n: usize| {
        if peaks.is_empty() {
            return 0;
        }
        peaks[peaks
            .len()
            .saturating_mul(n)
            .div_ceil(100)
            .saturating_sub(1)]
    };
    let p90 = percentile(90);
    let p95 = percentile(95);
    let cpu_samples = {
        let mut statement = tx.prepare("SELECT cpu_usage_usec,duration_ms FROM (SELECT cpu_usage_usec,duration_ms FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000) WHERE cpu_usage_usec IS NOT NULL").map_err(db_error)?;
        statement
            .query_map([&profile_key], |row| {
                let usage: u64 = row.get(0)?;
                let duration: u64 = row.get(1)?;
                Ok((usage, duration))
            })
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?
    };
    let mut cpu_millis = cpu_samples
        .iter()
        .filter_map(|(usage, duration)| (*duration > 0).then_some(usage / duration))
        .collect::<Vec<_>>();
    cpu_millis.sort_unstable();
    let p95_cpu_millis = cpu_millis
        .get(
            cpu_millis
                .len()
                .saturating_mul(95)
                .div_ceil(100)
                .saturating_sub(1),
        )
        .copied()
        .unwrap_or(0);
    let trusted_cpu_count = cpu_millis.len() as u64;
    let mut process_peaks = {
        let mut statement = tx.prepare("SELECT pids_peak FROM (SELECT pids_peak FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000) WHERE pids_peak IS NOT NULL").map_err(db_error)?;
        statement
            .query_map([&profile_key], |row| row.get::<_, u64>(0))
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?
    };
    process_peaks.sort_unstable();
    let p95_processes = process_peaks
        .get(
            process_peaks
                .len()
                .saturating_mul(95)
                .div_ceil(100)
                .saturating_sub(1),
        )
        .copied()
        .unwrap_or(0);
    let trusted_process_count = process_peaks.len() as u64;
    let mut disk_samples = {
        let mut statement = tx.prepare("SELECT disk_used_bytes FROM (SELECT disk_used_bytes,disk_quota_bytes FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000) WHERE disk_used_bytes IS NOT NULL AND disk_quota_bytes IS NOT NULL AND disk_quota_bytes>0 AND disk_used_bytes<=disk_quota_bytes").map_err(db_error)?;
        statement
            .query_map([&profile_key], |row| row.get::<_, u64>(0))
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?
    };
    disk_samples.sort_unstable();
    let p95_disk_bytes = disk_samples
        .get(
            disk_samples
                .len()
                .saturating_mul(95)
                .div_ceil(100)
                .saturating_sub(1),
        )
        .copied()
        .unwrap_or(0);
    let trusted_disk_count = disk_samples.len() as u64;
    if !trusted("memory") {
        // Only non-memory dimensions contributed trusted values: refresh
        // their observation statistics without touching memory estimate
        // state, trusted count, canary or freeze state.
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count) VALUES(?,0,?,0,1,?,?,?,?,?,?,?) ON CONFLICT(profile_key) DO UPDATE SET updated_at_ms=excluded.updated_at_ms,p95_cpu_millis=excluded.p95_cpu_millis,p95_processes=excluded.p95_processes,p95_disk_bytes=excluded.p95_disk_bytes,trusted_cpu_count=excluded.trusted_cpu_count,trusted_process_count=excluded.trusted_process_count,trusted_disk_count=excluded.trusted_disk_count",
            params![profile_key,initial_memory,now,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count]).map_err(db_error)?;
        tx.execute("DELETE FROM resource_samples WHERE profile_key=? AND rowid NOT IN (SELECT rowid FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000)", params![profile_key,profile_key]).map_err(db_error)?;
        return Ok(());
    }
    let previous: Option<(u64,u64,u64,u64,bool,u64,Option<u64>,u64)> = tx.query_row(
        "SELECT trusted_count,effective_memory_bytes,version,failure_lower_bound_memory_bytes,frozen,low_windows,canary_target_memory_bytes,canary_remaining FROM online_profiles WHERE profile_key=?",
        [&profile_key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?,row.get(5)?,row.get(6)?,row.get(7)?))
    ).optional().map_err(db_error)?;
    // trusted_count is cumulative across the retained window: it must not
    // shrink when old samples are pruned to the latest 1000 rows.
    let count = previous
        .as_ref()
        .map_or(1, |value| value.0.saturating_add(1));
    let prior = previous.as_ref().map_or(initial_memory, |value| value.1);
    let lower_bound: u64 = tx
        .query_row(
            "SELECT failure_lower_bound_memory_bytes FROM online_profiles WHERE profile_key=?",
            [&profile_key],
            |row| row.get(0),
        )
        .optional()
        .map_err(db_error)?
        .unwrap_or(0);
    let frozen = previous.as_ref().is_some_and(|value| value.4);
    let mut low_windows = previous.as_ref().map_or(0, |value| value.5);
    // Legacy canary_* columns store a candidate-observation window. Tasks
    // still reserve the current effective value; this is not a traffic canary
    // and does not establish safety under higher concurrent resource pressure.
    let mut canary_target = previous.as_ref().and_then(|value| value.6);
    let mut canary_remaining = previous.as_ref().map_or(0, |value| value.7);
    let mut effective =
        crate::domain::resource_estimate::apply_memory_fast_up(count, prior, p95).max(lower_bound);
    if frozen {
        canary_target = None;
        canary_remaining = 0;
        effective = effective.max(prior);
    } else if let Some(target) = canary_target {
        if peak.is_some_and(|observed| observed > target) {
            canary_target = None;
            canary_remaining = 0;
            low_windows = 0;
        } else {
            canary_remaining = canary_remaining.saturating_sub(1);
            if canary_remaining == 0 {
                effective = target.max(lower_bound);
                canary_target = None;
            }
        }
    } else if count >= crate::domain::resource_estimate::MEMORY_SLOWDOWN_WINDOW_SAMPLES
        && count % crate::domain::resource_estimate::MEMORY_SLOWDOWN_WINDOW_SAMPLES == 0
    {
        if p90.saturating_mul(100)
            < effective
                .saturating_mul(crate::domain::resource_estimate::MEMORY_SLOWDOWN_LOW_P90_PERCENT)
        {
            low_windows = low_windows.saturating_add(1);
            if low_windows >= crate::domain::resource_estimate::MEMORY_SLOWDOWN_REQUIRED_WINDOWS {
                canary_target = Some(
                    effective
                        .saturating_mul(
                            crate::domain::resource_estimate::MEMORY_CANDIDATE_TARGET_PERCENT,
                        )
                        .div_ceil(100)
                        .max(lower_bound),
                );
                canary_remaining = crate::domain::resource_estimate::MEMORY_CANDIDATE_SAMPLES;
                low_windows = 0;
            }
        } else {
            low_windows = 0;
        }
    }
    let version = previous
        .as_ref()
        .map_or(1, |value| value.2.saturating_add(1));
    tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,failure_lower_bound_memory_bytes,low_windows,canary_target_memory_bytes,canary_remaining,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(profile_key) DO UPDATE SET trusted_count=excluded.trusted_count,effective_memory_bytes=CASE WHEN online_profiles.frozen=1 THEN MAX(online_profiles.effective_memory_bytes,excluded.effective_memory_bytes) ELSE excluded.effective_memory_bytes END,p95_memory_bytes=excluded.p95_memory_bytes,version=excluded.version,updated_at_ms=excluded.updated_at_ms,failure_lower_bound_memory_bytes=MAX(online_profiles.failure_lower_bound_memory_bytes,excluded.failure_lower_bound_memory_bytes),low_windows=excluded.low_windows,canary_target_memory_bytes=excluded.canary_target_memory_bytes,canary_remaining=excluded.canary_remaining,p95_cpu_millis=excluded.p95_cpu_millis,p95_processes=excluded.p95_processes,p95_disk_bytes=excluded.p95_disk_bytes,trusted_cpu_count=excluded.trusted_cpu_count,trusted_process_count=excluded.trusted_process_count,trusted_disk_count=excluded.trusted_disk_count",
        params![profile_key,count,effective,p95,version,now,lower_bound,low_windows,canary_target,canary_remaining,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count]).map_err(db_error)?;
    tx.execute("DELETE FROM resource_samples WHERE profile_key=? AND rowid NOT IN (SELECT rowid FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000)", params![profile_key,profile_key]).map_err(db_error)?;
    Ok(())
}

fn finish_shadow_observations(
    tx: &rusqlite::Transaction<'_>,
    episode_id: &str,
    attempt_id: u64,
    scheduling_us: u64,
) -> Result<()> {
    tx.execute(
        "UPDATE placement_shadow_observations SET scheduling_us=? WHERE episode_id=? AND attempt_id=?",
        params![scheduling_us, episode_id, attempt_id],
    )
    .map_err(db_error)?;
    tx.execute("DELETE FROM placement_shadow_observations WHERE rowid NOT IN (SELECT rowid FROM placement_shadow_observations ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 50000)", []).map_err(db_error)?;
    Ok(())
}

mod management;
mod preparation;
mod quota;
mod result_storage;
mod retention;
use uenv_common::ports::Clock;

pub struct SqliteEpisodeRepository {
    db: Connection,
    capacity: usize,
    instance_capacity: usize,
}
impl SqliteEpisodeRepository {
    pub fn open(path: &Path, capacity: usize) -> Result<Self> {
        Self::open_with_instance_capacity(path, capacity, capacity)
    }
    pub fn open_with_instance_capacity(
        path: &Path,
        capacity: usize,
        instance_capacity: usize,
    ) -> Result<Self> {
        let db = open(path)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS input_files(reference TEXT PRIMARY KEY NOT NULL);
          CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY,spec TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS run_owners(run_id TEXT PRIMARY KEY REFERENCES runs(run_id),principal TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS batches(batch_id TEXT PRIMARY KEY,digest TEXT NOT NULL,receipt TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS episodes(episode_id TEXT PRIMARY KEY,request_id TEXT UNIQUE NOT NULL,run_id TEXT NOT NULL REFERENCES runs(run_id),request TEXT NOT NULL,plan TEXT NOT NULL,state TEXT NOT NULL,lease TEXT,worker_id TEXT,result TEXT,checkpoint TEXT);
          CREATE TABLE IF NOT EXISTS attempts(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,result TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS resource_samples(profile_key TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,memory_peak_bytes INTEGER NOT NULL,memory_trusted INTEGER NOT NULL DEFAULT 1,duration_ms INTEGER NOT NULL,cpu_usage_usec INTEGER,pids_peak INTEGER,disk_used_bytes INTEGER,disk_quota_bytes INTEGER,created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS resource_dimension_events(profile_key TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,dimension TEXT NOT NULL,disposition TEXT NOT NULL,reason TEXT NOT NULL,created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id,dimension));
          CREATE INDEX IF NOT EXISTS resource_dimension_events_profile ON resource_dimension_events(profile_key,dimension,created_at_ms DESC);
          CREATE TABLE IF NOT EXISTS profile_dimension_freezes(profile_key TEXT NOT NULL,dimension TEXT NOT NULL,frozen INTEGER NOT NULL DEFAULT 0,freeze_reason TEXT,updated_at_ms INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(profile_key,dimension));
          CREATE INDEX IF NOT EXISTS resource_samples_profile ON resource_samples(profile_key,created_at_ms DESC);
          CREATE TABLE IF NOT EXISTS online_profiles(profile_key TEXT PRIMARY KEY,trusted_count INTEGER NOT NULL,effective_memory_bytes INTEGER NOT NULL,p95_memory_bytes INTEGER NOT NULL,version INTEGER NOT NULL,updated_at_ms INTEGER NOT NULL,failure_lower_bound_memory_bytes INTEGER NOT NULL DEFAULT 0,frozen INTEGER NOT NULL DEFAULT 0,freeze_reason TEXT,low_windows INTEGER NOT NULL DEFAULT 0,canary_target_memory_bytes INTEGER,canary_remaining INTEGER NOT NULL DEFAULT 0,p95_cpu_millis INTEGER NOT NULL DEFAULT 0,p95_processes INTEGER NOT NULL DEFAULT 0,p95_disk_bytes INTEGER NOT NULL DEFAULT 0,trusted_cpu_count INTEGER NOT NULL DEFAULT 0,trusted_process_count INTEGER NOT NULL DEFAULT 0,trusted_disk_count INTEGER NOT NULL DEFAULT 0,observed_peak_memory_bytes INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS profile_health_events(profile_key TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,unhealthy INTEGER NOT NULL CHECK(unhealthy IN (0,1)),created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE INDEX IF NOT EXISTS profile_health_events_window ON profile_health_events(profile_key,created_at_ms DESC,episode_id DESC,attempt_id DESC);
          CREATE TABLE IF NOT EXISTS online_profile_audit(id INTEGER PRIMARY KEY AUTOINCREMENT,profile_key TEXT NOT NULL,action TEXT NOT NULL CHECK(action IN ('freeze','thaw')),actor TEXT NOT NULL,reason TEXT NOT NULL,details TEXT NOT NULL,created_at_ms INTEGER NOT NULL);
          CREATE INDEX IF NOT EXISTS online_profile_audit_profile ON online_profile_audit(profile_key,created_at_ms DESC,id DESC);
          CREATE TABLE IF NOT EXISTS resource_sample_events(profile_key TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,disposition TEXT NOT NULL,reason TEXT NOT NULL,memory_peak_bytes INTEGER,created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS placement_shadow_observations(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,worker_id TEXT NOT NULL,profile_key TEXT NOT NULL,static_fit INTEGER NOT NULL,estimate_fit INTEGER NOT NULL,selected INTEGER NOT NULL DEFAULT 0,static_resources TEXT NOT NULL,estimate_resources TEXT NOT NULL,actual_memory_peak_bytes INTEGER,actual_disposition TEXT,scheduling_us INTEGER NOT NULL DEFAULT 0,static_rejection TEXT,estimate_rejection TEXT,estimate_clamped INTEGER NOT NULL DEFAULT 0,clamp_only INTEGER NOT NULL DEFAULT 0,dominant_dimension TEXT,created_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id,worker_id));
          CREATE INDEX IF NOT EXISTS shadow_scheduling_latency ON placement_shadow_observations(scheduling_us);
          CREATE TABLE IF NOT EXISTS model_permits(request_id TEXT PRIMARY KEY,permit_id TEXT NOT NULL UNIQUE,service_id TEXT NOT NULL,episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,worker_id TEXT NOT NULL,lease_id TEXT NOT NULL,expires_at_ms INTEGER NOT NULL,released_at_ms INTEGER,outcome TEXT);
          CREATE INDEX IF NOT EXISTS model_permits_service_active ON model_permits(service_id,released_at_ms,expires_at_ms);
          CREATE TABLE IF NOT EXISTS model_service_cooldowns(service_id TEXT PRIMARY KEY,until_ms INTEGER NOT NULL,signal TEXT NOT NULL,updated_at_ms INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS model_service_admission(service_id TEXT PRIMARY KEY,soft_limit INTEGER NOT NULL,success_count INTEGER NOT NULL DEFAULT 0,updated_at_ms INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,episode_id TEXT NOT NULL,payload TEXT NOT NULL,acked INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS retry_delays(episode_id TEXT PRIMARY KEY,not_before_ms INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS dispatches(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,worker_id TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS attempt_leases(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,lease TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS instance_orphan_projections(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,orphan_id TEXT NOT NULL,remote_cleanup_state TEXT NOT NULL,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS instance_state_reports(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,state TEXT NOT NULL,error TEXT,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id));
          CREATE TABLE IF NOT EXISTS instance_operation_reports(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,operation_id TEXT NOT NULL,state TEXT NOT NULL,response TEXT,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(episode_id,attempt_id,operation_id));").map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS attempt_files(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,reference TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id,reference),FOREIGN KEY(episode_id,attempt_id) REFERENCES dispatches(episode_id,attempt_id));").map_err(db_error)?;
        let profile_columns: Vec<String> = db
            .prepare("PRAGMA table_info(online_profiles)")
            .map_err(db_error)?
            .query_map([], |row| row.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        for (column, definition) in [
            (
                "failure_lower_bound_memory_bytes",
                "INTEGER NOT NULL DEFAULT 0",
            ),
            ("frozen", "INTEGER NOT NULL DEFAULT 0"),
            ("freeze_reason", "TEXT"),
            ("low_windows", "INTEGER NOT NULL DEFAULT 0"),
            ("canary_target_memory_bytes", "INTEGER"),
            ("canary_remaining", "INTEGER NOT NULL DEFAULT 0"),
            ("p95_cpu_millis", "INTEGER NOT NULL DEFAULT 0"),
            ("p95_processes", "INTEGER NOT NULL DEFAULT 0"),
            ("p95_disk_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("trusted_cpu_count", "INTEGER NOT NULL DEFAULT 0"),
            ("trusted_process_count", "INTEGER NOT NULL DEFAULT 0"),
            ("trusted_disk_count", "INTEGER NOT NULL DEFAULT 0"),
            ("observed_peak_memory_bytes", "INTEGER NOT NULL DEFAULT 0"),
        ] {
            if !profile_columns.iter().any(|existing| existing == column) {
                db.execute_batch(&format!(
                    "ALTER TABLE online_profiles ADD COLUMN {column} {definition};"
                ))
                .map_err(db_error)?;
            }
        }
        let sample_columns: Vec<String> = db
            .prepare("PRAGMA table_info(resource_samples)")
            .map_err(db_error)?
            .query_map([], |row| row.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        for column in [
            "cpu_usage_usec",
            "pids_peak",
            "disk_used_bytes",
            "disk_quota_bytes",
        ] {
            if !sample_columns.iter().any(|existing| existing == column) {
                db.execute_batch(&format!(
                    "ALTER TABLE resource_samples ADD COLUMN {column} INTEGER;"
                ))
                .map_err(db_error)?;
            }
        }
        if !sample_columns
            .iter()
            .any(|existing| existing == "memory_trusted")
        {
            db.execute_batch("ALTER TABLE resource_samples ADD COLUMN memory_trusted INTEGER NOT NULL DEFAULT 1;")
                .map_err(db_error)?;
        }
        let shadow_columns: Vec<String> = db
            .prepare("PRAGMA table_info(placement_shadow_observations)")
            .map_err(db_error)?
            .query_map([], |row| row.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !shadow_columns
            .iter()
            .any(|column| column == "scheduling_us")
        {
            db.execute_batch("ALTER TABLE placement_shadow_observations ADD COLUMN scheduling_us INTEGER NOT NULL DEFAULT 0;")
                .map_err(db_error)?;
        }
        for (column, definition) in [
            ("static_rejection", "TEXT"),
            ("estimate_rejection", "TEXT"),
            ("estimate_clamped", "INTEGER NOT NULL DEFAULT 0"),
            ("clamp_only", "INTEGER NOT NULL DEFAULT 0"),
            ("dominant_dimension", "TEXT"),
        ] {
            if !shadow_columns.iter().any(|existing| existing == column) {
                db.execute_batch(&format!(
                    "ALTER TABLE placement_shadow_observations ADD COLUMN {column} {definition};"
                ))
                .map_err(db_error)?;
            }
        }
        let episode_columns: Vec<String> = db
            .prepare("PRAGMA table_info(episodes)")
            .map_err(db_error)?
            .query_map([], |row| row.get(1))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)?;
        if !episode_columns.iter().any(|column| column == "checkpoint") {
            db.execute_batch("ALTER TABLE episodes ADD COLUMN checkpoint TEXT;")
                .map_err(db_error)?;
        }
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
        quota::initialize(&db)?;
        preparation::initialize(&db)?;
        result_storage::initialize(&db)?;
        Ok(Self {
            db,
            capacity,
            instance_capacity,
        })
    }
}
impl crate::domain::ports::EpisodeRepository for SqliteEpisodeRepository {
    fn thaw_resource_profile(
        &mut self,
        profile_key: &str,
        actor: &str,
        reason: &str,
        now: u64,
    ) -> Result<u64> {
        let uid = actor
            .strip_prefix("unix:uid=")
            .filter(|uid| !uid.is_empty() && uid.bytes().all(|byte| byte.is_ascii_digit()))
            .ok_or_else(|| ControlError::new("PROFILE_AUDIT_ACTOR_INVALID"))?;
        if profile_key.trim().is_empty() || profile_key.len() > 512 {
            return Err(ControlError::new("PROFILE_KEY_INVALID"));
        }
        let reason = reason.trim();
        if reason.is_empty() || reason.len() > 1024 {
            return Err(ControlError::new("PROFILE_THAW_REASON_REQUIRED"));
        }
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let previous: Option<(u64, Option<String>, bool)> = tx
            .query_row(
                "SELECT version,freeze_reason,frozen FROM online_profiles WHERE profile_key=?",
                [profile_key],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(db_error)?;
        let dimension_frozen: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM profile_dimension_freezes WHERE profile_key=? AND frozen=1)",
                [profile_key],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        let Some((version, freeze_reason, memory_frozen)) = previous else {
            return Err(ControlError::new("PROFILE_NOT_FOUND"));
        };
        if !memory_frozen && !dimension_frozen {
            return Err(ControlError::new("PROFILE_NOT_FROZEN"));
        }
        let new_version = version.saturating_add(1);
        tx.execute(
            "UPDATE online_profiles SET frozen=0,freeze_reason=NULL,low_windows=0,canary_target_memory_bytes=NULL,canary_remaining=0,version=?,updated_at_ms=? WHERE profile_key=?",
            params![new_version, now, profile_key],
        )
        .map_err(db_error)?;
        // Thaw clears every dimension freeze for the profile, not only the
        // memory freeze mirrored in online_profiles.
        tx.execute(
            "UPDATE profile_dimension_freezes SET frozen=0,freeze_reason=NULL,updated_at_ms=? WHERE profile_key=?",
            params![now, profile_key],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO online_profile_audit(profile_key,action,actor,reason,details,created_at_ms) VALUES(?,'thaw',?,?,?,?)",
            params![profile_key, format!("unix:uid={uid}"), reason, encode(&json!({"previous_freeze_reason":freeze_reason,"new_version":new_version}))?, now],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(new_version)
    }

    fn warm_resources(&mut self, request: &Value, now: u64) -> Result<Value> {
        preparation::warm(&mut self.db, request, now)
    }
    fn warmup_status(&self, intent: &str) -> Result<Value> {
        preparation::warmup_status(&self.db, intent)
    }
    fn prepare_waiting(&mut self, now: u64) -> Result<()> {
        preparation::assign(&mut self.db, now)
    }
    fn preparation_commands(&self, worker: &str) -> Result<Vec<(Value, bool)>> {
        preparation::commands(&self.db, worker)
    }
    fn report_preparation(&mut self, worker: &str, report: &Value, now: u64) -> Result<()> {
        preparation::report(&self.db, worker, report, now)
    }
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
        retention::snapshot(&self.db, now, false)
    }
    fn result_retention_snapshot(
        &self,
        now: u64,
    ) -> Result<crate::domain::retention::RetentionSnapshot> {
        retention::snapshot(&self.db, now, true)
    }
    fn result_files_expires_at(&self, episode: &str, attempt: u64) -> Result<Option<u64>> {
        result_storage::expires(&self.db, episode, attempt)
    }
    fn record_reclaimed_file(&self, reference: &Value) -> Result<()> {
        self.db
            .execute(
                "UPDATE attempt_files SET reclaimed=1 WHERE json_extract(reference,'$.digest')=?",
                [string(reference, "digest")?],
            )
            .map_err(db_error)?;
        Ok(())
    }
    fn reserve_attempt_file(&mut self, worker: &str, request: &Value) -> Result<()> {
        self.file_dispatch(worker, request)?;
        result_storage::reserve(&mut self.db, request)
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
        let (online_profiles, frozen_profiles): (u64, u64) = tx
            .query_row(
                "SELECT COUNT(*),COALESCE(SUM(frozen=1),0) FROM online_profiles",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .map_err(db_error)?;
        let estimate_sources = tx.prepare("SELECT COALESCE(json_extract(payload,'$.scheduling_estimate.source'),'unknown'),COUNT(*) FROM dispatches GROUP BY 1")
            .map_err(db_error)?
            .query_map([], |row| Ok((row.get::<_,String>(0)?,row.get::<_,u64>(1)?)))
            .map_err(db_error)?
            .collect::<std::result::Result<std::collections::BTreeMap<_,_>,_>>()
            .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(crate::domain::monitoring::SchedulingMetrics {
            episodes,
            registered_workers,
            reserved_attempts,
            pending_cleanup,
            shadow_gate: self.shadow_gate_status()?,
            online_profiles,
            frozen_profiles,
            estimate_sources,
        })
    }

    fn shadow_gate_status(&self) -> Result<crate::domain::monitoring::ShadowGateStatus> {
        let tx = self.db.unchecked_transaction().map_err(db_error)?;
        let status = shadow_gate_status_in(&tx)?;
        tx.commit().map_err(db_error)?;
        Ok(status)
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
        let run = &batch["run_spec"];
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
            "SELECT count(*) FROM episodes WHERE state IN ('queued','dispatched','cancel_requested','pause_requested','resuming')",
            [], |r| r.get(0),
        ).map_err(db_error)?;
        let added = uenv_contracts::array(batch, "episodes")?
            .len()
            .saturating_sub(plans.len());
        let queue_limit =
            if run.get("execution_kind").and_then(Value::as_str) == Some("instance_interaction") {
                self.capacity.min(self.instance_capacity)
            } else {
                self.capacity
            };
        if queued.saturating_add(added) > queue_limit {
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
        let queued:usize=tx.query_row("SELECT count(*) FROM episodes WHERE state IN ('queued','dispatched','cancel_requested','pause_requested','resuming')",[],|r|r.get(0)).map_err(db_error)?;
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
                let queue_limit = if run.get("execution_kind").and_then(Value::as_str)
                    == Some("instance_interaction")
                {
                    self.capacity.min(self.instance_capacity)
                } else {
                    self.capacity
                };
                if queued.saturating_add(added) > queue_limit {
                    return Err(ControlError::retryable("QUEUE_CAPACITY_EXCEEDED"));
                }
                quota::admission(&tx, run_id, 1)?;
                let plan = resolve(episode, run)?;
                schema.validate("ExecutionPlan", &plan)?;
                validate_execution_plan(&plan, schema)?;
                tx.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state) VALUES(?,?,?,?,?,'queued')",
                    params![id,request_id,run_id,encode(episode)?,encode(&plan)?]).map_err(db_error)?;
            }
            ids.push(id);
        }
        let receipt = json!({"batch_id":batch_id,"episode_ids":ids});
        management::index_run(
            &tx,
            run_id,
            Some(uenv_common::ports::SystemClock.unix_time_ms()),
        )?;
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
        let dispatch = dispatch_in(
            &tx,
            episode_id,
            worker,
            epoch,
            now,
            lease_ms,
            None,
            "execution_resources",
            0,
            None,
            true,
        )?;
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
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let snapshots = worker_snapshots_in(&tx)?;
        let dispatch = reserve_in(
            &tx, episode_id, &snapshots, strategy, false, false, 0.0, epoch, now, lease_ms,
        )?;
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
        let same_platform = old.as_ref().is_some_and(|raw| {
            let mut previous = decode(raw.clone()).unwrap_or(Value::Null);
            let mut current = worker.clone();
            if let Some(value) = previous.as_object_mut() {
                value.remove("instance_id");
            }
            if let Some(value) = current.as_object_mut() {
                value.remove("instance_id");
            }
            previous == current
        });
        if old.is_some() && !same_platform {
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
        // Validates Worker self-reported slot ledger only. Dynamic estimate
        // admission no longer uses these fields; Workers may still advertise
        // capacity/available_slots for metrics and static-mode compatibility.
        if u64_field(hb, "available_slots")? > u64_field(&worker, "capacity")? {
            return Err(ControlError::new("INVALID_REPORTED_CAPACITY"));
        }
        if let Some(available) = hb.get("available_resources") {
            for field in ["memory_bytes", "disk_bytes"] {
                if let Some(value) = available.get(field).and_then(Value::as_u64)
                    && value > u64_field(&worker["resource_capacity"], field)?
                {
                    return Err(ControlError::new("INVALID_REPORTED_RESOURCE_CAPACITY"));
                }
            }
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
                "available_resources",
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
        self.db.query_row("SELECT MIN(CASE WHEN r.not_before_ms>? THEN MIN(r.not_before_ms,json_extract(e.plan,'$.deadline_at_ms')) ELSE json_extract(e.plan,'$.deadline_at_ms') END) FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id WHERE e.state IN ('queued','dispatched','cancel_requested','pause_requested','paused','resuming')",[now],|r|r.get(0)).map_err(db_error)
    }
    fn reserve_waiting(
        &mut self,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        resource_estimate: bool,
        resource_shadow: bool,
        exploration_reserve_ratio: f64,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<()> {
        // One consistent capacity snapshot per transaction. Reservations below
        // update this local view; no cache survives commit or a competing writer.
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let ids: Vec<String> = {
            let mut q = tx.prepare("SELECT episode_id FROM (SELECT e.episode_id,e.rowid AS sequence,ROW_NUMBER() OVER(PARTITION BY COALESCE(json_extract(m.registration,'$.workspace_id'),'') ORDER BY e.rowid) AS position,COALESCE(t.turn,0) AS turn FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id LEFT JOIN managed_records m ON m.kind='run' AND m.id=e.run_id LEFT JOIN workspace_turns t ON t.workspace_id=COALESCE(json_extract(m.registration,'$.workspace_id'),'') WHERE e.state IN ('queued','resuming') AND COALESCE(r.not_before_ms,0)<=? AND json_extract(e.plan,'$.deadline_at_ms')>?) ORDER BY position,turn,sequence").map_err(db_error)?;
            q.query_map(params![now, now], |r| r.get(0))
                .map_err(db_error)?
                .collect::<std::result::Result<_, _>>()
                .map_err(db_error)?
        };
        if ids.is_empty() {
            return Ok(());
        }
        let mut snapshots = worker_snapshots_in(&tx)?;
        for id in ids {
            let mut admits = false;
            for snapshot in &snapshots {
                if let Some(capacity) =
                    crate::domain::worker_capacity::current_capacity(snapshot, now)?
                {
                    admits |= if resource_estimate {
                        // Estimate mode: any ready Worker may still fit by
                        // residual resources; do not stop on slot exhaustion.
                        true
                    } else {
                        capacity.effective_load < u64_field(capacity.registration, "capacity")?
                    };
                }
            }
            if !admits {
                break;
            }
            if let Some(dispatch) = reserve_in(
                &tx,
                &id,
                &snapshots,
                strategy,
                resource_estimate,
                resource_shadow,
                exploration_reserve_ratio,
                epoch,
                now,
                lease_ms,
            )? {
                let snapshot = snapshots
                    .iter_mut()
                    .find(|s| s["registration"]["worker_id"] == dispatch["lease"]["worker_id"])
                    .unwrap();
                snapshot["known_leases"]
                    .as_array_mut()
                    .unwrap()
                    .push(dispatch["lease"]["lease_id"].clone());
                snapshot["reservations"]
                    .as_array_mut()
                    .unwrap()
                    .push(dispatch);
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
        if c.get("remote_cleanup_state").and_then(Value::as_str) == Some("orphan_pending") {
            if c.get("local_cleanup_completed").and_then(Value::as_bool) != Some(true) {
                return Err(ControlError::new("LOCAL_CLEANUP_NOT_COMPLETED"));
            }
            let orphan_id = string(c, "orphan_id")?;
            tx.execute(
                "INSERT INTO instance_orphan_projections(episode_id,attempt_id,orphan_id,remote_cleanup_state,updated_at_ms) VALUES(?,?,?,?,?) ON CONFLICT(episode_id,attempt_id) DO UPDATE SET orphan_id=excluded.orphan_id,remote_cleanup_state=excluded.remote_cleanup_state,updated_at_ms=excluded.updated_at_ms",
                params![id, attempt, orphan_id, "orphan_pending", now],
            ).map_err(db_error)?;
            tx.commit().map_err(db_error)?;
            return Ok(true);
        }
        let changed=tx.execute("UPDATE dispatches SET released_at_ms=? WHERE episode_id=? AND attempt_id=? AND released_at_ms IS NULL",params![now,id,attempt]).map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(changed > 0)
    }
    fn report_instance_state(&mut self, worker_id: &str, r: &Value, now: u64) -> Result<()> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let id = string(r, "episode_id")?;
        let attempt = u64_field(r, "attempt_id")?;
        let (owner, lease): (String, String) = tx
            .query_row(
                "SELECT worker_id, payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?
            .ok_or_else(|| ControlError::new("INSTANCE_DISPATCH_NOT_ACTIVE"))?;
        if owner != worker_id || decode(lease)?["lease"] != r["lease"] {
            return Err(ControlError::new("INSTANCE_LEASE_MISMATCH"));
        }
        tx.execute(
            "INSERT INTO instance_state_reports(episode_id,attempt_id,state,error,updated_at_ms) VALUES(?,?,?,?,?) ON CONFLICT(episode_id,attempt_id) DO UPDATE SET state=excluded.state,error=excluded.error,updated_at_ms=excluded.updated_at_ms",
            params![id, attempt, string(r, "state")?, r.get("error").and_then(Value::as_str), now.max(u64_field(r, "updated_at_ms")?)],
        ).map_err(db_error)?;
        tx.commit().map_err(db_error)
    }
    fn report_instance_operation(&mut self, worker_id: &str, r: &Value, now: u64) -> Result<()> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let id = string(r, "episode_id")?;
        let attempt = u64_field(r, "attempt_id")?;
        let (owner, lease): (String, String) = tx
            .query_row(
                "SELECT worker_id, payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![id, attempt],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?
            .ok_or_else(|| ControlError::new("INSTANCE_DISPATCH_NOT_ACTIVE"))?;
        if owner != worker_id || decode(lease)?["lease"] != r["lease"] {
            return Err(ControlError::new("INSTANCE_LEASE_MISMATCH"));
        }
        let response = r.get("response").map(encode).transpose()?;
        tx.execute(
            "INSERT INTO instance_operation_reports(episode_id,attempt_id,operation_id,state,response,updated_at_ms) VALUES(?,?,?,?,?,?) ON CONFLICT(episode_id,attempt_id,operation_id) DO UPDATE SET state=excluded.state,response=excluded.response,updated_at_ms=excluded.updated_at_ms",
            params![id, attempt, string(r, "operation_id")?, string(r, "state")?, response, now.max(u64_field(r, "updated_at_ms")?)],
        ).map_err(db_error)?;
        tx.commit().map_err(db_error)
    }
    fn instance_state_projection(
        &self,
        episode_id: &str,
        attempt_id: u64,
    ) -> Result<Option<Value>> {
        self.db.query_row(
            "SELECT state,error,updated_at_ms FROM instance_state_reports WHERE episode_id=? AND attempt_id=?",
            params![episode_id, attempt_id],
            |row| {
                let state: String = row.get(0)?;
                let error: Option<String> = row.get(1)?;
                let updated: u64 = row.get(2)?;
                let mut value = json!({"episode_id":episode_id,"state":state,"updated_at_ms":updated});
                if let Some(error) = error { value["error"] = json!(error); }
                Ok(value)
            },
        ).optional().map_err(db_error)
    }
    fn instance_operation_projection(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
    ) -> Result<Option<Value>> {
        self.db.query_row(
            "SELECT state,response,updated_at_ms FROM instance_operation_reports WHERE episode_id=? AND attempt_id=? AND operation_id=?",
            params![episode_id, attempt_id, operation_id],
            |row| {
                let state: String = row.get(0)?;
                let response: Option<String> = row.get(1)?;
                let updated: u64 = row.get(2)?;
                let response = response.map(|v| serde_json::from_str(&v).unwrap_or(Value::Null)).unwrap_or(Value::Null);
                Ok(json!({"operation_id":operation_id,"state":state,"response":response,"updated_at_ms":updated}))
            },
        ).optional().map_err(db_error)
    }
    fn acquire_model_permit(
        &mut self,
        worker_id: &str,
        request: &Value,
        hard_limit: u64,
        now: u64,
    ) -> Result<Value> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let episode_id = string(request, "episode_id")?;
        let attempt_id = u64_field(request, "attempt_id")?;
        let service_id = string(request, "service_id")?;
        let request_id = string(request, "request_id")?;
        let lease_id = string(&request["lease"], "lease_id")?;
        let request_timeout_ms = u64_field(request, "request_timeout_ms")?;
        let dispatch: Option<(String, String)> = tx
            .query_row(
                "SELECT worker_id,payload FROM dispatches WHERE episode_id=? AND attempt_id=?",
                params![episode_id, attempt_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        let Some((owner, raw_dispatch)) = dispatch else {
            return Err(ControlError::new("MODEL_PERMIT_ATTEMPT_UNKNOWN"));
        };
        let dispatch = decode(raw_dispatch)?;
        let plan = &dispatch["plan"];
        if owner != worker_id
            || dispatch["lease"] != request["lease"]
            || string(plan, "episode_id")? != episode_id
            || u64_field(plan, "attempt_id")? != attempt_id
            || string(&plan["model"], "model_service_id")? != service_id
        {
            return Err(ControlError::new("MODEL_PERMIT_OWNERSHIP_MISMATCH"));
        }
        let state: String = tx
            .query_row(
                "SELECT state FROM episodes WHERE episode_id=?",
                [episode_id],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        if state != "dispatched" {
            return Err(ControlError::new("MODEL_ADMISSION_ATTEMPT_NOT_ACTIVE"));
        }
        let lease_expiry = u64_field(&dispatch["lease"], "expires_at_ms")?;
        let deadline = u64_field(plan, "deadline_at_ms")?;
        let remaining = deadline.saturating_sub(now);
        if lease_expiry <= now {
            return Err(ControlError::new("STALE_LEASE"));
        }
        if request_timeout_ms == 0 || request_timeout_ms > remaining {
            return Err(ControlError::new("MODEL_REQUEST_TIMEOUT_EXCEEDS_DEADLINE"));
        }
        if request_timeout_ms > lease_expiry.saturating_sub(now) {
            return Err(ControlError::new("MODEL_REQUEST_TIMEOUT_EXCEEDS_LEASE"));
        }

        let existing: Option<(String, String, u64, Option<u64>, String)> = tx
            .query_row(
                "SELECT permit_id,service_id,expires_at_ms,released_at_ms,lease_id FROM model_permits WHERE request_id=?",
                [request_id],
                |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?)),
            )
            .optional()
            .map_err(db_error)?;
        if let Some((permit_id, old_service, expiry, released, old_lease)) = existing {
            if old_service != service_id || old_lease != lease_id {
                return Err(ControlError::new("MODEL_PERMIT_REQUEST_ID_CONFLICT"));
            }
            if released.is_some() || expiry <= now {
                return Err(ControlError::new("MODEL_PERMIT_REQUEST_ALREADY_SETTLED"));
            }
            tx.commit().map_err(db_error)?;
            return Ok(json!({"granted":true,"permit_id":permit_id,"expires_at_ms":expiry}));
        }

        tx.execute(
            "INSERT OR IGNORE INTO model_service_admission(service_id,soft_limit,success_count,updated_at_ms) VALUES(?,1,0,?)",
            params![service_id, now],
        ).map_err(db_error)?;

        let cooldown: Option<u64> = tx
            .query_row(
                "SELECT until_ms FROM model_service_cooldowns WHERE service_id=? AND until_ms>?",
                params![service_id, now],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(until_ms) = cooldown {
            tx.commit().map_err(db_error)?;
            return Ok(json!({"granted":false,"retry_after_ms":until_ms.saturating_sub(now)}));
        }

        // Keep a bounded audit/idempotency window. The dispatch lease and active
        // episode checks above independently fence every older request.
        tx.execute(
            "DELETE FROM model_permits WHERE expires_at_ms < ?",
            [now.saturating_sub(30 * 24 * 60 * 60 * 1000)],
        )
        .map_err(db_error)?;
        let active: u64 = tx
            .query_row(
                "SELECT COUNT(*) FROM model_permits WHERE service_id=? AND released_at_ms IS NULL AND expires_at_ms>?",
                params![service_id, now],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        let configured_soft: u64 = tx
            .query_row(
                "SELECT soft_limit FROM model_service_admission WHERE service_id=?",
                [service_id],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        let soft_limit = configured_soft.clamp(1, hard_limit);
        if active >= soft_limit {
            let next_expiry: Option<u64> = tx
                .query_row(
                    "SELECT MIN(expires_at_ms) FROM model_permits WHERE service_id=? AND released_at_ms IS NULL AND expires_at_ms>?",
                    params![service_id, now],
                    |row| row.get(0),
                )
                .map_err(db_error)?;
            let retry_after = next_expiry
                .map(|expiry| expiry.saturating_sub(now).clamp(1, 1000))
                .unwrap_or(1000);
            tx.commit().map_err(db_error)?;
            return Ok(json!({"granted":false,"retry_after_ms":retry_after}));
        }
        let expires_at_ms = now
            .saturating_add(request_timeout_ms)
            .saturating_add(30_000)
            .min(deadline.saturating_add(30_000))
            .min(lease_expiry);
        if expires_at_ms <= now {
            return Err(ControlError::new("MODEL_PERMIT_TTL_INVALID"));
        }
        let permit_id = uuid::Uuid::new_v4().to_string();
        tx.execute(
            "INSERT INTO model_permits(request_id,permit_id,service_id,episode_id,attempt_id,worker_id,lease_id,expires_at_ms) VALUES(?,?,?,?,?,?,?,?)",
            params![request_id,permit_id,service_id,episode_id,attempt_id,worker_id,lease_id,expires_at_ms],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(json!({"granted":true,"permit_id":permit_id,"expires_at_ms":expires_at_ms}))
    }
    fn release_model_permit(
        &mut self,
        worker_id: &str,
        request: &Value,
        hard_limit: u64,
        now: u64,
    ) -> Result<bool> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let request_id = string(request, "request_id")?;
        let stored: Option<(String, String, String, u64, String, String, Option<u64>)> = tx
            .query_row(
                "SELECT permit_id,service_id,episode_id,attempt_id,worker_id,lease_id,released_at_ms FROM model_permits WHERE request_id=?",
                [request_id],
                |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?,row.get(5)?,row.get(6)?)),
            )
            .optional()
            .map_err(db_error)?;
        let Some((permit_id, service_id, episode_id, attempt_id, owner, lease_id, released)) =
            stored
        else {
            return Err(ControlError::new("MODEL_PERMIT_NOT_FOUND"));
        };
        if permit_id != string(request, "permit_id")?
            || service_id != string(request, "service_id")?
            || episode_id != string(request, "episode_id")?
            || attempt_id != u64_field(request, "attempt_id")?
            || owner != worker_id
            || lease_id != string(&request["lease"], "lease_id")?
        {
            return Err(ControlError::new("MODEL_PERMIT_RELEASE_MISMATCH"));
        }
        if released.is_some() {
            tx.commit().map_err(db_error)?;
            return Ok(false);
        }
        tx.execute(
            "UPDATE model_permits SET released_at_ms=?,outcome=? WHERE request_id=? AND released_at_ms IS NULL",
            params![now,string(request,"outcome")?,request_id],
        )
        .map_err(db_error)?;
        let (soft_limit, success_count): (u64, u64) = tx
            .query_row(
                "SELECT soft_limit,success_count FROM model_service_admission WHERE service_id=?",
                [service_id.as_str()],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?
            .unwrap_or((1, 0));
        if request.get("capacity_signal").and_then(Value::as_str) == Some("rate_limited") {
            let reduced_limit = ((soft_limit.saturating_add(1)) / 2).max(1);
            tx.execute(
                "INSERT INTO model_service_admission(service_id,soft_limit,success_count,updated_at_ms) VALUES(?,?,0,?) ON CONFLICT(service_id) DO UPDATE SET soft_limit=excluded.soft_limit,success_count=0,updated_at_ms=excluded.updated_at_ms",
                params![service_id,reduced_limit,now],
            ).map_err(db_error)?;
            let retry_after_ms = request
                .get("retry_after_ms")
                .and_then(Value::as_u64)
                .unwrap_or(0);
            if retry_after_ms > 0 {
                let until_ms = now.saturating_add(retry_after_ms).min(i64::MAX as u64);
                tx.execute(
                    "INSERT INTO model_service_cooldowns(service_id,until_ms,signal,updated_at_ms) VALUES(?,?,?,?) ON CONFLICT(service_id) DO UPDATE SET until_ms=MAX(until_ms,excluded.until_ms),signal=excluded.signal,updated_at_ms=excluded.updated_at_ms",
                    params![service_id,until_ms,"rate_limited",now],
                ).map_err(db_error)?;
            }
        } else if string(request, "outcome")? == "completed" {
            let successes = success_count.saturating_add(1);
            let (next_limit, next_successes) = if successes >= 10 {
                (soft_limit.saturating_add(1).min(hard_limit).max(1), 0)
            } else {
                (soft_limit.clamp(1, hard_limit), successes)
            };
            tx.execute(
                "INSERT INTO model_service_admission(service_id,soft_limit,success_count,updated_at_ms) VALUES(?,?,?,?) ON CONFLICT(service_id) DO UPDATE SET soft_limit=excluded.soft_limit,success_count=excluded.success_count,updated_at_ms=excluded.updated_at_ms",
                params![service_id,next_limit,next_successes,now],
            ).map_err(db_error)?;
        }
        tx.commit().map_err(db_error)?;
        Ok(true)
    }
    fn accept_result(&mut self, report: &Value, schema: &ContractSchema, now: u64) -> Result<()> {
        let (normalized_report, invalid_telemetry) = normalize_resource_telemetry(report, schema);
        let report = &normalized_report;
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
        let previous_value = previous
            .as_ref()
            .map(|raw| decode(raw.clone()))
            .transpose()?;
        // Deadline/cancel can close the episode before Worker finishes. The same
        // lease may still deliver cleanup (and heal a terminal row that never
        // received a result). Do not reopen or emit a second notification when a
        // terminal result is already published.
        let server_closed = matches!(state.as_str(), "timeout" | "cancelled")
            && previous_value.as_ref().is_none_or(|value| {
                value["error"]["code"] == "WORKER_RESULT_TIMEOUT"
                    || value["cleanup_status"] == "pending"
            });
        if let Some(previous) = previous_value.as_ref().filter(|_| !server_closed) {
            return if uenv_contracts::same_json(previous, result)? {
                Ok(())
            } else {
                Err(ControlError::new("RESULT_ALREADY_ACCEPTED"))
            };
        }
        // Exact saved lease fences result ownership. Expiry prevents new
        // admission; it must not discard an already running attempt's cleanup
        // report merely because the network or cleanup finished after expiry.
        if state != "dispatched"
            && state != "cancel_requested"
            && state != "pause_requested"
            && !server_closed
        {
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
            if previous_value.is_none() {
                let mut terminal = result.clone();
                if state == "cancelled" {
                    terminal["execution_status"] = json!("cancelled");
                }
                let encoded = encode(&terminal)?;
                tx.execute(
                    "UPDATE episodes SET result=? WHERE episode_id=? AND result IS NULL",
                    params![encoded, episode_id],
                )
                .map_err(db_error)?;
                let notified: i64 = tx
                    .query_row(
                        "SELECT count(*) FROM notifications WHERE episode_id=?",
                        [episode_id],
                        |row| row.get(0),
                    )
                    .map_err(db_error)?;
                if notified == 0 {
                    tx.execute(
                        "INSERT INTO notifications(episode_id,payload) VALUES(?,?)",
                        params![episode_id, encoded],
                    )
                    .map_err(db_error)?;
                }
            }
            return tx.commit().map_err(db_error);
        }
        record_memory_sample(&tx, &plan, result, now, invalid_telemetry)?;
        if result["execution_status"] == "paused" && state != "cancel_requested" {
            // Not a terminal state: persist the committed checkpoint and park
            // the episode. No notification is published; ResumeEpisode (or a
            // cancel) decides what happens next. A racing cancel wins and the
            // result falls through to the cancelled conversion below.
            let checkpoint = result
                .get("checkpoint")
                .cloned()
                .ok_or_else(|| ControlError::new("PAUSED_RESULT_MISSING_CHECKPOINT"))?;
            tx.execute(
                "UPDATE episodes SET state='paused',checkpoint=?,lease=NULL,worker_id=NULL,result=NULL WHERE episode_id=?",
                params![encode(&checkpoint)?, episode_id],
            )
            .map_err(db_error)?;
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
        // Attempt IDs fence every dispatch, including successful pauses.
        // Only actual failed executions consume the failure-retry policy.
        let failed_attempts: u64 = tx.query_row(
            "SELECT COUNT(*) FROM attempts WHERE episode_id=? AND json_extract(result,'$.execution_status')='failed'",
            [episode_id], |row| row.get(0),
        ).map_err(db_error)?;
        let delay = u64_field(retry, "initial_backoff_ms")?
            .saturating_mul(2_u64.saturating_pow(failed_attempts.saturating_sub(1).min(63) as u32))
            .min(u64_field(retry, "max_backoff_ms")?);
        if state == "dispatched"
            && result["execution_status"] == "failed"
            && result["error"]["retryable"] == true
            && result["cleanup_status"] == "completed"
            && failed_attempts < u64_field(retry, "max_attempts")?
            && now.saturating_add(delay) < u64_field(&plan, "deadline_at_ms")?
        {
            let next = crate::application::plan::retry_execution_plan(
                &plan,
                schema,
                failed_attempts,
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
            let mut q=tx.prepare("SELECT plan FROM episodes WHERE state IN ('queued','dispatched','cancel_requested','pause_requested','paused','resuming') AND json_extract(plan,'$.deadline_at_ms')<=?").map_err(db_error)?;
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
            let mut result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"execution_status":"timeout","cleanup_status":"completed","finished_at_ms":now,"usage":usage,"error":{"code":"QUEUE_TIMEOUT","phase":"queue","message":"Deadline reached before dispatch","retryable":false}});
            if state == "queued" {
                if let Some(code) = preparation::failure(&tx, id)? {
                    result["error"]["code"] = json!(code);
                    result["error"]["message"] =
                        json!("Resource preparation failed before the queue deadline");
                }
            }
            if plan["execution_kind"] == "instance_interaction" {
                result["execution_kind"] = json!("instance_interaction");
            } else {
                result["dataset"] = plan["task"]["dataset"].clone();
                result["sample_id"] = plan["task"]["sample_id"].clone();
            }
            if !matches!(state.as_str(), "queued" | "paused" | "resuming") {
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
                "UPDATE episodes SET state=?,result=?,checkpoint=NULL WHERE episode_id=?",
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
        let mut q=self.db.prepare("SELECT e.episode_id FROM episodes e LEFT JOIN retry_delays r ON r.episode_id=e.episode_id WHERE e.state IN ('queued','resuming') AND COALESCE(r.not_before_ms,0)<=? ORDER BY e.rowid LIMIT ?").map_err(db_error)?;
        q.query_map(params![now, limit as u64], |r| r.get(0))
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)
    }
    fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool, bool)>> {
        let mut q=self.db.prepare("SELECT d.payload,e.state FROM dispatches d JOIN episodes e ON e.episode_id=d.episode_id WHERE d.worker_id=? AND d.released_at_ms IS NULL AND (e.state IN ('dispatched','cancel_requested','pause_requested') OR json_extract(e.result,'$.error.code')='WORKER_RESULT_TIMEOUT') AND d.attempt_id=json_extract(e.plan,'$.attempt_id')").map_err(db_error)?;
        q.query_map([worker_id], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })
        .map_err(db_error)?
        .map(|row| {
            let (raw, state) = row.map_err(db_error)?;
            Ok((
                decode(raw)?,
                // Abort semantics: anything no longer normally dispatched
                // (cancel requested, or a terminal row kept for late
                // evidence) must never execute again. A pause request is
                // delivered separately and is not an abort.
                state != "dispatched" && state != "pause_requested",
                state == "pause_requested",
            ))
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
        self.reserve_attempt_file(worker_id, request)?;
        self.db
            .execute(
                "UPDATE attempt_files SET uploaded=1 WHERE episode_id=? AND attempt_id=? AND reference=? AND reclaimed=0",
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
            .prepare("SELECT reference FROM attempt_files WHERE episode_id=? AND attempt_id=? AND uploaded=1 AND reclaimed=0")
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
            let result = decode(payload)?;
            let expires = result_storage::expires(
                &self.db,
                string(&result, "episode_id")?,
                u64_field(&result, "attempt_id")?,
            )?;
            let mut event = json!({"sequence":sequence,"result":result});
            if let Some(expires) = expires {
                event["files_expires_at_ms"] = json!(expires);
            }
            Ok(event)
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
    fn pause_episode(&mut self, request: &Value, _now: u64) -> Result<()> {
        let episode_id = string(request, "episode_id")?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let state: Option<String> = tx
            .query_row(
                "SELECT state FROM episodes WHERE episode_id=?",
                [episode_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?;
        if matches!(state.as_deref(), Some("dispatched" | "pause_requested")) {
            let plan: String = tx
                .query_row(
                    "SELECT plan FROM episodes WHERE episode_id=?",
                    [episode_id],
                    |row| row.get(0),
                )
                .map_err(db_error)?;
            uenv_common::validation::validate_checkpoint_execution(&decode(plan)?)?;
        }
        match state.as_deref() {
            Some("dispatched") => {
                let registration: Option<String> = tx.query_row(
                    "SELECT w.registration FROM episodes e JOIN workers w ON w.worker_id=e.worker_id WHERE e.episode_id=?",
                    [episode_id], |row| row.get(0),
                ).optional().map_err(db_error)?;
                if !registration
                    .map(decode)
                    .transpose()?
                    .as_ref()
                    .is_some_and(crate::domain::worker_capacity::checkpoint_supported)
                {
                    return Err(ControlError::new("WORKER_CHECKPOINT_UNSUPPORTED"));
                }
                tx.execute(
                    "UPDATE episodes SET state='pause_requested' WHERE episode_id=?",
                    [episode_id],
                )
                .map_err(db_error)?;
            }
            // Repeating a pause request is a no-op, mirroring cancel.
            Some("pause_requested") | Some("paused") => {}
            Some(_) => return Err(ControlError::new("EPISODE_NOT_RUNNING")),
            None => return Err(ControlError::new("EPISODE_NOT_FOUND")),
        }
        tx.commit().map_err(db_error)
    }
    fn paused_checkpoint(&self, episode_id: &str) -> Result<Value> {
        let raw: Option<String> = self
            .db
            .query_row(
                "SELECT checkpoint FROM episodes WHERE episode_id=? AND state='paused'",
                [episode_id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?
            .flatten();
        raw.map(decode)
            .transpose()?
            .ok_or_else(|| ControlError::new("EPISODE_NOT_PAUSED"))
    }
    fn resume_episode(
        &mut self,
        episode_id: &str,
        state: &Value,
        schema: &ContractSchema,
        now: u64,
    ) -> Result<()> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        let (plan_raw, checkpoint_raw, state_db): (String, Option<String>, String) = tx
            .query_row(
                "SELECT plan,checkpoint,state FROM episodes WHERE episode_id=?",
                [episode_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .map_err(db_error)?;
        if state_db != "paused" {
            return Err(ControlError::new("EPISODE_NOT_PAUSED"));
        }
        let manifest = checkpoint_raw
            .map(decode)
            .transpose()?
            .ok_or_else(|| ControlError::new("EPISODE_NOT_PAUSED"))?;
        let plan = decode(plan_raw)?;
        let run_id = string(&plan, "run_id")?;
        let cancelled: bool = tx
            .query_row(
                "SELECT cancellation_requested FROM runs WHERE run_id=?",
                [run_id],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        if cancelled {
            return Err(ControlError::new("RUN_CANCELLED"));
        }
        if u64_field(&plan, "deadline_at_ms")? <= now {
            return Err(ControlError::new("EPISODE_TIMEOUT"));
        }
        let queued: usize = tx.query_row("SELECT count(*) FROM episodes WHERE state IN ('queued','dispatched','cancel_requested','pause_requested','resuming')", [], |row| row.get(0)).map_err(db_error)?;
        if queued >= self.capacity {
            return Err(ControlError::retryable("QUEUE_CAPACITY_EXCEEDED"));
        }
        quota::admission(&tx, run_id, 1)?;
        let resume = json!({"manifest": manifest, "state": state});
        let next = crate::application::plan::resume_execution_plan(&plan, &resume, schema)?;
        tx.execute(
            "UPDATE episodes SET plan=?,state='resuming',checkpoint=NULL,lease=NULL,worker_id=NULL,result=NULL WHERE episode_id=?",
            params![encode(&next)?, episode_id],
        )
        .map_err(db_error)?;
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
            let mut q = tx.prepare("SELECT episode_id,state,plan FROM episodes WHERE run_id=? AND state IN ('queued','dispatched','pause_requested','paused','resuming')").map_err(db_error)?;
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
            .query_row("SELECT spec FROM runs WHERE run_id=?", [run_id], |row| {
                row.get(0)
            })
            .optional()
            .map_err(db_error)?;
        let spec = record.ok_or_else(|| ControlError::new("RUN_NOT_FOUND"))?;
        decode(spec)
    }

    fn bind_run_owner(&mut self, run_id: &str, principal: &str) -> Result<()> {
        if principal.is_empty() {
            return Err(ControlError::new("INVALID_RUN_OWNER"));
        }
        self.db
            .execute(
                "INSERT INTO run_owners(run_id,principal) VALUES(?,?) ON CONFLICT(run_id) DO UPDATE SET principal=excluded.principal WHERE run_owners.principal=excluded.principal",
                params![run_id, principal],
            )
            .map_err(db_error)?;
        let owner: String = self
            .db
            .query_row(
                "SELECT principal FROM run_owners WHERE run_id=?",
                [run_id],
                |row| row.get(0),
            )
            .map_err(db_error)?;
        if owner != principal {
            return Err(ControlError::new("RUN_OWNER_CONFLICT"));
        }
        Ok(())
    }

    fn run_owner(&self, run_id: &str) -> Result<Option<String>> {
        self.db
            .query_row(
                "SELECT principal FROM run_owners WHERE run_id=?",
                [run_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)
    }

    fn episode_run_id(&self, episode_id: &str) -> Result<Option<String>> {
        self.db
            .query_row(
                "SELECT run_id FROM episodes WHERE episode_id=?",
                [episode_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)
    }

    fn active_dispatch(&self, episode_id: &str) -> Result<Option<Value>> {
        let dispatch: Option<(String, String)> = self
            .db
            .query_row(
                "SELECT worker_id,payload FROM dispatches WHERE episode_id=? AND released_at_ms IS NULL ORDER BY attempt_id DESC LIMIT 1",
                [episode_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        dispatch
            .map(|(worker_id, payload)| {
                let mut value = decode(payload)?;
                let registration = self
                    .worker_registration(&worker_id)?
                    .ok_or_else(|| ControlError::new("WORKER_NOT_REGISTERED"))?;
                value["worker"] = registration;
                value["worker_id"] = Value::String(worker_id);
                Ok(value)
            })
            .transpose()
    }

    fn worker_registration(&self, worker_id: &str) -> Result<Option<Value>> {
        let raw: Option<String> = self
            .db
            .query_row(
                "SELECT registration FROM workers WHERE worker_id=?",
                [worker_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(db_error)?;
        raw.map(decode).transpose()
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
            json!({"run_id":run_id, "cancellation_requested":cancellation_requested, "counts":counts, "preparation_counts":preparation::counts(&tx,run_id)?}),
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
    if matches!(state, "queued" | "paused" | "resuming") {
        let plan = decode(raw)?;
        let mut result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":now,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
        if plan["execution_kind"] == "instance_interaction" {
            result["execution_kind"] = json!("instance_interaction");
        } else {
            result["dataset"] = plan["task"]["dataset"].clone();
            result["sample_id"] = plan["task"]["sample_id"].clone();
        }
        let previous: Option<String> = tx.query_row(
            "SELECT result FROM attempts WHERE episode_id=? AND result IS NOT NULL ORDER BY attempt_id DESC LIMIT 1",
            [episode_id], |r| r.get(0),
        ).optional().map_err(db_error)?;
        if let Some(previous) = previous {
            result["usage"] = decode(previous)?["usage"].clone();
        }
        let encoded = encode(&result)?;
        tx.execute(
            "UPDATE episodes SET state='cancelled',result=?,checkpoint=NULL WHERE episode_id=?",
            params![encoded, episode_id],
        )
        .map_err(db_error)?;
        tx.execute(
            "INSERT INTO notifications(episode_id,payload) VALUES(?,?)",
            params![episode_id, encoded],
        )
        .map_err(db_error)?;
    } else if state == "dispatched" || state == "pause_requested" {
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
    scheduling_resources: Option<Value>,
    estimate_source: &'static str,
    profile_version: u64,
    shadow: Option<(Value, &'static str, u64)>,
    enforce_slot_capacity: bool,
) -> Result<Value> {
    let (plan, state): (String, String) = tx
        .query_row(
            "SELECT plan,state FROM episodes WHERE episode_id=?",
            [episode_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(db_error)?;
    if state != "queued" && state != "resuming" {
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
    // Business content is admitted by the preparation state in reserve_in and
    // by the Worker's immutable snapshot. Registration describes platform ability.
    if !crate::domain::resource_fit::compatible(worker, &plan) {
        return Err(ControlError::new("WORKER_CAPABILITY_MISMATCH"));
    }
    let worker_id = string(worker, "worker_id")?;
    let mut statement = tx
        .prepare("SELECT payload FROM dispatches WHERE worker_id=? AND released_at_ms IS NULL")
        .map_err(db_error)?;
    let active = statement
        .query_map([worker_id], |r| r.get::<_, String>(0))
        .map_err(db_error)?
        .map(|v| decode(v.map_err(db_error)?))
        .collect::<Result<Vec<_>>>()?;
    if enforce_slot_capacity && active.len() as u64 >= u64_field(worker, "capacity")? {
        return Err(ControlError::new("WORKER_CAPACITY_EXCEEDED"));
    }
    let proposed = scheduling_resources.unwrap_or_else(|| plan["backend"]["resources"].clone());
    let allocations = active
        .iter()
        .map(|d| {
            crate::domain::resource_fit::allocation(
                worker,
                &d["plan"],
                d.pointer("/scheduling_estimate/resources")
                    .unwrap_or(&d["plan"]["backend"]["resources"]),
            )
        })
        .chain([crate::domain::resource_fit::allocation(
            worker, &plan, &proposed,
        )])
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
    let mut dispatch = json!({"plan":plan,"lease":lease,"remaining_timeout_ms":remaining,"consumed_usage":usage,
        "scheduling_estimate":{"resources":proposed,"source":estimate_source,"profile_version":profile_version}});
    if !enforce_slot_capacity {
        dispatch["admission_mode"] = json!("resources");
    }
    if let Some((resources, source, version)) = shadow {
        dispatch["shadow_estimate"] =
            json!({"resources":resources,"source":source,"profile_version":version});
    }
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

fn shadow_gate_status_in(
    connection: &rusqlite::Connection,
) -> Result<crate::domain::monitoring::ShadowGateStatus> {
    let (observations, static_fit_candidates, false_rejects, selected_attempts, sampled_attempts, underestimates, storage_bytes): (u64,u64,u64,u64,u64,u64,u64) = connection.query_row(
        "SELECT COUNT(*),COALESCE(SUM(static_fit=1),0),COALESCE(SUM(static_fit=1 AND estimate_fit=0),0),COALESCE(SUM(selected=1),0),COALESCE(SUM(selected=1 AND actual_disposition='trusted' AND actual_memory_peak_bytes IS NOT NULL),0),COALESCE(SUM(selected=1 AND actual_disposition='trusted' AND actual_memory_peak_bytes>CAST(json_extract(estimate_resources,'$.memory_bytes') AS INTEGER)),0),COALESCE(SUM(length(static_resources)+length(estimate_resources)),0) FROM placement_shadow_observations",
        [],
        |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?,row.get(5)?,row.get(6)?)),
    ).map_err(db_error)?;
    let scheduling: Vec<u64> = connection
        .prepare("SELECT scheduling_us FROM placement_shadow_observations ORDER BY scheduling_us")
        .map_err(db_error)?
        .query_map([], |row| row.get(0))
        .map_err(db_error)?
        .collect::<std::result::Result<_, _>>()
        .map_err(db_error)?;
    let p95_scheduling_us = if scheduling.is_empty() {
        0
    } else {
        scheduling[(scheduling.len() * 95).div_ceil(100).saturating_sub(1)]
    };
    let frozen_profiles: u64 = connection
        .query_row(
            "SELECT COUNT(*) FROM online_profiles WHERE frozen=1",
            [],
            |row| row.get(0),
        )
        .map_err(db_error)?;
    let rejection_counts = |sql: &str| -> Result<std::collections::BTreeMap<String, u64>> {
        connection
            .prepare(sql)
            .map_err(db_error)?
            .query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?))
            })
            .map_err(db_error)?
            .collect::<std::result::Result<_, _>>()
            .map_err(db_error)
    };
    let static_rejections = rejection_counts(
        "SELECT static_rejection,COUNT(*) FROM placement_shadow_observations WHERE static_rejection IS NOT NULL GROUP BY static_rejection",
    )?;
    let estimate_rejections = rejection_counts(
        "SELECT estimate_rejection,COUNT(*) FROM placement_shadow_observations WHERE estimate_rejection IS NOT NULL AND clamp_only=0 GROUP BY estimate_rejection",
    )?;
    let clamp_only_rejections = rejection_counts(
        "SELECT estimate_rejection,COUNT(*) FROM placement_shadow_observations WHERE estimate_rejection IS NOT NULL AND clamp_only=1 GROUP BY estimate_rejection",
    )?;
    let sample_sufficient =
        sampled_attempts >= crate::domain::monitoring::SHADOW_GATE_MIN_SAMPLED_ATTEMPTS;
    let coverage_ok = selected_attempts > 0
        && sampled_attempts.saturating_mul(100)
            >= selected_attempts
                .saturating_mul(crate::domain::monitoring::SHADOW_GATE_MIN_COVERAGE_PERCENT);
    let false_rejects_ok = static_fit_candidates > 0
        && false_rejects.saturating_mul(100)
            <= static_fit_candidates
                .saturating_mul(crate::domain::monitoring::SHADOW_GATE_MAX_FALSE_REJECT_PERCENT);
    let underestimates_ok = sampled_attempts > 0
        && underestimates.saturating_mul(100)
            <= sampled_attempts
                .saturating_mul(crate::domain::monitoring::SHADOW_GATE_MAX_UNDERESTIMATE_PERCENT);
    let passed = sample_sufficient
        && coverage_ok
        && false_rejects_ok
        && underestimates_ok
        && observations <= crate::domain::monitoring::SHADOW_GATE_MAX_OBSERVATIONS
        && storage_bytes <= crate::domain::monitoring::SHADOW_GATE_MAX_STORAGE_BYTES
        && p95_scheduling_us <= crate::domain::monitoring::SHADOW_GATE_MAX_P95_SCHEDULING_US
        && frozen_profiles == 0;
    Ok(crate::domain::monitoring::ShadowGateStatus {
        observations,
        static_fit_candidates,
        false_rejects,
        selected_attempts,
        sampled_attempts,
        underestimates,
        storage_bytes,
        p95_scheduling_us,
        frozen_profiles,
        passed,
        static_rejections,
        estimate_rejections,
        clamp_only_rejections,
    })
}

fn estimate_in(
    tx: &rusqlite::Transaction<'_>,
    plan: &Value,
    enabled: bool,
) -> Result<crate::domain::resource_estimate::ResourceEstimate> {
    let instance = plan["execution_kind"] == "instance_interaction";
    let mut estimate = if instance && enabled {
        let resources = plan
            .get("scheduling_resources")
            .cloned()
            .or_else(|| plan.pointer("/instance/resources").cloned())
            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
        crate::domain::resource_estimate::ResourceEstimate {
            resources,
            source: "request_spec",
            profile_version: 0,
        }
    } else {
        crate::domain::resource_estimate::resolve_estimate(plan, enabled)?
    };
    // Instance starts as request_spec (acknowledged budget) then overlays
    // global image-profile evidence. Non-instance keeps skipping overlay when
    // the caller already supplied an explicit request_spec override.
    let allow_profile_overlay = enabled && (instance || estimate.source != "request_spec");
    if allow_profile_overlay {
        let key = match crate::domain::resource_estimate::scheduling_profile_key(plan) {
            Ok(key) => Some(key),
            // Incomplete instance plans cannot join the global image profile;
            // keep the acknowledged budget and fall through to cold-source remap.
            Err(error) if error.code == "MISSING_INSTANCE_IMAGE" => None,
            Err(error) => return Err(error),
        };
        if let Some(key) = key {
            let profile: Option<(u64, u64, u64, u64, u64, bool, u64)> = tx.query_row(
                "SELECT trusted_count,effective_memory_bytes,version,failure_lower_bound_memory_bytes,observed_peak_memory_bytes,frozen,p95_memory_bytes FROM online_profiles WHERE profile_key=?",
                [&key], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?))
            ).optional().map_err(db_error)?;
            if let Some((trusted_count, memory, version, lower_bound, observed_peak, frozen, p95)) =
                profile
            {
                if trusted_count
                    >= crate::domain::resource_estimate::ONLINE_PROFILE_MIN_TRUSTED_SAMPLES
                {
                    let ceiling =
                        crate::domain::resource_estimate::scheduling_estimate_ceiling(plan)
                            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
                    estimate.resources["memory_bytes"] =
                        json!(crate::domain::resource_estimate::bounded_profile_memory(
                            memory,
                            ceiling,
                            observed_peak.max(p95),
                            lower_bound,
                            frozen,
                        ));
                    estimate.source = "online_profile";
                    estimate.profile_version = version;
                } else if !frozen
                    && let Some(ceiling) =
                        crate::domain::resource_estimate::scheduling_estimate_ceiling(plan)
                    && let Some(value) = crate::domain::resource_estimate::provisional_memory(
                        observed_peak,
                        lower_bound,
                        ceiling,
                    )
                {
                    // Provisional stage: the profile has observations but is not
                    // trusted yet. Dispatch from the observed peak with margin
                    // (bounded by the acknowledged budget, never below the
                    // observed lower bound) instead of waiting for a global
                    // sample threshold. Underestimates may still fail; OOM is
                    // not an automatic checkpoint-resume guarantee.
                    estimate.resources["memory_bytes"] = json!(value);
                    estimate.source = "online_profile_provisional";
                    estimate.profile_version = version;
                }
                // Freeze must never discard already-observed demand. In the
                // provisional stage it disables reductions, not lower bounds.
                let floor = lower_bound.max(if frozen { memory.max(observed_peak) } else { 0 });
                if let Some(value) = estimate.resources["memory_bytes"].as_u64() {
                    estimate.resources["memory_bytes"] = json!(value.max(floor));
                }
            }
        }
    }
    // Instance cold / empty-profile admissions keep scheduling_resources as the
    // acknowledged budget but must pay exploration tax (docs/worker/261106 §4.3).
    if instance && enabled && estimate.source == "request_spec" {
        estimate.source = "platform_default";
    }
    Ok(estimate)
}

fn reserve_in(
    tx: &rusqlite::Transaction<'_>,
    episode_id: &str,
    snapshots: &[Value],
    strategy: crate::domain::placement_policy::PlacementStrategy,
    resource_estimate: bool,
    resource_shadow: bool,
    exploration_reserve_ratio: f64,
    epoch: u64,
    now: u64,
    lease_ms: u64,
) -> Result<Option<Value>> {
    let shadow_started = std::time::Instant::now();
    use crate::domain::placement_policy::{Candidate, rank_candidates_with_slot_load};
    use crate::domain::resource_fit;
    let raw: Option<String> = tx
        .query_row(
            "SELECT plan FROM episodes WHERE episode_id=? AND state IN ('queued','resuming')",
            [episode_id],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    let Some(raw) = raw else { return Ok(None) };
    let plan = decode(raw)?;
    let run_id = string(&plan, "run_id")?.to_owned();
    if !quota::available(tx, &run_id)? {
        return Ok(None);
    }
    // Estimate use is progressive per profile (cold start on the acknowledged
    // budget, provisional on observed peaks, trusted after enough samples).
    // When enabled, capacity slot gates are off; admission is residual
    // resources plus optional exploration reserve (docs/worker/261106).
    let instance = plan["execution_kind"] == "instance_interaction";
    let use_resource_estimate = resource_estimate;
    let estimate = if use_resource_estimate {
        estimate_in(tx, &plan, true)?
    } else if instance {
        // Static mode: instance reservation is exactly scheduling_resources.
        crate::domain::resource_estimate::ResourceEstimate {
            resources: plan
                .get("scheduling_resources")
                .cloned()
                .or_else(|| plan.pointer("/instance/resources").cloned())
                .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?,
            source: "request_spec",
            profile_version: 0,
        }
    } else {
        estimate_in(tx, &plan, false)?
    };
    let shadow = if resource_shadow {
        Some(estimate_in(tx, &plan, true)?)
    } else {
        None
    };
    if u64_field(&plan, "deadline_at_ms")? <= now {
        return Ok(None);
    }
    let mut candidates = Vec::new();
    let profile_key = if resource_shadow {
        match crate::domain::resource_estimate::scheduling_profile_key(&plan) {
            Ok(key) => Some(key),
            Err(error) if error.code == "MISSING_INSTANCE_IMAGE" => None,
            Err(error) => return Err(error),
        }
    } else {
        None
    };
    let plan_resources = if instance {
        plan.get("scheduling_resources")
            .cloned()
            .or_else(|| plan.pointer("/instance/resources").cloned())
            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?
    } else {
        plan["backend"]["resources"].clone()
    };
    for snapshot in snapshots {
        let Some(current) = crate::domain::worker_capacity::current_capacity(snapshot, now)? else {
            continue;
        };
        let worker = current.registration;
        let hb = &snapshot["heartbeat"];
        let effective = current.effective_load;
        if !resource_fit::compatible(worker, &plan) {
            continue;
        }
        // Static mode keeps the historical slot gate. Estimate mode never
        // rejects solely because capacity/available_slots are exhausted.
        if (!use_resource_estimate
            || !crate::domain::worker_capacity::resource_admission_supported(worker))
            && effective >= u64_field(worker, "capacity")?
        {
            continue;
        }
        let observed_allocations = current.observed_allocations;
        let base_allocations = current.allocations;
        // Dynamic estimates may reserve only against the trusted headroom
        // reported by the Worker. Static mode deliberately keeps its original
        // registration-capacity behavior. Reservations are added back by the
        // clamp because they are charged exactly once in `allocations` below.
        let mut estimate_capacity = if resource_shadow || use_resource_estimate {
            resource_fit::clamp_to_available(
                &worker["resource_capacity"],
                hb.get("available_resources"),
                &observed_allocations,
            )?
        } else {
            worker["resource_capacity"].clone()
        };
        if use_resource_estimate
            && crate::domain::resource_estimate::pays_exploration_reserve(estimate.source)
        {
            estimate_capacity = resource_fit::apply_exploration_reserve(
                &estimate_capacity,
                exploration_reserve_ratio,
            )?;
        }
        let placement_capacity = if use_resource_estimate {
            &estimate_capacity
        } else {
            &worker["resource_capacity"]
        };
        let mut static_allocations = base_allocations.clone();
        static_allocations.push(resource_fit::allocation(worker, &plan, &plan_resources));
        let static_fit = resource_fit::fits(&worker["resource_capacity"], &static_allocations)?;
        let estimate_resources = shadow
            .as_ref()
            .map(|value| value.resources.clone())
            .unwrap_or_else(|| estimate.resources.clone());
        let mut estimate_allocations = base_allocations.clone();
        estimate_allocations.push(resource_fit::allocation(worker, &plan, &estimate_resources));
        let estimate_fit = resource_fit::fits(&estimate_capacity, &estimate_allocations)?;
        if let Some(key) = &profile_key {
            // Record why each view rejected (or that it fit) so bottleneck
            // analysis can separate a static-resource rejection from one
            // caused only by the heartbeat available-capacity clamp: an
            // estimate rejection with estimate_clamped=1 whose dimension
            // fits the registered capacity is a clamp rejection.
            let static_rejection =
                resource_fit::rejection_reason(&worker["resource_capacity"], &static_allocations)?;
            let estimate_rejection =
                resource_fit::rejection_reason(&estimate_capacity, &estimate_allocations)?;
            let estimate_clamped = estimate_capacity != worker["resource_capacity"];
            // A rejection is clamp-only only when the estimate would fit
            // the registered capacity but not the clamped capacity.
            let clamp_only = estimate_clamped
                && !estimate_fit
                && resource_fit::fits(&worker["resource_capacity"], &estimate_allocations)?;
            let dominant = resource_fit::dominant_dimension(
                &worker["resource_capacity"],
                &static_allocations,
            )?;
            tx.execute("INSERT INTO placement_shadow_observations(episode_id,attempt_id,worker_id,profile_key,static_fit,estimate_fit,static_resources,estimate_resources,static_rejection,estimate_rejection,estimate_clamped,clamp_only,dominant_dimension,created_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(episode_id,attempt_id,worker_id) DO UPDATE SET profile_key=excluded.profile_key,static_fit=excluded.static_fit,estimate_fit=excluded.estimate_fit,static_resources=excluded.static_resources,estimate_resources=excluded.estimate_resources,static_rejection=excluded.static_rejection,estimate_rejection=excluded.estimate_rejection,estimate_clamped=excluded.estimate_clamped,clamp_only=excluded.clamp_only,dominant_dimension=excluded.dominant_dimension,selected=0,actual_memory_peak_bytes=NULL,actual_disposition=NULL,created_at_ms=excluded.created_at_ms", params![episode_id,u64_field(&plan,"attempt_id")?,string(worker,"worker_id")?,key,static_fit,estimate_fit,encode(&plan_resources)?,encode(&estimate_resources)?,static_rejection,estimate_rejection,estimate_clamped,clamp_only,dominant,now]).map_err(db_error)?;
        }
        let mut allocations = base_allocations;
        allocations.push(resource_fit::allocation(
            worker,
            &plan,
            if use_resource_estimate {
                &estimate.resources
            } else {
                &plan_resources
            },
        ));
        if !resource_fit::fits(placement_capacity, &allocations)? {
            continue;
        }
        if !preparation::ready(tx, &plan, worker)? {
            continue;
        }
        let projected = resource_fit::dominant_utilization(placement_capacity, &allocations)?;
        // Estimate mode ranks by resource pressure; slot effective_load is unused.
        let load = if use_resource_estimate { 0 } else { effective };
        candidates.push(Candidate {
            registration: worker.clone(),
            effective_load: load,
            projected_resource_utilization: projected,
            preparation_ready: true,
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
    let ranked = rank_candidates_with_slot_load(
        &candidates,
        strategy,
        after.as_deref(),
        !use_resource_estimate,
    );
    let Some(id) = ranked.first() else {
        if resource_shadow {
            finish_shadow_observations(
                tx,
                episode_id,
                u64_field(&plan, "attempt_id")?,
                shadow_started.elapsed().as_micros().min(u64::MAX as u128) as u64,
            )?;
        }
        return Ok(None);
    };
    let worker = &candidates
        .iter()
        .find(|c| c.registration["worker_id"] == *id)
        .unwrap()
        .registration;
    let scheduling_resources = if use_resource_estimate {
        estimate.resources.clone()
    } else {
        plan_resources.clone()
    };
    let source = if use_resource_estimate {
        estimate.source
    } else {
        "execution_resources"
    };
    let dispatch = dispatch_in(
        tx,
        episode_id,
        worker,
        epoch,
        now,
        lease_ms,
        Some(scheduling_resources),
        source,
        estimate.profile_version,
        shadow.map(|v| (v.resources, v.source, v.profile_version)),
        !use_resource_estimate
            || !crate::domain::worker_capacity::resource_admission_supported(worker),
    )?;
    if resource_shadow {
        tx.execute("UPDATE placement_shadow_observations SET selected=1 WHERE episode_id=? AND attempt_id=? AND worker_id=?", params![episode_id,u64_field(&plan,"attempt_id")?,id]).map_err(db_error)?;
        finish_shadow_observations(
            tx,
            episode_id,
            u64_field(&plan, "attempt_id")?,
            shadow_started.elapsed().as_micros().min(u64::MAX as u128) as u64,
        )?;
    }
    tx.execute("INSERT INTO placement_cursor VALUES(1,?) ON CONFLICT(id) DO UPDATE SET last_worker=excluded.last_worker",[id]).map_err(db_error)?;
    quota::scheduled(tx, &run_id)?;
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
    fn legacy_workspace_samples_cannot_lower_new_memory_estimates() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("legacy.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},
            "backend":{"implementation":{"id":"backends/process"},"resources":
            {"cpu_cores":1,"memory_bytes":1073741824u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let result = json!({"episode_id":"legacy","attempt_id":1,"execution_status":"completed",
            "cleanup_status":"completed","resource_sample":{"duration_ms":100,"memory_peak_bytes":1048576}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let trusted: u64 = tx
            .query_row(
                "SELECT COUNT(*) FROM resource_samples WHERE profile_key=? AND memory_trusted=1",
                [&key],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(trusted, 0);
        assert_eq!(
            estimate_in(&tx, &plan, true).unwrap().resources["memory_bytes"],
            1073741824u64
        );
    }

    #[test]
    fn run_owner_binding_is_idempotent_and_conflict_safe() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("owners.db"), 1).unwrap();
        repository
            .db
            .execute("INSERT INTO runs(run_id,spec) VALUES('run','{}')", [])
            .unwrap();
        repository.bind_run_owner("run", "principal-a").unwrap();
        repository.bind_run_owner("run", "principal-a").unwrap();
        assert_eq!(
            repository.run_owner("run").unwrap().as_deref(),
            Some("principal-a")
        );
        assert_eq!(
            repository
                .bind_run_owner("run", "principal-b")
                .unwrap_err()
                .code,
            "RUN_OWNER_CONFLICT"
        );
    }

    #[test]
    fn result_pages_keep_global_cursors_and_run_scope_after_reopen() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("pages.db");
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        for id in ["a", "b"] {
            repository
                .db
                .execute("INSERT INTO runs(run_id,spec) VALUES(?,'{}')", [id])
                .unwrap();
            repository.db.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state) VALUES(?1,?1,?1,'{}','{}','completed')", [id]).unwrap();
        }
        for id in ["a", "b", "a", "b", "a"] {
            repository.db.execute("INSERT INTO notifications(episode_id,payload) VALUES(?1,json_object('episode_id',?1,'attempt_id',1))", [id]).unwrap();
        }
        // An existing database acquires the access path at normal startup.
        repository
            .db
            .execute_batch("DROP INDEX notification_episode_sequence")
            .unwrap();
        drop(repository);
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        let first = repository
            .result_events(&json!({"run_id":"a","limit":2}))
            .unwrap();
        assert_eq!(
            first
                .iter()
                .map(|v| v["sequence"].as_u64().unwrap())
                .collect::<Vec<_>>(),
            vec![1, 3]
        );
        let next = repository
            .result_events(&json!({"run_id":"a","after_sequence":3,"limit":2}))
            .unwrap();
        assert_eq!(next.len(), 1);
        assert_eq!(next[0]["sequence"], 5);
        assert!(
            repository
                .result_events(&json!({"run_id":"a","episode_id":"b","limit":2}))
                .unwrap()
                .is_empty()
        );
    }

    #[test]
    fn reconnect_reads_the_same_persisted_result_without_creating_dispatch() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("reconnect.db");
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        let original = json!({"run_id":"run-1","episode_id":"episode-1","attempt_id":1,
            "execution_status":"completed","final_answer":"answer"});
        repository
            .db
            .execute("INSERT INTO runs(run_id,spec) VALUES('run-1','{}')", [])
            .unwrap();
        repository.db.execute("INSERT INTO episodes(episode_id,request_id,run_id,request,plan,state,result) VALUES('episode-1','request-1','run-1','{}','{}','completed',?)", [encode(&original).unwrap()]).unwrap();
        repository
            .db
            .execute(
                "INSERT INTO notifications(episode_id,payload) VALUES('episode-1',?)",
                [encode(&original).unwrap()],
            )
            .unwrap();
        repository.db.execute("INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload) VALUES('episode-1',1,'worker-1','{}')", []).unwrap();
        drop(repository);

        // A new observer starts at cursor zero with the same run/episode identity.
        let repository = SqliteEpisodeRepository::open(&path, 10).unwrap();
        let events = repository
            .result_events(&json!({"run_id":"run-1","episode_id":"episode-1","limit":10}))
            .unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["result"], original);
        let dispatches: u64 = repository
            .db
            .query_row("SELECT count(*) FROM dispatches", [], |row| row.get(0))
            .unwrap();
        assert_eq!(dispatches, 1);
        let repeated_read = repository
            .result_events(&json!({"run_id":"run-1","episode_id":"episode-1","limit":10}))
            .unwrap();
        assert_eq!(repeated_read, events);
        let dispatches_after_read: u64 = repository
            .db
            .query_row("SELECT count(*) FROM dispatches", [], |row| row.get(0))
            .unwrap();
        assert_eq!(dispatches_after_read, dispatches);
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

    #[test]
    fn small_hard_limit_does_not_jump_to_legacy_seed_at_trust_threshold() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("small-profile.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":0.125,"memory_bytes":536870912u64,"disk_bytes":536870912u64,"process_limit":32}}});
        assert_eq!(
            estimate_in(&tx, &plan, true).unwrap().resources["memory_bytes"],
            536870912u64
        );
        for index in 0..12 {
            let result = json!({"episode_id":format!("small-{index}"),"attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":100,"memory_peak_bytes":64000000u64,"oom_killed":false}});
            record_memory_sample(&tx, &plan, &result, index, false).unwrap();
            let estimate = estimate_in(&tx, &plan, true).unwrap();
            assert!(estimate.resources["memory_bytes"].as_u64().unwrap() <= 536870912);
            assert!(estimate.resources["memory_bytes"].as_u64().unwrap() >= 64000000);
        }
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let retained: u64 = tx
            .query_row(
                "SELECT effective_memory_bytes FROM online_profiles WHERE profile_key=?",
                [key],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(retained, 536870912);
    }

    #[test]
    fn trusted_memory_samples_are_attempt_deduplicated_and_persist_profile() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("profile.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let failed = json!({"episode_id":"failed","attempt_id":1,"execution_status":"failed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2147483648u64,"oom_killed":true}});
        record_memory_sample(&tx, &plan, &failed, 0, false).unwrap();
        let failure_floor = estimate_in(&tx, &plan, true).unwrap();
        // OOM evidence is provisional-stage: it only proves a lower bound.
        assert_eq!(failure_floor.source, "online_profile_provisional");
        assert_eq!(failure_floor.resources["memory_bytes"], 2147483648u64);
        for index in 0..10 {
            let result = json!({"episode_id":format!("episode-{index}"),"attempt_id":1,
                "execution_status":"completed","cleanup_status":"completed",
                "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2147483648u64,"oom_killed":false,"cpu_usage_usec":50000,"pids_peak":7,"disk_used_bytes":512,"disk_quota_bytes":4096,"disk_quota_hit":false}});
            record_memory_sample(&tx, &plan, &result, index, false).unwrap();
        }
        // Replayed report for the same attempt does not increment trusted_count.
        let repeated = json!({"episode_id":"episode-0","attempt_id":1,
            "execution_status":"completed","cleanup_status":"completed",
            "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2147483648u64,"oom_killed":false,"cpu_usage_usec":50000,"pids_peak":7,"disk_used_bytes":512,"disk_quota_bytes":4096,"disk_quota_hit":false}});
        record_memory_sample(&tx, &plan, &repeated, 20, false).unwrap();
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let profile: (u64,u64,u64,u64) = tx.query_row(
            "SELECT trusted_count,effective_memory_bytes,p95_memory_bytes,version FROM online_profiles WHERE profile_key=?",
            [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?))
        ).unwrap();
        assert_eq!(profile, (10, 2147483648, 2147483648, 11));
        let dimensions: (u64, u64) = tx
            .query_row(
                "SELECT p95_cpu_millis,p95_processes FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(dimensions, (2000, 7));
        let p95_disk: u64 = tx
            .query_row(
                "SELECT p95_disk_bytes FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(p95_disk, 512);
        let dimension_counts: (u64, u64, u64) = tx.query_row(
            "SELECT trusted_cpu_count,trusted_process_count,trusted_disk_count FROM online_profiles WHERE profile_key=?",
            [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))
        ).unwrap();
        assert_eq!(dimension_counts, (10, 10, 10));
        let lower_bound: u64 = tx
            .query_row(
                "SELECT failure_lower_bound_memory_bytes FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(lower_bound, 2147483648);
        let estimate = estimate_in(&tx, &plan, true).unwrap();
        assert_eq!(estimate.source, "online_profile");
        assert_eq!(estimate.profile_version, 11);
        assert_eq!(estimate.resources["memory_bytes"], 2147483648u64);
        tx.commit().unwrap();
        drop(repository);
        let reopened = SqliteEpisodeRepository::open(&temp.path().join("profile.db"), 10).unwrap();
        let tx = reopened.db.unchecked_transaction().unwrap();
        let estimate = estimate_in(&tx, &plan, true).unwrap();
        assert_eq!(estimate.source, "online_profile");
        assert_eq!(estimate.profile_version, 11);
    }

    #[test]
    fn pids_limit_evidence_is_censored_or_quarantined_without_poisoning_memory_floor() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("pids.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let failed = json!({"episode_id":"pids-failed","attempt_id":1,"execution_status":"failed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"oom_killed":false,"pids_limit_hit":true}});
        record_memory_sample(&tx, &plan, &failed, 1, false).unwrap();
        let failed_reason: String = tx
            .query_row(
                "SELECT reason FROM resource_dimension_events WHERE episode_id='pids-failed' AND dimension='process'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(failed_reason, "pids_limit");
        let memory_floor: Option<u64> = tx
            .query_row(
                "SELECT failure_lower_bound_memory_bytes FROM online_profiles WHERE profile_key=?",
                [crate::domain::resource_estimate::profile_key(&plan).unwrap()],
                |row| row.get(0),
            )
            .optional()
            .unwrap();
        assert_eq!(memory_floor, None);

        let contradicted = json!({"episode_id":"pids-success","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2147483648u64,"oom_killed":false,"pids_peak":65}});
        record_memory_sample(&tx, &plan, &contradicted, 2, false).unwrap();
        let success_reason: String = tx
            .query_row(
                "SELECT reason FROM resource_dimension_events WHERE episode_id='pids-success' AND dimension='process'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(success_reason, "pids_peak_exceeds_execution_limit");
        // Only the process dimension freezes; the memory profile stays open.
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let frozen: bool = tx
            .query_row(
                "SELECT frozen FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert!(!frozen);
        let dimension_frozen: bool = tx
            .query_row(
                "SELECT frozen FROM profile_dimension_freezes WHERE profile_key=? AND dimension='process'",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert!(dimension_frozen);
        tx.commit().unwrap();
    }

    #[test]
    fn disk_quota_failure_is_censored_without_raising_memory_failure_floor() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("disk-quota.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let failed = json!({"episode_id":"disk-failed","attempt_id":1,"execution_status":"failed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"oom_killed":false,"disk_used_bytes":4096,"disk_quota_bytes":4096,"disk_quota_hit":true}});
        record_memory_sample(&tx, &plan, &failed, 1, false).unwrap();
        let disposition: (String, String) = tx.query_row("SELECT disposition,reason FROM resource_dimension_events WHERE episode_id='disk-failed' AND dimension='disk'", [], |row| Ok((row.get(0)?,row.get(1)?))).unwrap();
        assert_eq!(disposition, ("censored".into(), "disk_quota".into()));
        let memory_floor: Option<u64> = tx
            .query_row(
                "SELECT failure_lower_bound_memory_bytes FROM online_profiles WHERE profile_key=?",
                [crate::domain::resource_estimate::profile_key(&plan).unwrap()],
                |row| row.get(0),
            )
            .optional()
            .unwrap();
        assert_eq!(memory_floor, None);
        tx.commit().unwrap();
    }

    #[test]
    fn contradictory_disk_usage_is_quarantined_and_freezes_only_disk() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("disk-contradiction.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let result = json!({"episode_id":"disk-contradiction","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":1024u64,"oom_killed":false,"disk_used_bytes":4097u64,"disk_quota_bytes":4096u64,"disk_quota_hit":false}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();

        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let event: (String, String) = tx
            .query_row(
                "SELECT disposition,reason FROM resource_dimension_events WHERE episode_id='disk-contradiction' AND dimension='disk'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(
            event,
            ("quarantined".into(), "disk_usage_exceeds_quota".into())
        );
        // The memory dimension of the same sample remains trusted and the
        // memory profile is not frozen; only the disk dimension freezes.
        let frozen: bool = tx
            .query_row(
                "SELECT frozen FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert!(!frozen);
        let dimension_frozen: bool = tx
            .query_row(
                "SELECT frozen FROM profile_dimension_freezes WHERE profile_key=? AND dimension='disk'",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert!(dimension_frozen);
        let accepted: (u64, Option<u64>) = tx
            .query_row(
                "SELECT COUNT(*),disk_used_bytes FROM resource_samples WHERE episode_id='disk-contradiction'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(accepted, (1, None));
        tx.commit().unwrap();
    }

    #[test]
    fn dimension_counts_follow_the_trusted_window_and_ignore_missing_or_replayed_metrics() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("dimension-window.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms) VALUES(?,1000,1073741824,0,1,0)", [&key]).unwrap();
        for index in 0..1000 {
            tx.execute("INSERT INTO resource_samples(profile_key,episode_id,attempt_id,memory_peak_bytes,duration_ms,cpu_usage_usec,pids_peak,disk_used_bytes,disk_quota_bytes,created_at_ms) VALUES(?,?,1,1024,1000,1000,2,10,100,?)", params![key,format!("old-{index}"),index]).unwrap();
        }
        let incomplete = json!({"episode_id":"new-attempt","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":0,"memory_peak_bytes":2048u64,"oom_killed":false,"cpu_usage_usec":1000,"disk_used_bytes":10}});
        record_memory_sample(&tx, &plan, &incomplete, 2000, false).unwrap();
        let counts: (u64,u64,u64) = tx.query_row("SELECT trusted_cpu_count,trusted_process_count,trusted_disk_count FROM online_profiles WHERE profile_key=?", [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))).unwrap();
        assert_eq!(counts, (999, 999, 999));
        let stored: (Option<u64>,Option<u64>,Option<u64>) = tx.query_row("SELECT cpu_usage_usec,pids_peak,disk_used_bytes FROM resource_samples WHERE episode_id='new-attempt'", [], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))).unwrap();
        assert_eq!(stored, (None, None, None));
        let window: u64 = tx
            .query_row(
                "SELECT count(*) FROM resource_samples WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(window, 1000);

        let replay = json!({"episode_id":"new-attempt","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":1000,"memory_peak_bytes":2048u64,"oom_killed":false,"cpu_usage_usec":1000,"pids_peak":3,"disk_used_bytes":20,"disk_quota_bytes":100,"disk_quota_hit":false}});
        record_memory_sample(&tx, &plan, &replay, 2001, false).unwrap();
        let after_replay: (u64,u64,u64) = tx.query_row("SELECT trusted_cpu_count,trusted_process_count,trusted_disk_count FROM online_profiles WHERE profile_key=?", [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))).unwrap();
        assert_eq!(after_replay, counts);
        tx.commit().unwrap();
    }

    #[test]
    fn successful_limit_hits_are_censored_per_dimension_not_trusted() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("censored-success.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let result = json!({"episode_id":"hit-success","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":1000,"memory_peak_bytes":1024u64,"oom_killed":false,"cpu_usage_usec":5000,"cpu_throttled":true,"pids_peak":7,"pids_limit_hit":true,"disk_used_bytes":4096,"disk_quota_bytes":4096,"disk_quota_hit":true}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let events: Vec<(String, String)> = tx
            .prepare(
                "SELECT dimension,disposition FROM resource_dimension_events WHERE episode_id='hit-success' ORDER BY dimension",
            )
            .unwrap()
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
            .unwrap()
            .collect::<std::result::Result<_, _>>()
            .unwrap();
        assert_eq!(
            events,
            vec![
                ("cpu".to_string(), "censored".to_string()),
                ("disk".to_string(), "censored".to_string()),
                ("memory".to_string(), "trusted".to_string()),
                ("process".to_string(), "censored".to_string()),
            ]
        );
        // Only the trusted memory value is stored; censored dimensions do
        // not enter their observation windows.
        let stored: (Option<u64>, Option<u64>, Option<u64>) = tx
            .query_row(
                "SELECT cpu_usage_usec,pids_peak,disk_used_bytes FROM resource_samples WHERE episode_id='hit-success'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .unwrap();
        assert_eq!(stored, (None, None, None));
        tx.commit().unwrap();
    }

    #[test]
    fn incomplete_pids_subtree_scan_cannot_produce_a_trusted_process_sample() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("profile.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let result = json!({"episode_id":"pids-incomplete","attempt_id":1,
            "execution_status":"completed","cleanup_status":"completed",
            "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2147483648u64,
                "oom_killed":false,"cpu_usage_usec":50000,"pids_peak":7,
                "process_status":"read_error","disk_used_bytes":512,
                "disk_quota_bytes":4096,"disk_quota_hit":false}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let event: (String, String) = tx.query_row(
            "SELECT disposition,reason FROM resource_dimension_events WHERE episode_id='pids-incomplete' AND dimension='process'",
            [], |row| Ok((row.get(0)?, row.get(1)?)),
        ).unwrap();
        assert_eq!(
            event,
            (
                "missing".to_owned(),
                "process_sample_unavailable".to_owned()
            )
        );
        let trusted_processes: u64 = tx.query_row(
            "SELECT COUNT(*) FROM resource_samples WHERE profile_key=? AND pids_peak IS NOT NULL",
            [&key], |row| row.get(0),
        ).unwrap();
        assert_eq!(trusted_processes, 0);
    }

    #[test]
    fn provisional_estimate_uses_observed_peak_then_incomplete_lower_bound() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("provisional.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        for index in 0..3 {
            let result = json!({"episode_id":format!("prov-{index}"),"attempt_id":1,
                "execution_status":"completed","cleanup_status":"completed",
                "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":800000000u64,
                    "oom_killed":false,"cpu_usage_usec":50000,"pids_peak":7,
                    "disk_used_bytes":512,"disk_quota_bytes":4096,"disk_quota_hit":false}});
            record_memory_sample(&tx, &plan, &result, index, false).unwrap();
        }
        // Below the trusted threshold the reservation already follows the
        // observed peak with margin, bounded by the acknowledged budget
        // (the Plan execution resources here).
        let estimate = estimate_in(&tx, &plan, true).unwrap();
        assert_eq!(estimate.source, "online_profile_provisional");
        assert_eq!(estimate.resources["memory_bytes"], 1000000000u64);
        // An incomplete attempt only proves a lower bound; the provisional
        // reservation must not fall below it.
        let failed = json!({"episode_id":"prov-failed","attempt_id":1,
            "execution_status":"failed","cleanup_status":"completed",
            "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":25,"memory_peak_bytes":2000000000u64,"oom_killed":false}});
        record_memory_sample(&tx, &plan, &failed, 9, false).unwrap();
        let estimate = estimate_in(&tx, &plan, true).unwrap();
        assert_eq!(estimate.source, "online_profile_provisional");
        assert_eq!(estimate.resources["memory_bytes"], 2000000000u64);
        tx.commit().unwrap();
    }

    #[test]
    fn freezing_a_provisional_profile_never_discards_failure_lower_bounds() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("frozen-provisional.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},
            "backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096,"process_limit":64}}});
        for index in 0..21 {
            let peak = if index == 20 {
                3221225472u64
            } else {
                2147483648u64
            };
            let result = json!({"episode_id":format!("failed-{index}"),"attempt_id":1,
                "execution_status":"failed","cleanup_status":"completed",
                "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":peak,"oom_killed":true}});
            record_memory_sample(&tx, &plan, &result, index, false).unwrap();
            assert!(
                estimate_in(&tx, &plan, true).unwrap().resources["memory_bytes"]
                    .as_u64()
                    .unwrap()
                    >= peak
            );
        }
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let (frozen, count): (bool, u64) = tx
            .query_row(
                "SELECT frozen,trusted_count FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert!(frozen);
        assert_eq!(count, 0);
    }

    #[test]
    fn missing_memory_dimension_keeps_other_trusted_dimensions() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("partial-sample.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let result = json!({"episode_id":"partial","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":1000,"cpu_usage_usec":5000,"pids_peak":7}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let memory_event: (String, String) = tx
            .query_row(
                "SELECT disposition,reason FROM resource_dimension_events WHERE episode_id='partial' AND dimension='memory'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(
            memory_event,
            ("missing".into(), "memory_peak_missing".into())
        );
        let counts: (u64, u64, u64, u64) = tx
            .query_row(
                "SELECT trusted_count,trusted_cpu_count,trusted_process_count,trusted_disk_count FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .unwrap();
        assert_eq!(counts, (0, 1, 1, 0));
        tx.commit().unwrap();
    }

    #[test]
    fn instance_results_without_image_skip_profile_sampling() {
        // Incomplete instance plans lack an image identity for instance-image-v1;
        // sampling must skip rather than fail result acceptance.
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("instance-skip.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"execution_kind":"instance_interaction","episode_id":"inst-1"});
        let result = json!({"episode_id":"inst-1","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":1024,"oom_killed":false}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let events: u64 = tx
            .query_row(
                "SELECT COUNT(*) FROM resource_dimension_events",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(events, 0);
        tx.commit().unwrap();
    }

    #[test]
    fn cohort_health_freezes_at_threshold_excludes_neutral_outcomes_and_keeps_fast_up() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("cohort-health.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":4294967296u64,"disk_bytes":4096u64,"process_limit":64}}});
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms) VALUES(?,10,1073741824,0,1,0)", [&key]).unwrap();

        for index in 0..19 {
            let execution_status = if index < 5 { "failed" } else { "completed" };
            let result = json!({"episode_id":format!("eligible-{index}"),"attempt_id":1,"execution_status":execution_status,"cleanup_status":"completed"});
            record_memory_sample(&tx, &plan, &result, index, false).unwrap();
        }
        for index in 0..20 {
            let execution_status = if index < 10 { "cancelled" } else { "timeout" };
            let result = json!({"episode_id":format!("neutral-{index}"),"attempt_id":1,"execution_status":execution_status,"cleanup_status":"completed"});
            record_memory_sample(&tx, &plan, &result, 100 + index, false).unwrap();
        }
        let frozen_before_threshold: bool = tx
            .query_row(
                "SELECT frozen FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert!(!frozen_before_threshold);

        let threshold_result = json!({"episode_id":"eligible-threshold","attempt_id":1,"execution_status":"completed","cleanup_status":"completed"});
        record_memory_sample(&tx, &plan, &threshold_result, 200, false).unwrap();
        let outcome_counts: (u64, u64) = tx
            .query_row(
                "SELECT COUNT(*),SUM(unhealthy) FROM profile_health_events WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(outcome_counts, (20, 5));
        let freeze_state: (bool, String) = tx
            .query_row(
                "SELECT frozen,freeze_reason FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(freeze_state, (true, "cohort_health_error_rate".into()));
        let audit: (u64,String,String) = tx.query_row("SELECT COUNT(*),actor,reason FROM online_profile_audit WHERE profile_key=? AND action='freeze'", [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))).unwrap();
        assert_eq!(
            audit,
            (1, "system".into(), "cohort_health_error_rate".into())
        );

        let healthy_sample = json!({"episode_id":"fast-up-after-freeze","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":1000,"memory_peak_bytes":3221225472u64,"oom_killed":false}});
        record_memory_sample(&tx, &plan, &healthy_sample, 201, false).unwrap();
        let effective: u64 = tx
            .query_row(
                "SELECT effective_memory_bytes FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(effective, 3221225472);
        let audit_count: u64 = tx
            .query_row(
                "SELECT COUNT(*) FROM online_profile_audit WHERE profile_key=? AND action='freeze'",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(audit_count, 1);
        tx.commit().unwrap();
    }

    #[test]
    fn profile_thaw_requires_reason_and_writes_operator_uid_audit() {
        use crate::domain::ports::EpisodeRepository;
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("profile-thaw.db"), 10).unwrap();
        repository.db.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,frozen,freeze_reason,low_windows,canary_target_memory_bytes,canary_remaining) VALUES('profile',10,1073741824,0,7,0,1,'cohort_health_error_rate',2,536870912,3)", []).unwrap();
        assert_eq!(
            repository
                .thaw_resource_profile("profile", "unix:uid=501", "  ", 100)
                .unwrap_err()
                .code,
            "PROFILE_THAW_REASON_REQUIRED"
        );
        assert_eq!(
            repository
                .thaw_resource_profile("profile", "operator", "reviewed", 100)
                .unwrap_err()
                .code,
            "PROFILE_AUDIT_ACTOR_INVALID"
        );
        let version = repository
            .thaw_resource_profile(
                "profile",
                "unix:uid=501",
                "Reviewed incident and workload health",
                100,
            )
            .unwrap();
        assert_eq!(version, 8);
        let thawed: (bool,Option<String>,u64,Option<u64>,u64) = repository.db.query_row("SELECT frozen,freeze_reason,low_windows,canary_target_memory_bytes,canary_remaining FROM online_profiles WHERE profile_key='profile'", [], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?))).unwrap();
        assert_eq!(thawed, (false, None, 0, None, 0));
        let audit: (String,String,String,String) = repository.db.query_row("SELECT action,actor,reason,details FROM online_profile_audit WHERE profile_key='profile'", [], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?))).unwrap();
        assert_eq!(audit.0, "thaw");
        assert_eq!(audit.1, "unix:uid=501");
        assert_eq!(audit.2, "Reviewed incident and workload health");
        assert!(audit.3.contains("cohort_health_error_rate"));
    }

    #[test]
    fn memory_slowdown_requires_three_windows_and_ten_complete_candidate_observations() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("canary.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":17179869184u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms) VALUES(?,99,8589934592,1073741824,1,0)", [&key]).unwrap();
        for index in 0..99 {
            tx.execute("INSERT INTO resource_samples(profile_key,episode_id,attempt_id,memory_peak_bytes,duration_ms,created_at_ms) VALUES(?,?,1,1073741824,10,?)", params![key,format!("prior-{index}"),index]).unwrap();
        }
        for index in 0..201 {
            let result = json!({"episode_id":format!("slow-{index}"),"attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":1073741824u64,"oom_killed":false}});
            record_memory_sample(&tx, &plan, &result, 100 + index, false).unwrap();
        }
        let state: (u64,u64,Option<u64>,u64) = tx.query_row("SELECT effective_memory_bytes,low_windows,canary_target_memory_bytes,canary_remaining FROM online_profiles WHERE profile_key=?", [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?))).unwrap();
        assert_eq!(state, (8589934592, 0, Some(7730941133), 10));
        for index in 0..10 {
            let result = json!({"episode_id":format!("canary-{index}"),"attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":1073741824u64,"oom_killed":false}});
            record_memory_sample(&tx, &plan, &result, 500 + index, false).unwrap();
        }
        let effective: u64 = tx
            .query_row(
                "SELECT effective_memory_bytes FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(effective, 7730941133);
    }

    #[test]
    fn incomplete_or_missing_outcomes_abort_downward_candidate_observation() {
        for kind in ["failure", "oom", "cleanup", "missing", "invalid"] {
            let temp = tempfile::tempdir().unwrap();
            let mut repository =
                SqliteEpisodeRepository::open(&temp.path().join("candidate.db"), 10).unwrap();
            let tx = repository
                .db
                .transaction_with_behavior(TransactionBehavior::Immediate)
                .unwrap();
            let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},
                "backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":17179869184u64,"disk_bytes":1073741824u64,"process_limit":64}}});
            let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
            tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,canary_target_memory_bytes,canary_remaining) VALUES(?,300,8589934592,1073741824,1,0,7730941133,1)", [&key]).unwrap();
            let mut result = json!({"episode_id":"candidate-outcome","attempt_id":1,"execution_status":"completed","cleanup_status":"completed",
                "resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":1073741824u64,"oom_killed":false}});
            match kind {
                "failure" => result["execution_status"] = json!("failed"),
                "oom" => {
                    result["execution_status"] = json!("failed");
                    result["resource_sample"]["oom_killed"] = json!(true);
                }
                "cleanup" => result["cleanup_status"] = json!("failed"),
                "missing" | "invalid" => {
                    result.as_object_mut().unwrap().remove("resource_sample");
                }
                _ => unreachable!(),
            }
            record_memory_sample(&tx, &plan, &result, 1, kind == "invalid").unwrap();
            let state: (u64,Option<u64>,u64) = tx.query_row("SELECT effective_memory_bytes,canary_target_memory_bytes,canary_remaining FROM online_profiles WHERE profile_key=?", [&key], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))).unwrap();
            assert_eq!(state, (8589934592, None, 0), "{kind}");
        }
    }

    #[test]
    fn contradictory_memory_sample_quarantines_and_freezes_profile() {
        let temp = tempfile::tempdir().unwrap();
        let mut repository =
            SqliteEpisodeRepository::open(&temp.path().join("quarantine.db"), 10).unwrap();
        let tx = repository
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let plan = json!({"dataset_package":{"id":"pkg","version":"1","digest":"sha256:a"},"backend":{"implementation":{"id":"backend"},"resources":{"cpu_cores":1,"memory_bytes":1073741824u64,"disk_bytes":1073741824u64,"process_limit":64}}});
        let result = json!({"episode_id":"bad","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":2147483648u64,"oom_killed":false}});
        record_memory_sample(&tx, &plan, &result, 1, false).unwrap();
        let key = crate::domain::resource_estimate::profile_key(&plan).unwrap();
        let frozen: (bool, String) = tx
            .query_row(
                "SELECT frozen,freeze_reason FROM online_profiles WHERE profile_key=?",
                [&key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(frozen, (true, "peak_exceeds_execution_limit".into()));
        let trusted: u64 = tx
            .query_row("SELECT count(*) FROM resource_samples", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(trusted, 0);
    }

    #[test]
    fn shadow_gate_requires_sample_coverage_and_rejects_excess_false_rejections() {
        let temp = tempfile::tempdir().unwrap();
        let repository =
            SqliteEpisodeRepository::open(&temp.path().join("shadow-gate.db"), 10).unwrap();
        for index in 0..100 {
            repository.db.execute("INSERT INTO placement_shadow_observations(episode_id,attempt_id,worker_id,profile_key,static_fit,estimate_fit,selected,static_resources,estimate_resources,actual_memory_peak_bytes,actual_disposition,scheduling_us,created_at_ms) VALUES(?,1,?,'profile',1,1,1,'{}','{\"memory_bytes\":200}',100,'trusted',100,?)", params![format!("episode-{index}"),format!("worker-{index}"),index]).unwrap();
        }
        assert!(repository.shadow_gate_status().unwrap().passed);
        for index in 0..6 {
            repository.db.execute("INSERT INTO placement_shadow_observations(episode_id,attempt_id,worker_id,profile_key,static_fit,estimate_fit,selected,static_resources,estimate_resources,scheduling_us,created_at_ms) VALUES(?,1,?,'profile',1,0,0,'{}','{\"memory_bytes\":200}',100,?)", params![format!("false-{index}"),format!("worker-false-{index}"),200 + index]).unwrap();
        }
        let gate = repository.shadow_gate_status().unwrap();
        assert_eq!(gate.false_rejects, 6);
        assert!(!gate.passed);
    }

    #[test]
    fn malformed_optional_telemetry_is_removed_without_dropping_the_result() {
        let schema = ContractSchema::bundled();
        let report = json!({"lease":{},"result":{"episode_id":"e","attempt_id":1,"execution_status":"failed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":-1,"memory_peak_bytes":0,"oom_killed":"unknown"}}});
        let (normalized, invalid) = normalize_resource_telemetry(&report, &schema);
        assert!(invalid);
        assert!(normalized["result"].get("resource_sample").is_none());
        assert_eq!(normalized["result"]["episode_id"], "e");
    }

    #[test]
    fn disk_resource_telemetry_matches_generated_contract() {
        let schema = ContractSchema::bundled();
        let report = json!({"lease":{},"result":{"episode_id":"e","attempt_id":1,"execution_status":"completed","cleanup_status":"completed","resource_sample":{"workspace_memory_accounting":"task_cgroup_v1","duration_ms":10,"memory_peak_bytes":4096,"oom_killed":false,"disk_used_bytes":4096,"disk_quota_bytes":4096,"disk_quota_hit":true}}});
        let (normalized, invalid) = normalize_resource_telemetry(&report, &schema);
        assert!(!invalid);
        assert_eq!(
            normalized["result"]["resource_sample"]["disk_used_bytes"],
            4096
        );
    }
}
