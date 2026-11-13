//! Worker admission, durable completion and restart recovery. Component
//! execution is supplied by EpisodeSupervisor; this boundary never reselects it.
use crate::infrastructure::repository::WorkerLedger;
use serde_json::Value;
use serde_json::json;
use std::path::{Path, PathBuf};
use uenv_common::ports::FileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::Result;
use uenv_runtime::event_spool::EventSpool;
use uenv_runtime::trajectory_writer::TrajectoryWriter;

/// Call at startup before admitting new work. Resource cleanup must refer to
/// the saved attempt, not all host processes/containers. No model/tool/scorer
/// is invoked while recovering an interrupted attempt.
pub fn recover_interrupted(
    ledger: &mut WorkerLedger,
    schema: &ContractSchema,
    files: &mut dyn FileStore,
    spool_root: &Path,
    now: u64,
    skip_episodes: &std::collections::BTreeSet<String>,
    mut cleanup: impl FnMut(&Value) -> Result<()>,
) -> Result<usize> {
    let interrupted: Vec<Value> = ledger
        .unfinished()?
        .into_iter()
        .filter(|dispatch| {
            !skip_episodes.contains(dispatch["plan"]["episode_id"].as_str().unwrap_or_default())
        })
        .collect();
    for dispatch in &interrupted {
        let selected_schema = ledger.execution_schema(&dispatch["plan"], schema)?;
        let schema = &selected_schema;
        if dispatch["plan"]["execution_kind"] == "instance_interaction" {
            // Preserve the identity written before side effects. Historical
            // pending sessions without that identity are unknown, not evidence
            // of absence; they require operator/provider reconciliation.
            let plan = &dispatch["plan"];
            let episode_id = plan["episode_id"].as_str().unwrap_or_default();
            let attempt_id = plan["attempt_id"].as_u64().unwrap_or(0);
            let saved_state = ledger.instance_state(episode_id, attempt_id)?;
            let not_started = saved_state
                .as_ref()
                .is_none_or(|state| state["handle"]["creation_state"] == "not_started");
            let saved_handle = saved_state.and_then(|state| match &state["handle"] {
                Value::Null | Value::Bool(_) => None,
                handle if handle.get("error").is_some() => None,
                handle if handle["creation_state"] == "not_started" => None,
                handle => Some(handle.clone()),
            });
            let cleanup_status = if let Some(handle) = saved_handle.as_ref() {
                ledger.record_instance_orphan(episode_id, attempt_id, Some(handle), now)?;
                "pending"
            } else if not_started {
                "completed"
            } else {
                ledger.record_instance_orphan(episode_id, attempt_id, None, now)?;
                "pending"
            };
            ledger.save_instance_state(
                episode_id,
                attempt_id,
                if cleanup_status == "completed" {
                    "closed"
                } else {
                    "unknown"
                },
                None,
                now,
            )?;
            let result = json!({
                "run_id": plan["run_id"], "episode_id": plan["episode_id"],
                "attempt_id": plan["attempt_id"], "execution_kind":"instance_interaction",
                "execution_status":"failed", "final_answer":[],
                "termination_reason":"environment_truncated", "cleanup_status":cleanup_status,
                "finished_at_ms":now,
                "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},
                "error":{"code":"WORKER_RESTART","phase":"cleanup","message":"WORKER_RESTART","retryable":false}
            });
            ledger.finish(&result, schema)?;
            continue;
        }
        let result = recover_claimed_attempt(
            schema,
            files,
            spool_root,
            dispatch,
            now,
            uenv_contracts::ControlError::retryable("WORKER_RESTART"),
            &mut cleanup,
        )?;
        ledger.finish(&result, schema)?;
    }
    Ok(interrupted.len())
}

/// Build a recovered result without holding the ledger. The caller commits it
/// with WorkerLedger::finish, which checks the claimed identity and immutability.
#[allow(clippy::too_many_arguments)]
pub fn recover_claimed_attempt(
    schema: &ContractSchema,
    files: &mut dyn FileStore,
    spool_root: &Path,
    dispatch: &Value,
    now: u64,
    failure: uenv_contracts::ControlError,
    mut cleanup: impl FnMut(&Value) -> Result<()>,
) -> Result<Value> {
    let plan = &dispatch["plan"];
    let cleanup_status = if cleanup(plan).is_ok() {
        "completed"
    } else {
        "failed"
    };
    if let Some(mut result) = TrajectoryWriter::recover_completed(plan, schema, spool_root, files)?
    {
        if cleanup_status != "completed" {
            result["cleanup_status"] = json!("failed");
        }
        return Ok(result);
    }
    let spool = EventSpool::open(spool_root, plan)?;
    let usage = spool.recovered_usage(&dispatch["consumed_usage"])?;
    let mut trace = TrajectoryWriter::recover_partial(plan, schema, spool_root)?;
    let started = trace
        .events()
        .first()
        .and_then(|e| e["occurred_at_ms"].as_u64())
        .unwrap_or(now);
    let execution_status = uenv_runtime::supervisor::execution_status_for(&failure.code);
    let error = json!({"code":failure.code,"phase":failure.phase.unwrap_or("persist"),"message":failure.code,"retryable":cleanup_status=="completed" && failure.retryable});
    trace.record("error", error.clone(), now)?;
    trace.record(
        "terminal",
        json!({"execution_status":execution_status,"usage":usage,"error":error}),
        now,
    )?;
    let reference = trace.seal(now, files)?;
    let result = json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],
            "dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"],"execution_status":execution_status,"cleanup_status":cleanup_status,
            "started_at_ms":started,"finished_at_ms":now,"usage":usage,"trajectory_ref":reference,"error":error});
    Ok(result)
}

/// Explicit operator recovery after automatic cleanup retries are exhausted.
/// The running coordinator remains responsible for Server cleanup confirmation.
/// Never rewrite the immutable EpisodeResult or reset the automatic retry cap.
pub fn recover_exhausted_cleanup(
    ledger: &mut WorkerLedger,
    episode_id: &str,
    mut cleanup: impl FnMut(&Value) -> Result<()>,
) -> Result<Value> {
    use uenv_contracts::ControlError;
    if !ledger.unfinished()?.is_empty() {
        return Err(ControlError::new("WORKER_RECOVERY_BUSY"));
    }
    let mut candidates = ledger
        .unresolved_cleanup()?
        .into_iter()
        .filter(|(dispatch, attempts)| {
            dispatch["plan"]["episode_id"].as_str() == Some(episode_id) && *attempts >= 3
        });
    let (dispatch, _) = candidates
        .next()
        .ok_or_else(|| ControlError::new("EXHAUSTED_CLEANUP_NOT_FOUND"))?;
    if candidates.next().is_some() {
        return Err(ControlError::new("AMBIGUOUS_CLEANUP_ATTEMPT"));
    }
    let plan = &dispatch["plan"];
    cleanup(plan)?;
    ledger.complete_cleanup(plan)?;
    Ok(
        json!({"run_id":plan["run_id"], "episode_id":plan["episode_id"],
        "attempt_id":plan["attempt_id"], "cleanup_completed":true,
        "server_confirmation":"pending_coordinator"}),
    )
}

/// Preserve the existing on-disk journal location; only Worker chooses it.
pub fn spool_directory(files_root: &Path) -> Result<PathBuf> {
    Ok(files_root
        .canonicalize()
        .map_err(|_| uenv_contracts::ControlError::new("STORAGE_IO_FAILED"))?
        .join("spool"))
}
