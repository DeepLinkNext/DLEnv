//! Memory learning and sample acceptance within the existing repository transaction.
use super::*;
use crate::domain::{memory_profile, resource_estimate};

pub(super) fn record_memory_sample(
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
        Some(_) if sample.get("oom_killed").and_then(Value::as_bool).is_none() => {
            ("risk_only", "oom_observation_missing")
        }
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
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,failure_lower_bound_memory_bytes) VALUES(?,0,?,0,1,?,?) ON CONFLICT(profile_key) DO UPDATE SET failure_lower_bound_memory_bytes=MAX(online_profiles.failure_lower_bound_memory_bytes,excluded.failure_lower_bound_memory_bytes),version=online_profiles.version+CASE WHEN excluded.failure_lower_bound_memory_bytes>online_profiles.failure_lower_bound_memory_bytes THEN 1 ELSE 0 END,updated_at_ms=excluded.updated_at_ms", params![profile_key,initial_memory,now,observed]).map_err(db_error)?;
    }
    // Only a trusted (complete) peak may feed the provisional margin base.
    if memory_dim.0 == "trusted"
        && let Some(observed) = peak
    {
        tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,observed_peak_memory_bytes) VALUES(?,0,?,0,1,?,?) ON CONFLICT(profile_key) DO UPDATE SET observed_peak_memory_bytes=MAX(online_profiles.observed_peak_memory_bytes,excluded.observed_peak_memory_bytes),version=online_profiles.version+CASE WHEN excluded.observed_peak_memory_bytes>online_profiles.observed_peak_memory_bytes THEN 1 ELSE 0 END,updated_at_ms=excluded.updated_at_ms", params![profile_key,initial_memory,now,observed]).map_err(db_error)?;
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

    tx.execute("UPDATE resource_samples SET memory_evidence_version=CASE WHEN memory_trusted=1 THEN 1 ELSE 0 END,memory_prediction_at_dispatch=(SELECT json_extract(decision,'$.prediction_bytes') FROM dispatch_memory_decisions d WHERE d.episode_id=resource_samples.episode_id AND d.attempt_id=resource_samples.attempt_id) WHERE episode_id=? AND attempt_id=?",params![episode_id,attempt_id]).map_err(db_error)?;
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
    // Keep the pre-existing non-memory summaries for every accepted sample,
    // including samples whose memory dimension is also trusted.
    tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count) VALUES(?,0,?,0,1,?,?,?,?,?,?,?) ON CONFLICT(profile_key) DO UPDATE SET updated_at_ms=excluded.updated_at_ms,p95_cpu_millis=excluded.p95_cpu_millis,p95_processes=excluded.p95_processes,p95_disk_bytes=excluded.p95_disk_bytes,trusted_cpu_count=excluded.trusted_cpu_count,trusted_process_count=excluded.trusted_process_count,trusted_disk_count=excluded.trusted_disk_count",
        params![profile_key,initial_memory,now,p95_cpu_millis,p95_processes,p95_disk_bytes,trusted_cpu_count,trusted_process_count,trusted_disk_count]).map_err(db_error)?;
    if !trusted("memory") {
        // Only non-memory dimensions contributed trusted values: refresh
        // their observation statistics without touching memory estimate
        // state, trusted count, canary or freeze state.
        tx.execute("DELETE FROM resource_samples WHERE profile_key=? AND rowid NOT IN (SELECT rowid FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000)", params![profile_key,profile_key]).map_err(db_error)?;
        return Ok(());
    }
    tx.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms) VALUES(?,1,?, ?,1,?) ON CONFLICT(profile_key) DO UPDATE SET trusted_count=online_profiles.trusted_count+1,p95_memory_bytes=excluded.p95_memory_bytes,updated_at_ms=excluded.updated_at_ms,low_windows=0,canary_target_memory_bytes=NULL,canary_remaining=0",params![profile_key,initial_memory,p95,now]).map_err(db_error)?;
    decision_in(tx, plan, &profile_key, now, initial_memory, false)?;
    tx.execute("DELETE FROM resource_samples WHERE profile_key=? AND rowid NOT IN (SELECT rowid FROM resource_samples WHERE profile_key=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 1000)", params![profile_key,profile_key]).map_err(db_error)?;
    Ok(())
}

pub(super) fn migrate(db: &Connection) -> Result<()> {
    let tx = db.unchecked_transaction().map_err(db_error)?;
    for (table, column, definition) in [
        (
            "online_profiles",
            "memory_learned",
            "INTEGER NOT NULL DEFAULT 0",
        ),
        ("online_profiles", "memory_decision", "TEXT"),
        (
            "resource_samples",
            "memory_prediction_at_dispatch",
            "INTEGER",
        ),
        (
            "resource_samples",
            "memory_evidence_version",
            "INTEGER NOT NULL DEFAULT 0",
        ),
        ("placement_shadow_observations", "resource_decision", "TEXT"),
    ] {
        let exists: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?) WHERE name=?)",
                params![table, column],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if !exists {
            tx.execute_batch(&format!(
                "ALTER TABLE {table} ADD COLUMN {column} {definition};"
            ))
            .map_err(db_error)?;
            if table == "online_profiles" && column == "memory_learned" {
                tx.execute("UPDATE online_profiles SET memory_learned=1 WHERE trusted_count>=10 OR frozen=1",[]).map_err(db_error)?;
            }
        }
    }
    tx.execute_batch("CREATE TABLE IF NOT EXISTS dispatch_memory_decisions(episode_id TEXT NOT NULL,attempt_id INTEGER NOT NULL,decision TEXT NOT NULL,PRIMARY KEY(episode_id,attempt_id),FOREIGN KEY(episode_id,attempt_id) REFERENCES dispatches(episode_id,attempt_id));
        CREATE INDEX IF NOT EXISTS memory_profile_window ON resource_samples(profile_key,memory_evidence_version,memory_trusted,created_at_ms DESC);").map_err(db_error)?;
    tx.commit().map_err(db_error)
}

fn decision_in(
    tx: &rusqlite::Transaction<'_>,
    plan: &Value,
    key: &str,
    now: u64,
    fallback: u64,
    explicit: bool,
) -> Result<memory_profile::Decision> {
    let state = tx.query_row("SELECT effective_memory_bytes,memory_learned,observed_peak_memory_bytes,failure_lower_bound_memory_bytes,frozen FROM online_profiles WHERE profile_key=?",[key],|r| {
        let learned:bool=r.get(1)?;
        Ok(memory_profile::State{effective:if learned || r.get::<_,bool>(4)? {Some(r.get(0)?)} else {None},observed_peak:r.get(2)?,lower_bound:r.get(3)?,frozen:r.get(4)?})
    }).optional().map_err(db_error)?.unwrap_or_default();
    let mut statement=tx.prepare("SELECT memory_peak_bytes,memory_prediction_at_dispatch,created_at_ms FROM resource_samples WHERE profile_key=? AND memory_trusted=1 AND memory_evidence_version=1 AND created_at_ms>=? AND created_at_ms<=? ORDER BY created_at_ms DESC,episode_id DESC,attempt_id DESC LIMIT 100").map_err(db_error)?;
    let samples = statement
        .query_map(
            params![key, now.saturating_sub(memory_profile::WINDOW_MS), now],
            |r| {
                Ok(memory_profile::Sample {
                    peak: r.get(0)?,
                    prediction: r.get(1)?,
                    accepted_at_ms: r.get(2)?,
                })
            },
        )
        .map_err(db_error)?
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(db_error)?;
    let ceiling = resource_estimate::scheduling_estimate_ceiling(plan)
        .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
    let decision = memory_profile::predict(
        &state,
        &samples,
        now,
        plan["execution_kind"] == "instance_interaction",
        ceiling,
        fallback,
        explicit,
    )?;
    if !explicit && decision.prediction_bytes.is_some() && !state.frozen {
        let effective = i64::try_from(decision.effective_bytes)
            .map_err(|_| ControlError::new("RESOURCE_OVERFLOW"))?;
        tx.execute("UPDATE online_profiles SET version=version+CASE WHEN memory_learned=0 OR effective_memory_bytes<>? THEN 1 ELSE 0 END,effective_memory_bytes=?,memory_learned=1,memory_decision=? WHERE profile_key=?",params![effective,effective,encode(&serde_json::to_value(&decision).map_err(|_|ControlError::new("INVALID_JSON"))?)?,key]).map_err(db_error)?;
    }
    Ok(decision)
}

pub(super) fn estimate_in(
    tx: &rusqlite::Transaction<'_>,
    plan: &Value,
    enabled: bool,
    now: u64,
) -> Result<resource_estimate::ResourceEstimate> {
    let instance = plan["execution_kind"] == "instance_interaction";
    let mut estimate = if instance {
        resource_estimate::ResourceEstimate {
            resources: plan
                .get("scheduling_resources")
                .or_else(|| plan.pointer("/instance/resources"))
                .cloned()
                .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?,
            source: "request_spec",
            profile_version: 0,
            memory_decision: None,
        }
    } else {
        resource_estimate::resolve_estimate(plan, enabled)?
    };
    if !enabled {
        return Ok(estimate);
    }
    let key = match resource_estimate::scheduling_profile_key(plan) {
        Ok(key) => key,
        Err(e) if e.code == "MISSING_INSTANCE_IMAGE" => return Ok(estimate),
        Err(e) => return Err(e),
    };
    let explicit = !instance && estimate.source == "request_spec";
    let fallback = u64_field(&estimate.resources, "memory_bytes")?;
    let mut decision = decision_in(tx, plan, &key, now, fallback, explicit)?;
    if !explicit {
        estimate.resources["memory_bytes"] = json!(decision.reserved_bytes);
        estimate.source = match decision.confidence.as_str() {
            "trusted" => "online_profile",
            "cold" => {
                if instance {
                    "platform_default"
                } else {
                    estimate.source
                }
            }
            _ => "online_profile_provisional",
        };
        estimate.profile_version = tx
            .query_row(
                "SELECT version FROM online_profiles WHERE profile_key=?",
                [&key],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?
            .unwrap_or(0);
    }
    // Import/replay is a different working set: the first version reserves the
    // acknowledged budget and never resets the execution/model/time limits.
    if plan.get("checkpoint_resume").is_some_and(|v| !v.is_null()) && !explicit {
        decision.reserved_bytes = decision.reserved_bytes.max(decision.ceiling_bytes);
        estimate.resources["memory_bytes"] = json!(decision.reserved_bytes);
        decision.realized_margin_bytes = decision
            .prediction_bytes
            .map_or(0, |q| decision.reserved_bytes.saturating_sub(q));
        decision.margin_limited = decision
            .prediction_bytes
            .zip(decision.margin_bytes)
            .is_some_and(|(q, m)| {
                u128::from(decision.reserved_bytes) < u128::from(q) + u128::from(m)
            });
    }
    estimate.memory_decision = Some(decision);
    Ok(estimate)
}
