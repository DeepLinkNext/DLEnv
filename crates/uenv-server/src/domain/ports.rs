//! Transaction boundary. Applications depend on this port, not SQL.
use serde_json::Value;
use std::sync::Arc;
use std::sync::Mutex;
use uenv_contracts::ContractSchema;
use uenv_contracts::Result;
pub type SharedEpisodeRepository = Arc<Mutex<Box<dyn EpisodeRepository>>>;
pub trait EpisodeRepository: Send {
    fn storage_identity(&self) -> Result<String>;
    fn retention_snapshot(&self, now: u64) -> Result<crate::domain::retention::RetentionSnapshot>;
    fn scheduling_metrics(&self) -> Result<crate::domain::monitoring::SchedulingMetrics>;
    fn grant_input_file(&mut self, owner: &str, reference: &Value) -> Result<()>;
    fn owns_input_file(&self, owner: &str, reference: &Value) -> Result<bool>;
    /// Read-only preflight. The final submission transaction repeats validation.
    fn submission_snapshot(
        &self,
        owner: &str,
        batch: &Value,
        schema: &ContractSchema,
    ) -> Result<(Option<Value>, std::collections::BTreeMap<String, Value>)>;
    fn submit(
        &mut self,
        owner: &str,
        batch: &Value,
        schema: &ContractSchema,
        resolve: &dyn Fn(&Value, &Value) -> Result<Value>,
    ) -> Result<Value>;
    fn dispatch(
        &mut self,
        episode_id: &str,
        worker: &Value,
        key: &[u8],
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Value>;
    fn accept_result(&mut self, report: &Value, schema: &ContractSchema, now: u64) -> Result<()>;
    fn expire_deadlines(&mut self, now: u64) -> Result<usize>;
    fn queued(&self, now: u64, limit: usize) -> Result<Vec<String>>;
    fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool)>>;
    fn file_dispatch(&self, worker_id: &str, request: &Value) -> Result<Value>;
    fn grant_attempt_file(&mut self, worker_id: &str, request: &Value) -> Result<()>;
    fn attempt_file_references(
        &self,
        episode_id: &str,
        attempt_id: u64,
    ) -> Result<std::collections::BTreeSet<Vec<u8>>>;
    fn verify_report_worker(&self, worker_id: &str, report: &Value) -> Result<()>;
    fn attempt_result(&self, owner: &str, episode_id: &str, attempt_id: u64) -> Result<Value>;
    fn trajectory_expires_at(&self, owner: &str, episode_id: &str, attempt_id: u64) -> Result<u64>;
    fn is_report_accepted(&self, report: &Value) -> Result<bool>;
    fn result_events(&self, owner: &str, query: &Value) -> Result<Vec<Value>>;
    fn cancel_episode(&mut self, owner: &str, request: &Value, now: u64) -> Result<()>;
    fn cancel_run(&mut self, owner: &str, run_id: &str, now: u64) -> Result<()>;
    fn run_ids(&self, owner: &str, limit: usize, offset: usize) -> Result<Vec<String>>;
    fn run_status(&self, owner: &str, run_id: &str) -> Result<Value>;
    fn statuses(&self, owner: &str, run_id: &str) -> Result<Vec<(String, String)>>;
    fn results(&self, owner: &str, run_id: &str) -> Result<Vec<Value>>;
    fn reserve(
        &mut self,
        episode_id: &str,
        strategy: crate::domain::placement_policy::PlacementStrategy,
        key: &[u8],
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Option<Value>>;
    fn register_worker(&mut self, worker: &Value) -> Result<bool>;
    fn heartbeat_worker(&mut self, heartbeat: &Value, now: u64) -> Result<bool>;
    fn workers(&self) -> Result<Vec<Value>>;
    fn set_worker_draining(&mut self, id: &str, draining: bool) -> Result<bool>;
    fn queued_plans(&self, now: u64) -> Result<Vec<Value>>;
    fn next_scheduling_wakeup(&self, now: u64) -> Result<Option<u64>>;
    fn confirm_cleanup(&mut self, worker_id: &str, confirmation: &Value, now: u64) -> Result<bool>;
}

use crate::domain::deployment::*;
pub type SharedDeploymentRepository = Arc<Mutex<Box<dyn DeploymentRepository>>>;
pub trait DeploymentRepository: Send {
    fn acquire(&mut self, owner: &str, now: u64) -> Result<bool>;
    fn release(&mut self, owner: &str) -> Result<()>;
    fn instances(&self) -> Result<Vec<ManagedWorker>>;
    fn demand_since(&mut self, owner: &str, needed: bool, now: u64) -> Result<Option<u64>>;
    fn reserve_launch(
        &mut self,
        owner: &str,
        settings: &AutoscalingSettings,
        configuration: &DeploymentConfiguration,
        capacity: &[ProvisioningCapacity],
        registration: &Value,
        now: u64,
    ) -> Result<Option<ManagedWorker>>;
    fn update(&mut self, owner: &str, instance: &ManagedWorker, now: u64) -> Result<()>;
    fn begin_drain(
        &mut self,
        owner: &str,
        worker_id: &str,
        min_workers: usize,
        now: u64,
    ) -> Result<bool>;
}
#[tonic::async_trait]
pub trait WorkerProvisioner: Send + Sync {
    /// Provider-specific capacity observations. Kubernetes returns an empty list
    /// because node placement and admission belong to Kubernetes Scheduler.
    async fn provisioning_capacity(&self) -> Result<Vec<ProvisioningCapacity>>;
    async fn observe(&self, instance: &ManagedWorker) -> Result<WorkerDeploymentObservation>;
    async fn ensure_running(&self, instance: &ManagedWorker)
    -> Result<WorkerDeploymentObservation>;
    async fn ensure_stopped(&self, instance: &ManagedWorker)
    -> Result<WorkerDeploymentObservation>;
}

#[tonic::async_trait]
pub trait WorkerControl: Send + Sync {
    async fn drain(&self, worker_id: &str, endpoint: &str, token: &str) -> Result<bool>;
}
