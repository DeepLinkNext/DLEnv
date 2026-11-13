//! Transaction boundary. Applications depend on this port, not SQL.
use serde_json::Value;
use std::sync::Arc;
use std::sync::Mutex;
use uenv_contracts::ContractSchema;
use uenv_contracts::Result;
pub type SharedEpisodeRepository = Arc<Mutex<Box<dyn EpisodeRepository>>>;
pub trait EpisodeRepository: Send + crate::domain::run_management::RunManagementRepository {
    fn warm_resources(&mut self, request: &Value, now: u64) -> Result<Value>;
    fn warmup_status(&self, intent: &str) -> Result<Value>;
    fn prepare_waiting(&mut self, now: u64) -> Result<()>;
    fn preparation_commands(&self, worker: &str) -> Result<Vec<(Value, bool)>>;
    fn report_preparation(&mut self, worker: &str, report: &Value, now: u64) -> Result<()>;
    fn storage_identity(&self) -> Result<String>;
    fn retention_snapshot(&self, now: u64) -> Result<crate::domain::retention::RetentionSnapshot>;
    fn result_retention_snapshot(
        &self,
        now: u64,
    ) -> Result<crate::domain::retention::RetentionSnapshot>;
    fn result_files_expires_at(&self, episode: &str, attempt: u64) -> Result<Option<u64>>;
    fn record_reclaimed_file(&self, reference: &Value) -> Result<()>;
    fn reserve_attempt_file(&mut self, worker: &str, request: &Value) -> Result<()>;
    fn scheduling_metrics(&self) -> Result<crate::domain::monitoring::SchedulingMetrics>;
    fn shadow_gate_status(&self) -> Result<crate::domain::monitoring::ShadowGateStatus>;
    /// Audited, operator-reviewed recovery from an automatically frozen resource profile.
    fn thaw_resource_profile(
        &mut self,
        profile_key: &str,
        actor: &str,
        reason: &str,
        now: u64,
    ) -> Result<u64>;
    fn record_input_file(&mut self, reference: &Value) -> Result<()>;
    fn has_input_file(&self, reference: &Value) -> Result<bool>;
    /// Read-only preflight. The final submission transaction repeats validation.
    fn submission_snapshot(
        &self,
        batch: &Value,
        schema: &ContractSchema,
    ) -> Result<(Option<Value>, std::collections::BTreeMap<String, Value>)>;
    fn submit(
        &mut self,
        batch: &Value,
        schema: &ContractSchema,
        resolve: &dyn Fn(&Value, &Value) -> Result<Value>,
    ) -> Result<Value>;
    fn dispatch(
        &mut self,
        episode_id: &str,
        worker: &Value,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Value>;
    fn accept_result(&mut self, report: &Value, schema: &ContractSchema, now: u64) -> Result<()>;
    fn expire_deadlines(&mut self, now: u64) -> Result<usize>;
    fn queued(&self, now: u64, limit: usize) -> Result<Vec<String>>;
    /// In-flight dispatches for a worker: (dispatch, cancelled, pause_requested).
    fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool, bool)>>;
    fn file_dispatch(&self, worker_id: &str, request: &Value) -> Result<Value>;
    fn grant_attempt_file(&mut self, worker_id: &str, request: &Value) -> Result<()>;
    fn attempt_file_references(
        &self,
        episode_id: &str,
        attempt_id: u64,
    ) -> Result<std::collections::BTreeSet<Vec<u8>>>;
    fn verify_report_worker(&self, worker_id: &str, report: &Value) -> Result<()>;
    /// Original dispatch supplies the pinned component schemas for result validation.
    fn attempt_dispatch(&self, episode_id: &str, attempt_id: u64) -> Result<Value>;
    fn attempt_result(&self, episode_id: &str, attempt_id: u64) -> Result<Value>;
    fn trajectory_expires_at(&self, episode_id: &str, attempt_id: u64) -> Result<u64>;
    fn is_report_accepted(&self, report: &Value) -> Result<bool>;
    fn result_events(&self, query: &Value) -> Result<Vec<Value>>;
    fn cancel_episode(&mut self, request: &Value, now: u64) -> Result<()>;
    fn pause_episode(&mut self, request: &Value, now: u64) -> Result<()>;
    /// Latest committed checkpoint manifest of a paused episode.
    fn paused_checkpoint(&self, episode_id: &str) -> Result<Value>;
    fn resume_episode(
        &mut self,
        episode_id: &str,
        state: &Value,
        schema: &ContractSchema,
        now: u64,
    ) -> Result<()>;
    fn cancel_run(&mut self, run_id: &str, now: u64) -> Result<()>;
    fn run_ids(&self, limit: usize, offset: usize) -> Result<Vec<String>>;
    fn run_status(&self, run_id: &str) -> Result<Value>;
    fn run_spec(&self, run_id: &str) -> Result<Value>;
    /// Owner identity for application-level ACL. Legacy repositories may
    /// leave this unset; instance-interaction submissions must require it.
    fn bind_run_owner(&mut self, _run_id: &str, _principal: &str) -> Result<()> {
        Ok(())
    }
    fn run_owner(&self, _run_id: &str) -> Result<Option<String>> {
        Ok(None)
    }
    fn episode_run_id(&self, _episode_id: &str) -> Result<Option<String>> {
        Ok(None)
    }
    fn active_dispatch(&self, _episode_id: &str) -> Result<Option<Value>> {
        Ok(None)
    }
    fn worker_registration(&self, _worker_id: &str) -> Result<Option<Value>> {
        Ok(None)
    }
    fn statuses(&self, run_id: &str) -> Result<Vec<(String, String)>>;
    fn results(&self, run_id: &str) -> Result<Vec<Value>>;
    fn reserve(
        &mut self,
        episode_id: &str,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Option<Value>>;
    fn register_worker(&mut self, worker: &Value) -> Result<bool>;
    fn heartbeat_worker(&mut self, heartbeat: &Value, now: u64) -> Result<bool>;
    fn workers(&self) -> Result<Vec<Value>>;
    fn reserve_waiting(
        &mut self,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        resource_estimate: bool,
        resource_shadow: bool,
        exploration_reserve_ratio: f64,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<()>;
    fn pressure_tick(
        &mut self,
        _files: &dyn uenv_common::ports::FileStore,
        _schema: &ContractSchema,
        _now: u64,
        _epoch: u64,
        _strategy: crate::domain::placement_policy::PlacementStrategy,
        _ratio: f64,
        _shadow: bool,
    ) -> Result<()> {
        Err(uenv_contracts::ControlError::new(
            "PRESSURE_POLICY_UNSUPPORTED",
        ))
    }
    fn next_scheduling_wakeup(&self, now: u64) -> Result<Option<u64>>;
    fn confirm_cleanup(&mut self, worker_id: &str, confirmation: &Value, now: u64) -> Result<bool>;
    /// Persist or project an instance state report after exact dispatch/lease
    /// validation. Repositories that have not yet enabled the projection keep
    /// the validation boundary but do not silently accept an unrelated lease.
    fn report_instance_state(&mut self, worker_id: &str, report: &Value, _now: u64) -> Result<()> {
        let dispatch = self
            .active_dispatch(report["episode_id"].as_str().unwrap_or_default())?
            .ok_or_else(|| uenv_contracts::ControlError::new("INSTANCE_DISPATCH_NOT_ACTIVE"))?;
        if dispatch["worker_id"] != worker_id || dispatch["lease"] != report["lease"] {
            return Err(uenv_contracts::ControlError::new("INSTANCE_LEASE_MISMATCH"));
        }
        Ok(())
    }
    fn report_instance_operation(
        &mut self,
        worker_id: &str,
        report: &Value,
        now: u64,
    ) -> Result<()> {
        self.report_instance_state(worker_id, report, now)
    }
    fn instance_state_projection(
        &self,
        _episode_id: &str,
        _attempt_id: u64,
    ) -> Result<Option<Value>> {
        Ok(None)
    }
    fn instance_operation_projection(
        &self,
        _episode_id: &str,
        _attempt_id: u64,
        _operation_id: &str,
    ) -> Result<Option<Value>> {
        Ok(None)
    }
    fn acquire_model_permit(
        &mut self,
        worker_id: &str,
        request: &Value,
        hard_limit: u64,
        now: u64,
    ) -> Result<Value>;
    fn release_model_permit(
        &mut self,
        worker_id: &str,
        request: &Value,
        hard_limit: u64,
        now: u64,
    ) -> Result<bool>;
}
