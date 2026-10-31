//! Durable attempt admission is separate from the model decision loop.
use crate::application::recovery::{recover_claimed_attempt, spool_directory};
use crate::infrastructure::repository::WorkerLedger;
use base64::Engine as _;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use std::time::Duration;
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
        })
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

    /// Record a pause request; the running attempt observes it at its next
    /// safe checkpoint boundary and finishes with a `paused` result.
    pub fn request_pause(&self, episode_id: &str) -> Result<()> {
        match &self.checkpoints {
            Some(store) => store.request_pause(episode_id, SystemClock.unix_time_ms()),
            None => Err(ControlError::new("CHECKPOINT_NOT_CONFIGURED")),
        }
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
        let digest = uenv_contracts::digest(&request["payload"])?;
        if let Some(saved) = self.instance_operation(&episode_id, attempt_id, operation_id)? {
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
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .record_instance_operation(
                &episode_id,
                attempt_id,
                operation_id,
                &digest,
                "in_progress",
                None,
                SystemClock.unix_time_ms(),
            )?;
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
                let parsed = InstanceHandle::from_json(&handle)?;
                let backend = self.instance_backend_for_handle(&parsed)?;
                let created = Arc::new(InstanceInteractionSupervisor::new(backend, parsed));
                guards.insert((episode_id.clone(), attempt_id), created.clone());
                created
            }
        };
        let result = match kind {
            "health" => supervisor.health(),
            "exec" => supervisor.exec(&request["payload"]),
            "upload" => {
                let path = request["payload"]["target_path"]
                    .as_str()
                    .ok_or_else(|| ControlError::new("INSTANCE_UPLOAD_PATH_MISSING"))?;
                let encoded = request["payload"]["content"]
                    .as_str()
                    .or_else(|| request["payload"]["content_b64"].as_str())
                    .ok_or_else(|| ControlError::new("INSTANCE_UPLOAD_CONTENT_MISSING"))?;
                let content = base64::engine::general_purpose::STANDARD
                    .decode(encoded)
                    .map_err(|_| ControlError::new("INSTANCE_UPLOAD_CONTENT_INVALID"))?;
                supervisor.upload(path, &content)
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
        };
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
        Ok(serde_json::json!({
            "operation_id": operation_id,
            "state": state,
            "payload": response
        }))
    }

    pub fn close_instance(&self, request: &Value) -> Result<Value> {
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
            .remove(&(episode_id.clone(), attempt_id));
        let saved_handle = self
            .instance_state(&episode_id, attempt_id)?
            .and_then(|state| state.get("handle").cloned());
        let mut remote_cleanup_state = "completed";
        if let Some(supervisor) = supervisor {
            if supervisor.close(3).is_err() {
                remote_cleanup_state = "orphan_pending";
                self.ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .record_instance_orphan(
                        &episode_id,
                        attempt_id,
                        saved_handle.as_ref(),
                        SystemClock.unix_time_ms(),
                    )?;
            }
        } else if let Some(saved) = self.instance_state(&episode_id, attempt_id)?
            && saved["state"] == "ready"
        {
            let handle = InstanceHandle::from_json(&saved["handle"])?;
            let backend = self.instance_backend_for_handle(&handle)?;
            if backend.close(&handle, 3).is_err() {
                remote_cleanup_state = "orphan_pending";
                self.ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .record_instance_orphan(
                        &episode_id,
                        attempt_id,
                        Some(&saved["handle"]),
                        SystemClock.unix_time_ms(),
                    )?;
            }
        }
        let now = SystemClock.unix_time_ms();
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .save_instance_state(
                &episode_id,
                attempt_id,
                if remote_cleanup_state == "completed" {
                    "closed"
                } else {
                    "unknown"
                },
                None,
                now,
            )?;
        let result = serde_json::json!({
            "run_id": dispatch["plan"]["run_id"],
            "episode_id": episode_id,
            "attempt_id": attempt_id,
            "execution_kind": "instance_interaction",
            "execution_status": "completed",
            "final_answer": [],
            "termination_reason": "environment_terminal",
            "started_at_ms": now,
            "finished_at_ms": now,
            "usage": {"generation_count": 0, "tool_call_count": 0, "output_token_count": 0},
            "cleanup_status": if remote_cleanup_state == "completed" { "completed" } else { "pending" }
        });
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .finish(&result, &self.schema)?;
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
        if !ledger.claim(
            dispatch,
            schema,
            string(&self.registration, "worker_id")?,
            self.epoch,
            SystemClock.unix_time_ms(),
            u64_field(&self.registration, "capacity")?,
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
                None,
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
                    // Open never created a session. Leaving the claim open for a
                    // later CloseInstance wedges Worker capacity until deadline
                    // whenever the client abandons a permanent prepare failure
                    // (e.g. LOCAL_INSTANCE_IMAGE_PULL_FAILED). Finish as failed
                    // with completed cleanup so Server releases the reservation;
                    // InstanceState(error) is still reported before the result.
                    let now = SystemClock.unix_time_ms();
                    let error_code = error.code.clone();
                    let result = serde_json::json!({
                        "run_id": plan["run_id"],
                        "episode_id": episode_id,
                        "attempt_id": attempt_id,
                        "execution_kind": "instance_interaction",
                        "execution_status": "failed",
                        "final_answer": [],
                        "termination_reason": "environment_truncated",
                        "cleanup_status": "completed",
                        "finished_at_ms": now,
                        "usage": {
                            "generation_count": 0,
                            "tool_call_count": 0,
                            "output_token_count": 0
                        },
                        "error": {
                            "code": error_code,
                            "phase": "prepare",
                            "message": error_code,
                            "retryable": false
                        }
                    });
                    let mut ledger = self
                        .ledger
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
                    ledger.save_instance_state(
                        &episode_id,
                        attempt_id,
                        "error",
                        Some(&serde_json::json!({"error": error_code})),
                        now,
                    )?;
                    ledger.finish(&result, schema)?;
                    drop(ledger);
                    self.after_finish(&result);
                    return Ok(Some(result));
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
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .finish(&result, schema)?;
        self.after_finish(&result);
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
            let _ = store.clear_pause(episode_id);
        } else {
            let _ = store.forget_episode(episode_id);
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
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .finish(&result, schema)?;
        self.after_finish(&result);
        Ok(Some(result))
    }

    fn open_instance(&self, plan: &Value) -> Result<()> {
        let timeout = u64_field(&plan["instance"], "session_timeout_ms")?;
        let budget = Duration::from_millis(timeout);
        let (handle, backend) = match instance_provider_mode() {
            InstanceProviderMode::Local => {
                let config = self
                    .local_docker
                    .clone()
                    .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED"))?;
                let client = LocalDockerClient::new(config);
                let handle = client.open(&plan["instance"], budget)?;
                let backend: Arc<dyn InstanceSessionBackend> = Arc::new(client);
                (handle, backend)
            }
            InstanceProviderMode::EnvGateway => {
                let control_url = std::env::var("UENV_ENV_GATEWAY_URL")
                    .map_err(|_| ControlError::new("ENV_GATEWAY_NOT_CONFIGURED"))?;
                let token = std::env::var("UENV_ENV_GATEWAY_TOKEN").unwrap_or_default();
                let client = EnvGatewayClient::new(&control_url, token, Duration::from_secs(30))?;
                let handle = client.open(&plan["instance"], budget)?;
                let backend: Arc<dyn InstanceSessionBackend> = Arc::new(client);
                (handle, backend)
            }
        };
        let episode_id = string(plan, "episode_id")?.to_owned();
        let attempt_id = u64_field(plan, "attempt_id")?;
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .save_instance_state(
                &episode_id,
                attempt_id,
                "ready",
                Some(&handle.to_json()),
                SystemClock.unix_time_ms(),
            )?;
        self.instance_supervisors
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?
            .insert(
                (episode_id, attempt_id),
                Arc::new(InstanceInteractionSupervisor::new(backend, handle)),
            );
        Ok(())
    }

    fn instance_backend_for_handle(
        &self,
        handle: &InstanceHandle,
    ) -> Result<Arc<dyn InstanceSessionBackend>> {
        let local = handle.container_id.is_some() || handle.url.starts_with("docker://");
        if local || instance_provider_mode() == InstanceProviderMode::Local {
            let config = self
                .local_docker
                .clone()
                .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED"))?;
            return Ok(Arc::new(LocalDockerClient::new(config)));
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
    pub fn abort_unclaimed(&self, dispatch: &Value) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .abort_unclaimed(
                dispatch,
                &self.schema,
                string(&self.registration, "worker_id")?,
                self.epoch,
                SystemClock.unix_time_ms(),
            )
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
        let candidates = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .instance_orphan_retries()?;
        if candidates.is_empty() {
            return Ok(());
        }
        for (dispatch, handle, _attempts) in candidates {
            let episode_id = string(&dispatch["plan"], "episode_id")?;
            let attempt_id = u64_field(&dispatch["plan"], "attempt_id")?;
            let remote = InstanceHandle::from_json(&handle)?;
            let backend = self.instance_backend_for_handle(&remote)?;
            if backend.close(&remote, 1).is_ok() {
                self.ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .mark_instance_orphan_completed(
                        &episode_id,
                        attempt_id,
                        SystemClock.unix_time_ms(),
                    )?;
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
    /// The caller invokes this only after the matching report RPC succeeded.
    pub fn acknowledge(&self, report: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .acknowledge(report)?;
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
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .request_cancel(id)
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
        Ok(
            serde_json::json!({"worker_id":self.registration["worker_id"],"timestamp_ms":SystemClock.unix_time_ms(),"active_leases":unfinished.iter().map(|d|d["lease"]["lease_id"].clone()).collect::<Vec<_>>(),"available_slots":u64_field(&self.registration,"capacity")?.saturating_sub(unfinished.len() as u64),"draining":false,"preparation_ready":true}),
        )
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
