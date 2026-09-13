//! Worker admission, durable completion and restart recovery. Component
//! execution is supplied by EpisodeSupervisor; this boundary never reselects it.
use crate::infrastructure::repository::WorkerLedger;
use serde_json::Value;
use serde_json::json;
use uenv_common::ports::FileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::Result;
use uenv_runtime::event_spool::EventSpool;
use uenv_runtime::runtime::TrajectoryWriter;

/// Call at startup before admitting new work. Resource cleanup must refer to
/// the saved attempt, not all host processes/containers. No model/tool/scorer
/// is invoked while recovering an interrupted attempt.
pub fn recover_interrupted(
    ledger: &mut WorkerLedger,
    schema: &ContractSchema,
    files: &mut dyn FileStore,
    now: u64,
    mut cleanup: impl FnMut(&Value) -> Result<()>,
) -> Result<usize> {
    let interrupted = ledger.unfinished()?;
    for dispatch in &interrupted {
        recover_claimed_attempt(
            ledger,
            schema,
            files,
            dispatch,
            now,
            uenv_contracts::ControlError::retryable("WORKER_RESTART"),
            &mut cleanup,
        )?;
    }
    Ok(interrupted.len())
}

/// Recover only the specified claimed attempt; never sweep concurrent work.
#[allow(clippy::too_many_arguments)]
pub fn recover_claimed_attempt(
    ledger: &mut WorkerLedger,
    schema: &ContractSchema,
    files: &mut dyn FileStore,
    dispatch: &Value,
    now: u64,
    failure: uenv_contracts::ControlError,
    mut cleanup: impl FnMut(&Value) -> Result<()>,
) -> Result<Value> {
    let root = files
        .spool_root()
        .ok_or_else(|| uenv_contracts::ControlError::new("DURABLE_SPOOL_REQUIRED"))?;
    let plan = &dispatch["plan"];
    let cleanup_status = if cleanup(plan).is_ok() {
        "completed"
    } else {
        "failed"
    };
    if let Some(mut result) = TrajectoryWriter::recover_completed(plan, schema, &root, files)? {
        if cleanup_status != "completed" {
            result["cleanup_status"] = json!("failed");
        }
        ledger.finish(&result, schema)?;
        return Ok(result);
    }
    let spool = EventSpool::open(&root, plan)?;
    let usage = spool.recovered_usage(&dispatch["consumed_usage"])?;
    let mut trace = TrajectoryWriter::recover_partial(plan, schema, &root)?;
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
            "task_id":plan["task"]["task_id"],"execution_status":execution_status,"cleanup_status":cleanup_status,
            "started_at_ms":started,"finished_at_ms":now,"usage":usage,"trajectory_ref":reference,"error":error});
    ledger.finish(&result, schema)?;
    Ok(result)
}
