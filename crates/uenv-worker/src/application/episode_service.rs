//! Durable attempt admission is separate from the model decision loop.
use crate::application::recovery::{recover_claimed_attempt, spool_directory};
use crate::infrastructure::repository::WorkerLedger;
use base64::Engine as _;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use std::time::Duration;
use uenv_common::lease::instance_deadline;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;
use uenv_contracts::u64_field;
use uenv_runtime::env_gateway::{
    EnvGatewayClient, InstanceHandle, InstanceInteractionSupervisor, InstanceSessionBackend,
};
use uenv_runtime::event_spool::EventSpool;
use uenv_runtime::local_instance::{LocalDockerClient, LocalDockerConfig};

#[cfg(test)]
#[path = "instance_lifecycle_tests.rs"]
mod instance_lifecycle_tests;

#[cfg(test)]
#[path = "checkpoint_pause_tests.rs"]
mod checkpoint_pause_tests;

pub struct WorkerEpisodeService {
    schema: Arc<ContractSchema>,
    registration: Value,
    epoch: u64,

    ledger: Mutex<WorkerLedger>,
    files: PathBuf,
    cleanup_gate: Mutex<()>,
    checkpoints: Option<Arc<crate::application::checkpoint::CheckpointStore>>,
    instance_supervisors: Mutex<BTreeMap<(String, u64), Arc<InstanceInteractionSupervisor>>>,
    local_docker: Option<LocalDockerConfig>,
    memory_observer: Option<Arc<super::available_resources::MemoryObserver>>,
    pub(super) recovering: Arc<std::sync::atomic::AtomicUsize>,
}
impl WorkerEpisodeService {
    pub fn new(
        schema: Arc<ContractSchema>,
        registration: Value,
        epoch: u64,

        ledger: WorkerLedger,
        files: PathBuf,
    ) -> Result<Self> {
        schema.validate("WorkerRegistration", &registration)?;
        Ok(Self {
            schema,
            registration,
            epoch,

            ledger: Mutex::new(ledger),
            files,
            cleanup_gate: Mutex::new(()),
            checkpoints: None,
            instance_supervisors: Mutex::new(BTreeMap::new()),
            local_docker: None,
            memory_observer: None,
            recovering: Default::default(),
        })
    }

    pub fn with_memory_observer(
        mut self,
        observer: Arc<super::available_resources::MemoryObserver>,
    ) -> Self {
        self.memory_observer = Some(observer);
        self
    }

    /// Enable Worker-local Docker instance sessions (default instance path).
    pub fn with_local_docker(mut self, config: LocalDockerConfig) -> Self {
        self.local_docker = Some(config);
        self
    }

    pub fn with_checkpoint_store(
        mut self,
        store: Arc<crate::application::checkpoint::CheckpointStore>,
    ) -> Self {
        self.checkpoints = Some(store);
        self
    }

    pub fn checkpoint_store(
        &self,
    ) -> Option<&Arc<crate::application::checkpoint::CheckpointStore>> {
        self.checkpoints.as_ref()
    }

    /// Fence pause to the exact accepted command. Hold the same ledger lock
    /// as finish + checkpoint cleanup so a late delivery cannot recreate state.
    pub fn request_pause(&self, dispatch: &Value) -> Result<()> {
        uenv_common::validation::validate_checkpoint_execution(&dispatch["plan"])?;
        let store = self
            .checkpoints
            .as_ref()
            .ok_or_else(|| ControlError::new("CHECKPOINT_NOT_CONFIGURED"))?;
        uenv_common::lease::verify_ownership(
            string(&self.registration, "worker_id")?,
            dispatch,
            self.epoch,
        )?;
        let episode_id = string(&dispatch["plan"], "episode_id")?;
        let attempt_id = u64_field(&dispatch["plan"], "attempt_id")?;
        let ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        let Some(active) = ledger.unfinished()?.into_iter().find(|accepted| {
            accepted["plan"]["episode_id"] == episode_id
                && accepted["plan"]["attempt_id"] == attempt_id
        }) else {
            // Unknown, paused and completed attempts never own a pause row.
            return Ok(());
        };
        if !uenv_contracts::same_json(&active, dispatch)? {
            return Err(ControlError::new("DISPATCH_IDENTITY_CONFLICT"));
        }
        store.request_pause(
            episode_id,
            attempt_id,
            string(&dispatch["lease"], "lease_id")?,
            SystemClock.unix_time_ms(),
        )
    }

    pub fn proxy_instance(&self, request: &Value) -> Result<Value> {
        let episode_id = string(request, "episode_id")?.to_owned();
        let attempt_id = u64_field(request, "attempt_id")?;
        let lease = request
            .get("lease")
            .ok_or_else(|| ControlError::new("INSTANCE_LEASE_MISSING"))?;
        let active = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?
            .into_iter()
            .find(|dispatch| {
                dispatch["plan"]["episode_id"] == episode_id
                    && dispatch["plan"]["attempt_id"] == attempt_id
            })
            .ok_or_else(|| ControlError::new("INSTANCE_ATTEMPT_NOT_ACTIVE"))?;
        if active["lease"] != *lease {
            return Err(ControlError::new("INSTANCE_LEASE_MISMATCH"));
        }
        let operation_id = string(request, "operation_id")?;
        let kind = string(request, "kind")?;
        let state = self
            .instance_state(&episode_id, attempt_id)?
            .ok_or_else(|| ControlError::new("INSTANCE_STATE_NOT_FOUND"))?;
        if state["state"] != "ready" {
            return Err(ControlError::new("INSTANCE_NOT_READY"));
        }
        // Operation identity includes its semantics, not just identically shaped
        // payload bytes. Claim under the same ledger lock as the lookup: two
        // callers must never both observe a missing ID and execute it.
        let digest = uenv_contracts::digest(&serde_json::json!({
            "kind": kind, "payload": request["payload"]
        }))?;
        let ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        if let Some(saved) = ledger.instance_operation(&episode_id, attempt_id, operation_id)? {
            if saved["payload_digest"] != digest {
                return Err(ControlError::new("INSTANCE_OPERATION_ID_CONFLICT"));
            }
            if saved["state"] == "in_progress" {
                return Err(ControlError::new("INSTANCE_OPERATION_IN_PROGRESS"));
            }
            return Ok(serde_json::json!({
                "operation_id": operation_id,
                "state": saved["state"],
                "payload": saved.get("response").cloned()
            }));
        }
        ledger.record_instance_operation(
            &episode_id,
            attempt_id,
            operation_id,
            &digest,
            "in_progress",
            None,
            SystemClock.unix_time_ms(),
        )?;
        drop(ledger);
        // Once claimed, every known failure must become a durable operation
        // result, including validation and concurrent session closure.
        let result = (|| {
            let handle = state
                .get("handle")
                .filter(|value| !value.is_null())
                .cloned()
                .ok_or_else(|| ControlError::new("INSTANCE_HANDLE_MISSING"))?;
            let supervisor = {
                let mut guards = self
                    .instance_supervisors
                    .lock()
                    .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
                if let Some(existing) = guards.get(&(episode_id.clone(), attempt_id)) {
                    existing.clone()
                } else {
                    if self
                        .instance_state(&episode_id, attempt_id)?
                        .is_none_or(|state| state["state"] != "ready")
                    {
                        return Err(ControlError::new("INSTANCE_NOT_READY"));
                    }
                    let parsed = InstanceHandle::from_json(&handle)?;
                    let backend = self.instance_backend_for_handle(&parsed, &active["plan"])?;
                    let created = Arc::new(InstanceInteractionSupervisor::new(backend, parsed));
                    guards.insert((episode_id.clone(), attempt_id), created.clone());
                    created
                }
            };
            match kind {
                "health" => supervisor.health(),
                "exec" => {
                    let payload = &request["payload"];
                    let command = exec_command_summary(payload);
                    let dd_like = command.split_whitespace().any(|token| token == "dd")
                        || command.contains("|dd")
                        || command.contains("dd ");
                    eprintln!(
                        "worker exec start episode_id={episode_id} operation_id={operation_id} dd_like={dd_like} command={command}"
                    );
                    let started = std::time::Instant::now();
                    let result = supervisor.exec(payload);
                    let elapsed_ms = started.elapsed().as_millis();
                    match &result {
                        Ok(_) => eprintln!(
                            "worker exec done episode_id={episode_id} operation_id={operation_id} state=completed elapsed_ms={elapsed_ms} dd_like={dd_like}"
                        ),
                        Err(error) => eprintln!(
                            "worker exec done episode_id={episode_id} operation_id={operation_id} state=error elapsed_ms={elapsed_ms} dd_like={dd_like} error={}",
                            error.code
                        ),
                    }
                    result
                }
                "upload" => {
                    let path = request["payload"]["target_path"]
                        .as_str()
                        .ok_or_else(|| ControlError::new("INSTANCE_UPLOAD_PATH_MISSING"))?;
                    let encoded = request["payload"]["content"]
                        .as_str()
                        .or_else(|| request["payload"]["content_b64"].as_str())
                        .ok_or_else(|| ControlError::new("INSTANCE_UPLOAD_CONTENT_MISSING"))?;
                    eprintln!(
                        "worker upload before decode episode_id={} target_path={} content_chars={} empty_field={}",
                        episode_id,
                        path,
                        encoded.len(),
                        encoded.is_empty()
                    );
                    let content = base64::engine::general_purpose::STANDARD
                        .decode(encoded)
                        .map_err(|_| ControlError::new("INSTANCE_UPLOAD_CONTENT_INVALID"))?;
                    eprintln!(
                        "worker upload after decode episode_id={} target_path={} decoded_bytes={} empty={}",
                        episode_id,
                        path,
                        content.len(),
                        content.is_empty()
                    );
                    let started = std::time::Instant::now();
                    let result = supervisor.upload(path, &content);
                    let elapsed_ms = started.elapsed().as_millis();
                    match &result {
                        Ok(_) => eprintln!(
                            "worker upload done episode_id={episode_id} target_path={path} decoded_bytes={} elapsed_ms={elapsed_ms} state=completed",
                            content.len()
                        ),
                        Err(error) => eprintln!(
                            "worker upload done episode_id={episode_id} target_path={path} decoded_bytes={} elapsed_ms={elapsed_ms} state=error error={}",
                            content.len(),
                            error.code
                        ),
                    }
                    result
                }
                "download" => {
                    let path = request["payload"]["source_path"]
                        .as_str()
                        .or_else(|| request["payload"]["path"].as_str())
                        .ok_or_else(|| ControlError::new("INSTANCE_DOWNLOAD_PATH_MISSING"))?;
                    supervisor.download(path).map(|content| {
                        let encoded = base64::engine::general_purpose::STANDARD.encode(content);
                        serde_json::json!({
                            "content": encoded,
                            "content_b64": encoded,
                        })
                    })
                }
                "download_dir" => {
                    let path = request["payload"]["path"]
                        .as_str()
                        .or_else(|| request["payload"]["source_dir"].as_str())
                        .ok_or_else(|| ControlError::new("INSTANCE_DOWNLOAD_DIR_PATH_MISSING"))?;
                    supervisor.download_dir(path).map(|content| {
                        let encoded = base64::engine::general_purpose::STANDARD.encode(content);
                        serde_json::json!({
                            "content": encoded,
                            "content_b64": encoded,
                        })
                    })
                }
                _ => Err(ControlError::new("INSTANCE_OPERATION_KIND_INVALID")),
            }
        })();
        let fatal = result
            .as_ref()
            .err()
            .filter(|error| {
                matches!(
                    error.code.as_str(),
                    "LOCAL_INSTANCE_EXEC_TIMEOUT"
                        | "LOCAL_INSTANCE_EXEC_OUTPUT_LIMIT"
                        | "LOCAL_INSTANCE_EXEC_UNKNOWN"
                )
            })
            .cloned();
        let (state, response) = match result {
            Ok(value) => ("completed", Some(value)),
            Err(error) => (
                "known_error",
                Some(serde_json::json!({"error": error.code})),
            ),
        };
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .record_instance_operation(
                &episode_id,
                attempt_id,
                operation_id,
                &digest,
                state,
                response.as_ref(),
                SystemClock.unix_time_ms(),
            )?;
        if let Some(error) = fatal {
            // Stop the actual container, including detached descendants. A
            // concurrent close may already have persisted its terminal result.
            match self.finish_instance(request, Some(&error)) {
                Ok(_) => {}
                Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {}
                Err(error) => return Err(error),
            }
        }
        Ok(serde_json::json!({
            "operation_id": operation_id,
            "state": state,
            "payload": response
        }))
    }

    pub fn close_instance(&self, request: &Value) -> Result<Value> {
        self.finish_instance(request, None)
    }

    /// Opening failures and fatal command failures use the same lifecycle as
    /// explicit close. Unknown resource state is retained as an orphan.
    fn finish_instance(&self, request: &Value, failure: Option<&ControlError>) -> Result<Value> {
        let _cleanup = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        let episode_id = string(request, "episode_id")?.to_owned();
        let attempt_id = u64_field(request, "attempt_id")?;
        let lease = request
            .get("lease")
            .ok_or_else(|| ControlError::new("INSTANCE_LEASE_MISSING"))?;
        let dispatch = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?
            .into_iter()
            .find(|d| {
                d["plan"]["episode_id"] == episode_id && d["plan"]["attempt_id"] == attempt_id
            })
            .ok_or_else(|| ControlError::new("INSTANCE_ATTEMPT_NOT_ACTIVE"))?;
        if dispatch["lease"] != *lease {
            return Err(ControlError::new("INSTANCE_LEASE_MISMATCH"));
        }
        let supervisor = self
            .instance_supervisors
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?
            .get(&(episode_id.clone(), attempt_id))
            .cloned();
        let saved_state = self.instance_state(&episode_id, attempt_id)?;
        let creation_not_started = saved_state.as_ref().is_none_or(|state| {
            state
                .pointer("/handle/creation_state")
                .and_then(Value::as_str)
                == Some("not_started")
        });
        let saved_handle = saved_state
            .and_then(|state| state.get("handle").cloned())
            .filter(|v| {
                !v.is_null() && v.get("error").is_none() && v["creation_state"] != "not_started"
            })
            .or_else(|| supervisor.as_ref().map(|s| s.handle_json()));
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .save_instance_state(
                &episode_id,
                attempt_id,
                "closing",
                saved_handle.as_ref(),
                SystemClock.unix_time_ms(),
            )?;
        let (cleaned, sample) = if let Some(supervisor) = supervisor {
            let cleaned = supervisor.close(3).is_ok();
            (cleaned, supervisor.resource_sample())
        } else if let Some(saved) = &saved_handle {
            let handle = InstanceHandle::from_json(saved)?;
            let backend = self.instance_backend_for_handle(&handle, &dispatch["plan"])?;
            let cleaned = backend.close(&handle, 3).is_ok();
            (cleaned, backend.resource_sample(&handle))
        } else {
            // Local open persists its deterministic handle before side effects.
            // A legacy gateway transport failure cannot prove non-creation.
            (creation_not_started, None)
        };
        let now = SystemClock.unix_time_ms();
        let mut result = serde_json::json!({
            "run_id": dispatch["plan"]["run_id"], "episode_id": episode_id,
            "attempt_id": attempt_id, "execution_kind": "instance_interaction",
            "execution_status": failure.map(|error| uenv_runtime::supervisor::execution_status_for(&error.code)).unwrap_or("completed"),
            "final_answer": [], "termination_reason": if failure.is_some() { "environment_truncated" } else { "environment_terminal" },
            "finished_at_ms": now,
            "usage": {"generation_count":0,"tool_call_count":0,"output_token_count":0},
            "cleanup_status": if cleaned { "completed" } else { "pending" }
        });
        if let Some(sample) = sample {
            result["resource_sample"] = sample;
        }
        if let Some(error) = failure {
            result["error"] = serde_json::json!({"code":error.code,"phase":"environment","message":error.code,"retryable":false});
        }
        let mut ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        if !cleaned {
            ledger.record_instance_orphan(&episode_id, attempt_id, saved_handle.as_ref(), now)?;
        }
        let error_handle = failure.map(|error| serde_json::json!({"error":error.code}));
        ledger.save_instance_state(
            &episode_id,
            attempt_id,
            if !cleaned {
                "unknown"
            } else if failure.is_some() {
                "error"
            } else {
                "closed"
            },
            if !cleaned {
                saved_handle.as_ref()
            } else {
                error_handle.as_ref()
            },
            now,
        )?;
        ledger.finish(&result, &self.schema)?;
        self.after_finish(&result);
        drop(ledger);
        self.instance_supervisors
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?
            .remove(&(episode_id, attempt_id));
        Ok(result)
    }

    pub fn instance_state(&self, episode_id: &str, attempt_id: u64) -> Result<Option<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .instance_state(episode_id, attempt_id)
    }

    pub fn instance_operation(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
    ) -> Result<Option<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .instance_operation(episode_id, attempt_id, operation_id)
    }
    /// `run` assembles the selected ports and invokes EpisodeSupervisor. It may
    /// not choose a different Agent, Backend or dataset after admission.
    pub fn execute(
        &self,
        dispatch: &Value,
        schema: &ContractSchema,
        run: impl FnOnce(&mut LocalFileStore) -> Result<Value>,
        cleanup: impl FnMut(&Value) -> Result<()>,
    ) -> Result<Option<Value>> {
        schema.validate("DispatchRequest", dispatch)?;
        let plan = &dispatch["plan"];
        let is_instance = plan["execution_kind"] == "instance_interaction";
        if !is_instance {
            if !self.registration["components"]
                .as_array()
                .is_some_and(|items| items.contains(&plan["backend"]["implementation"]))
            {
                return Err(ControlError::new("WORKER_COMPONENT_UNAVAILABLE"));
            }
            for capability in plan["required_capabilities"].as_array().unwrap() {
                if !self.registration["capabilities"]
                    .as_array()
                    .unwrap()
                    .contains(capability)
                {
                    return Err(ControlError::new("WORKER_CAPABILITY_MISMATCH"));
                }
            }
        }
        let mut files = LocalFileStore::open(&self.files)?;
        let mut ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        if !ledger.claim_checked(
            dispatch,
            schema,
            string(&self.registration, "worker_id")?,
            self.epoch,
            SystemClock.unix_time_ms(),
            u64_field(&self.registration, "capacity")?,
            |active| {
                // Only new claims reach this callback: complete duplicate
                // identity was checked by the same ledger transaction first.
                if self.recovering.load(std::sync::atomic::Ordering::SeqCst) != 0 {
                    return Err(ControlError::new("WORKER_RECOVERING"));
                }
                if dispatch["admission_mode"] != "resources" {
                    return Ok(());
                }
                if let Some(observer) = &self.memory_observer {
                    observer.admit(&self.registration, dispatch, active)
                } else if dispatch.pointer("/scheduling_estimate/decision").is_some() {
                    Err(ControlError::new("WORKER_OBSERVATION_STALE"))
                } else {
                    Ok(())
                }
            },
        )? {
            return Ok(None);
        }
        if plan["execution_kind"] == "instance_interaction" {
            let episode_id = string(plan, "episode_id")?.to_owned();
            let attempt_id = u64_field(plan, "attempt_id")?;
            ledger.save_instance_state(
                &episode_id,
                attempt_id,
                "pending",
                Some(&serde_json::json!({"creation_state":"not_started"})),
                SystemClock.unix_time_ms(),
            )?;
            drop(ledger);
            match self.open_instance(plan) {
                Ok(()) => {
                    // Instance sessions are owned by the supervisor and remain
                    // available for ProxyInstanceInteraction until CloseInstance.
                    // They must not enter the ordinary Agent supervisor.
                    return Ok(None);
                }
                Err(error) => {
                    let request = serde_json::json!({"episode_id":episode_id,"attempt_id":attempt_id,"lease":dispatch["lease"]});
                    return match self.finish_instance(&request, Some(&error)) {
                        Ok(result) => Ok(Some(result)),
                        // An explicit close can settle an opening attempt first.
                        Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => Ok(None),
                        Err(error) => Err(error),
                    };
                }
            }
        }
        drop(ledger); // Never hold a database lock across model or tool I/O.
        let execution = run(&mut files);
        let result = match execution {
            Ok(result) => result,
            Err(error) => recover_claimed_attempt(
                schema,
                &mut files,
                &spool_directory(&self.files)?,
                dispatch,
                SystemClock.unix_time_ms(),
                error,
                cleanup,
            )?,
        };
        if plan["execution_kind"] == "instance_interaction" {
            let state = if result["execution_status"] == "completed" {
                "closing"
            } else {
                "error"
            };
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .save_instance_state(
                    string(plan, "episode_id")?,
                    u64_field(plan, "attempt_id")?,
                    state,
                    None,
                    SystemClock.unix_time_ms(),
                )?;
        }
        {
            let mut ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            ledger.finish(&result, schema)?;
            // Report readers and a subsequent claim cannot pass this boundary
            // before the prior attempt's checkpoint bookkeeping finishes.
            self.after_finish(&result);
        }
        Ok(Some(result))
    }

    /// Checkpoint bookkeeping after a durable result: a paused episode keeps
    /// its ledger and consumes the pause request; a terminal episode releases
    /// all checkpoint state for the rollout.
    fn after_finish(&self, result: &Value) {
        let Some(store) = &self.checkpoints else {
            return;
        };
        let episode_id = result["episode_id"].as_str().unwrap_or_default();
        if result["execution_status"] == "paused" {
            if let Err(error) =
                store.clear_pause(episode_id, result["attempt_id"].as_u64().unwrap_or(0))
            {
                eprintln!(
                    "Checkpoint cleanup deferred until result acknowledgement: {episode_id}: {error}"
                );
            }
        } else {
            if let Err(error) = store.forget_episode(episode_id) {
                eprintln!(
                    "Checkpoint cleanup deferred until result acknowledgement: {episode_id}: {error}"
                );
            }
        }
    }

    /// Re-execute an interrupted attempt from its committed checkpoint after
    /// a Worker restart. The original ledger claim is still open, so this
    /// bypasses claim; the caller supplies execution with a dispatch whose
    /// Plan carries `checkpoint_resume`. Failure falls back to the existing
    /// claimed-attempt recovery against the original dispatch.
    pub fn execute_resumed(
        &self,
        dispatch: &Value,
        schema: &ContractSchema,
        run: impl FnOnce(&mut LocalFileStore) -> Result<Value>,
        cleanup: impl FnMut(&Value) -> Result<()>,
    ) -> Result<Option<Value>> {
        let plan = &dispatch["plan"];
        let episode_id = string(plan, "episode_id")?;
        let attempt_id = u64_field(plan, "attempt_id")?;
        {
            let ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            let still_open = ledger.unfinished()?.iter().any(|open| open == dispatch);
            if !still_open {
                return Ok(None);
            }
            let _ = (episode_id, attempt_id);
        }
        let mut files = LocalFileStore::open(&self.files)?;
        let result = match run(&mut files) {
            Ok(result) => result,
            Err(error) => recover_claimed_attempt(
                schema,
                &mut files,
                &spool_directory(&self.files)?,
                dispatch,
                SystemClock.unix_time_ms(),
                error,
                cleanup,
            )?,
        };
        {
            let mut ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            ledger.finish(&result, schema)?;
            // Report readers and a subsequent claim cannot pass this boundary
            // before the prior attempt's checkpoint bookkeeping finishes.
            self.after_finish(&result);
        }
        Ok(Some(result))
    }

    fn open_instance(&self, plan: &Value) -> Result<()> {
        let timeout = instance_deadline(plan)?.saturating_sub(SystemClock.unix_time_ms());
        if timeout == 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_READY_TIMEOUT"));
        }
        let budget = Duration::from_millis(timeout);
        let episode_id = string(plan, "episode_id")?.to_owned();
        let attempt_id = u64_field(plan, "attempt_id")?;
        let handle = match instance_provider_mode() {
            InstanceProviderMode::Local => {
                let config = self
                    .local_docker
                    .clone()
                    .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED"))?;
                let client = Arc::new(LocalDockerClient::new(config, plan.clone()));
                let pending = client.pending_handle()?;
                let opening = self
                    .cleanup_gate
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
                if self.is_attempt_cancelled(&episode_id, attempt_id)?
                    || !self
                        .ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                        .unfinished()?
                        .iter()
                        .any(|dispatch| {
                            dispatch["plan"]["episode_id"] == episode_id
                                && dispatch["plan"]["attempt_id"] == attempt_id
                        })
                {
                    return Err(ControlError::new("EPISODE_CANCELLED"));
                }
                // The identity is durable before image preparation or Docker
                // requests. Recovery can always reconcile the original attempt.
                self.ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .save_instance_state(
                        &episode_id,
                        attempt_id,
                        "pending",
                        Some(&pending.to_json()),
                        SystemClock.unix_time_ms(),
                    )?;
                self.instance_supervisors
                    .lock()
                    .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?
                    .insert(
                        (episode_id.clone(), attempt_id),
                        Arc::new(InstanceInteractionSupervisor::new(client.clone(), pending)),
                    );
                drop(opening);
                client.open(&plan["instance"], budget)?
            }
            InstanceProviderMode::EnvGateway => {
                let control_url = std::env::var("UENV_ENV_GATEWAY_URL")
                    .map_err(|_| ControlError::new("ENV_GATEWAY_NOT_CONFIGURED"))?;
                let token = std::env::var("UENV_ENV_GATEWAY_TOKEN").unwrap_or_default();
                let client = Arc::new(EnvGatewayClient::new(
                    &control_url,
                    token,
                    Duration::from_secs(30),
                )?);
                self.open_gateway_instance(plan, client, budget)?
            }
        };
        let _opening = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        let ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        if !ledger.unfinished()?.iter().any(|dispatch| {
            dispatch["plan"]["episode_id"] == episode_id
                && dispatch["plan"]["attempt_id"] == attempt_id
        }) {
            return Err(ControlError::new("EPISODE_CANCELLED"));
        }
        ledger.save_instance_state(
            &episode_id,
            attempt_id,
            "ready",
            Some(&handle.to_json()),
            SystemClock.unix_time_ms(),
        )?;
        Ok(())
    }

    fn open_gateway_instance(
        &self,
        plan: &Value,
        client: Arc<EnvGatewayClient>,
        budget: Duration,
    ) -> Result<InstanceHandle> {
        let episode_id = string(plan, "episode_id")?;
        let attempt_id = u64_field(plan, "attempt_id")?;
        let started = std::time::Instant::now();
        // The provider cannot supply an identity before POST returns. Keep this
        // short creation transaction in the existing cleanup domain so cancel
        // cannot finish between remote creation and durable handle publication.
        // It may delay other cleanup by the configured HTTP timeout (30s in
        // production); readiness polling below holds no cleanup or ledger lock.
        let opening = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        {
            let ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            if ledger.is_attempt_cancelled(episode_id, attempt_id)?
                || !ledger.unfinished()?.iter().any(|dispatch| {
                    dispatch["plan"]["episode_id"] == episode_id
                        && dispatch["plan"]["attempt_id"] == attempt_id
                })
            {
                return Err(ControlError::new("EPISODE_CANCELLED"));
            }
            ledger.save_instance_state(
                episode_id,
                attempt_id,
                "pending",
                None,
                SystemClock.unix_time_ms(),
            )?;
        }
        let handle = client.create(&plan["instance"])?;
        self.instance_supervisors
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?
            .insert(
                (episode_id.to_owned(), attempt_id),
                Arc::new(InstanceInteractionSupervisor::new(
                    client.clone(),
                    handle.clone(),
                )),
            );
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .save_instance_state(
                episode_id,
                attempt_id,
                "pending",
                Some(&handle.to_json()),
                SystemClock.unix_time_ms(),
            )?;
        drop(opening);
        client.wait_ready(&handle, budget.saturating_sub(started.elapsed()), || {
            if self.is_attempt_cancelled(episode_id, attempt_id)?
                || self
                    .instance_state(episode_id, attempt_id)?
                    .is_none_or(|state| state["state"] != "pending")
            {
                Err(ControlError::new("EPISODE_CANCELLED"))
            } else {
                Ok(())
            }
        })?;
        Ok(handle)
    }

    fn instance_backend_for_handle(
        &self,
        handle: &InstanceHandle,
        plan: &Value,
    ) -> Result<Arc<dyn InstanceSessionBackend>> {
        let local = handle.container_id.is_some() || handle.url.starts_with("docker://");
        // Recovery follows the persisted resource owner. A deployment default
        // only selects new instances and cannot turn an existing HTTP handle
        // into a Docker container.
        if local {
            let config = self
                .local_docker
                .clone()
                .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED"))?;
            return Ok(Arc::new(LocalDockerClient::new(config, plan.clone())));
        }
        let control_url = std::env::var("UENV_ENV_GATEWAY_URL")
            .map_err(|_| ControlError::new("ENV_GATEWAY_NOT_CONFIGURED"))?;
        let token = std::env::var("UENV_ENV_GATEWAY_TOKEN").unwrap_or_default();
        Ok(Arc::new(EnvGatewayClient::new(
            &control_url,
            token,
            Duration::from_secs(30),
        )?))
    }
    /// Abort exactly the authenticated assignment. Unclaimed work and instance
    /// sessions finish here; an Agent runner still owns its asynchronous result.
    pub fn abort_dispatch(&self, dispatch: &Value) -> Result<bool> {
        let unclaimed = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .abort_unclaimed(
                dispatch,
                &self.schema,
                string(&self.registration, "worker_id")?,
                self.epoch,
                SystemClock.unix_time_ms(),
            )?;
        if unclaimed {
            return Ok(true);
        }
        if dispatch["plan"]["execution_kind"] != "instance_interaction" {
            return Ok(false);
        }
        // The ledger has validated the complete dispatch and recorded an
        // attempt-scoped cancellation before cleanup can race instance opening.
        // Do not use request_cancel(id): a late command must not cancel a later
        // attempt of this episode.
        let request = serde_json::json!({
            "episode_id": dispatch["plan"]["episode_id"],
            "attempt_id": dispatch["plan"]["attempt_id"],
            "lease": dispatch["lease"],
        });
        match self.finish_instance(&request, Some(&ControlError::new("EPISODE_CANCELLED"))) {
            Ok(_) => Ok(true),
            // Duplicate AbortDispatch, close or expiry may have settled it.
            Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => Ok(true),
            Err(error) => Err(error),
        }
    }
    pub fn has_pending_cleanup(&self) -> Result<bool> {
        Ok(!self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unresolved_cleanup()?
            .is_empty())
    }

    pub fn retry_instance_orphans(&self) -> Result<()> {
        let now = SystemClock.unix_time_ms();
        // Orphans without a durable handle cannot be closed; abandon them so
        // confirm_cleanup(completed) can release Server capacity instead of
        // holding a reservation forever.
        let abandoned = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .abandon_unclosable_instance_orphans(now)?;
        for (episode_id, attempt_id) in abandoned {
            eprintln!(
                "Worker abandoned unclosable instance orphan episode={episode_id} attempt={attempt_id}"
            );
        }

        let candidates = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .instance_orphan_retries()?;
        if candidates.is_empty() {
            return Ok(());
        }
        for (dispatch, handle, attempts) in candidates {
            let episode_id = string(&dispatch["plan"], "episode_id")?;
            let attempt_id = u64_field(&dispatch["plan"], "attempt_id")?;
            let remote = match InstanceHandle::from_json(&handle) {
                Ok(remote) => remote,
                Err(error) => {
                    eprintln!(
                        "Worker instance orphan handle decode failed episode={episode_id}: {} {}",
                        error.code, error
                    );
                    let _ = self
                        .ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                        .mark_instance_orphan_completed(&episode_id, attempt_id, now);
                    continue;
                }
            };
            let backend = match self.instance_backend_for_handle(&remote, &dispatch["plan"]) {
                Ok(backend) => backend,
                Err(error) => {
                    eprintln!(
                        "Worker instance orphan backend unavailable episode={episode_id}: {} {}",
                        error.code, error
                    );
                    // Count the failed attempt; after 3 abandons for capacity release.
                    let _ = self
                        .ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                        .bump_instance_orphan_attempt(&episode_id, attempt_id, now);
                    continue;
                }
            };
            match backend.close(&remote, 1) {
                Ok(()) => {
                    self.ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                        .mark_instance_orphan_completed(&episode_id, attempt_id, now)?;
                }
                Err(error) => {
                    eprintln!(
                        "Worker instance orphan close deferred episode={episode_id} attempt={attempts}: {} {}",
                        error.code, error
                    );
                    let ledger = self
                        .ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
                    ledger.bump_instance_orphan_attempt(&episode_id, attempt_id, now)?;
                    // attempts in the row is pre-bump; abandon once we reach 3 tries.
                    if attempts.saturating_add(1) >= 3 {
                        let _ = ledger.mark_instance_orphan_completed(
                            &episode_id,
                            attempt_id,
                            now,
                        );
                        eprintln!(
                            "Worker abandoned instance orphan after retries episode={episode_id} attempt={attempt_id}"
                        );
                    }
                }
            }
        }
        Ok(())
    }
    pub fn retry_cleanup(&self, mut cleanup: impl FnMut(&Value) -> Result<()>) -> Result<()> {
        let _guard = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        let pending = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unresolved_cleanup()?;
        for (dispatch, attempts) in pending {
            if attempts >= 3 {
                continue;
            }
            let plan = &dispatch["plan"];
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .begin_cleanup(plan)?;
            // Reserve the retry durably, then release the DB lock before I/O.
            match cleanup(plan) {
                Ok(()) => self
                    .ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .complete_cleanup(plan)?,
                Err(error) => eprintln!("Attempt resource cleanup deferred: {}", error.code),
            }
        }
        // Durable resource cleanup must proceed even if a spool cannot be removed.
        self.cleanup_confirmed_spools_inner()
    }
    pub fn pending_cleanups(&self) -> Result<Vec<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_cleanups()
    }
    pub fn acknowledge_cleanup(&self, c: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .acknowledge_cleanup(c)
    }
    pub fn ready_to_stop(&self) -> Result<bool> {
        let ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        ledger.ready_to_stop()
    }
    pub fn pending_reports(&self) -> Result<Vec<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_reports()
    }
    /// Confirm paused and terminal reports only after their RPC succeeded.
    /// Retry checkpoint cleanup before clearing the outbox, preserving any
    /// already admitted successor attempt under the same ledger lock.
    pub fn reporting(&self, report: &Value) {
        if let Some(store) = &self.checkpoints {
            store.reporting(report);
        }
    }
    pub fn preparation_pressure_check(&self) -> Result<()> {
        if let Some(observer) = &self.memory_observer {
            let active = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .unfinished()?;
            if observer.observation(&self.registration, &active)["state"] != "normal" {
                return Err(ControlError::new("WORKER_PRESSURE_BLOCKED"));
            }
        }
        Ok(())
    }
    pub fn acknowledge(&self, report: &Value) -> Result<()> {
        self.acknowledge_delivery(report, true)
    }
    pub fn acknowledge_delivery(&self, report: &Value, accepted: bool) -> Result<()> {
        {
            let mut ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            ledger.validate_acknowledgement(report)?;
            {
                let episode_id = string(&report["result"], "episode_id")?;
                // execute() persists claim under this same lock before it
                // invokes ManagedExecutor/import_resume. A resume which won
                // that race owns this prefix until its own finish; otherwise
                // a later claim imports the portable state after this cleanup.
                if !ledger
                    .unfinished()?
                    .iter()
                    .any(|dispatch| dispatch["plan"]["episode_id"] == episode_id)
                {
                    if let Some(store) = &self.checkpoints {
                        store.forget_episode(episode_id)?;
                    }
                }
            }
            // The Server already accepted the report after all portable
            // files uploaded. Keep the outbox unacked if checkpoint cleanup
            // fails so the existing reporting retry can finish this operation.
            ledger.acknowledge_delivery(report, accepted)?;
            if let Some(store) = &self.checkpoints {
                if let Err(error) = store.delivery_observed(report, accepted) {
                    eprintln!("Recovery cost observation unavailable: {}", error.code);
                }
            }
        }
        let _guard = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        self.cleanup_confirmed_spools_inner()
    }
    fn cleanup_confirmed_spools_inner(&self) -> Result<()> {
        let plans = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_spool_cleanup(32)?;
        let _files = LocalFileStore::open(&self.files)?;
        let root = spool_directory(&self.files)?;
        let mut first_error = None;
        for plan in plans {
            if let Err(error) = EventSpool::clear_acknowledged(&root, &plan) {
                eprintln!("Acknowledged spool cleanup deferred: {}", error.code);
                if first_error.is_none() {
                    first_error = Some(error);
                }
                continue;
            }
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .mark_spool_cleared(&plan)?;
        }
        // This is housekeeping for already acknowledged results. Keep failed
        // rows pending, without stopping heartbeats or unrelated result reports.
        if let Some(error) = first_error {
            eprintln!("Spool housekeeping will retry: {}", error.code);
        }
        Ok(())
    }
    pub fn files_directory(&self) -> &std::path::Path {
        &self.files
    }
    pub fn execution_schema(&self, identity: &Value) -> Result<Arc<ContractSchema>> {
        Ok(Arc::new(
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .execution_schema(identity, &self.schema)?,
        ))
    }
    pub fn schema(&self) -> &Arc<ContractSchema> {
        &self.schema
    }
    pub fn replay_preparation(&self, request: &Value) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .replay_preparation(request)
    }
    pub fn save_preparation(&self, request: &Value, report: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .save_preparation(request, report)
    }
    pub fn invalidate_preparation(&self, key: &str) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .invalidate_preparation(key, self.registration["instance_id"].as_str().unwrap_or(""))
    }
    pub fn preparation_reports(&self) -> Result<Vec<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .preparation_reports()
    }
    pub fn acknowledge_preparation(&self, report: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .acknowledge_preparation(report)
    }
    pub fn registration(&self) -> &Value {
        &self.registration
    }
    pub fn request_cancel(&self, id: &str) -> Result<()> {
        let instances = {
            let mut ledger = self
                .ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
            ledger.request_cancel(id)?;
            ledger
                .unfinished()?
                .into_iter()
                .filter(|dispatch| {
                    dispatch["plan"]["episode_id"] == id
                        && dispatch["plan"]["execution_kind"] == "instance_interaction"
                })
                .collect::<Vec<_>>()
        };
        for dispatch in instances {
            let request = serde_json::json!({"episode_id":id,"attempt_id":dispatch["plan"]["attempt_id"],"lease":dispatch["lease"]});
            match self.finish_instance(&request, Some(&ControlError::new("EPISODE_CANCELLED"))) {
                Ok(_) => {}
                Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }

    /// Called by the existing Worker maintenance/report loop. Idle interactive
    /// sessions still consume their absolute task/TTL budget.
    pub fn expire_instances(&self, now: u64) -> Result<()> {
        let dispatches = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?;
        for dispatch in dispatches {
            let plan = &dispatch["plan"];
            if plan["execution_kind"] != "instance_interaction" {
                continue;
            }
            if now < instance_deadline(plan)? {
                continue;
            }
            let request = serde_json::json!({"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"lease":dispatch["lease"]});
            match self.finish_instance(
                &request,
                Some(&ControlError::new("INSTANCE_SESSION_TIMEOUT")),
            ) {
                Ok(_) => {}
                Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
    pub fn cancel_instances(&self) -> Result<()> {
        let ids = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?
            .into_iter()
            .filter(|dispatch| dispatch["plan"]["execution_kind"] == "instance_interaction")
            .filter_map(|dispatch| dispatch["plan"]["episode_id"].as_str().map(str::to_owned))
            .collect::<Vec<_>>();
        for id in ids {
            self.request_cancel(&id)?;
        }
        Ok(())
    }
    pub fn is_attempt_cancelled(&self, id: &str, attempt: u64) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .is_attempt_cancelled(id, attempt)
    }
    pub fn is_cancelled(&self, id: &str) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .is_cancelled(id)
    }
    pub fn heartbeat(&self) -> Result<Value> {
        let unfinished = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?;
        let mut heartbeat = serde_json::json!({"worker_id":self.registration["worker_id"],"timestamp_ms":SystemClock.unix_time_ms(),"active_leases":unfinished.iter().map(|d|d["lease"]["lease_id"].clone()).collect::<Vec<_>>(),"available_slots":u64_field(&self.registration,"capacity")?.saturating_sub(unfinished.len() as u64),"draining":false,"preparation_ready":true});
        if let Some(observer) = &self.memory_observer {
            heartbeat["resource_observation"] =
                observer.observation(&self.registration, &unfinished);
        }
        if let Some(store) = &self.checkpoints {
            store.sample_phase_resources();
            // Old/test stores without an identity have no pressure evidence.
            if let Ok(mut candidates) = store.candidates() {
                candidates.retain(|c| unfinished.iter().any(|d| d["lease"] == c["lease"]));
                if let Some(observer) = &self.memory_observer {
                    for candidate in &mut candidates {
                        if let Some(dispatch) =
                            unfinished.iter().find(|d| d["lease"] == candidate["lease"])
                        {
                            if let Some(memory) = observer.attempt_memory(&dispatch["plan"]) {
                                candidate["memory_bytes"] = json!(memory);
                            }
                        }
                    }
                }
                heartbeat["checkpoint_candidates"] = json!(candidates);
            }
            heartbeat["checkpoint_cost_samples"] = json!(store.cost_samples()?);
        }
        Ok(heartbeat)
    }
}

fn exec_command_summary(payload: &Value) -> String {
    let raw = payload
        .get("command")
        .and_then(Value::as_str)
        .map(|value| value.to_owned())
        .or_else(|| {
            payload.get("argv").and_then(Value::as_array).map(|argv| {
                argv.iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join(" ")
            })
        })
        .unwrap_or_default()
        .replace('\n', "\\n");
    if raw.chars().count() <= 240 {
        raw
    } else {
        format!("{}…", raw.chars().take(240).collect::<String>())
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum InstanceProviderMode {
    /// Default: open instances with the Worker's configured Docker engine.
    Local,
    /// Explicit legacy path: `UENV_INSTANCE_PROVIDER=env_gateway` plus gateway URL.
    EnvGateway,
}

/// Provider selection. Local is default whenever Docker is the intended path.
/// External env-gateway is never chosen implicitly from URL alone.
fn instance_provider_mode() -> InstanceProviderMode {
    match std::env::var("UENV_INSTANCE_PROVIDER")
        .unwrap_or_default()
        .to_ascii_lowercase()
        .as_str()
    {
        "env_gateway" | "gateway" | "remote" => InstanceProviderMode::EnvGateway,
        _ => InstanceProviderMode::Local,
    }
}

/// True when this Worker should advertise local instance placement capability.
pub fn local_instance_capability_enabled(docker_configured: bool) -> bool {
    docker_configured && instance_provider_mode() == InstanceProviderMode::Local
}

/// True when the explicit legacy remote gateway provider is active.
pub fn env_gateway_capability_enabled() -> bool {
    instance_provider_mode() == InstanceProviderMode::EnvGateway
        && std::env::var_os("UENV_ENV_GATEWAY_URL").is_some()
}
