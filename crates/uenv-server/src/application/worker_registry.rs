//! Worker state transitions; storage is the shared repository, not a second map.
use crate::domain::ports::SharedEpisodeRepository;
use serde_json::Value;
use std::sync::Arc;
use tokio::sync::Notify;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
pub struct WorkerRegistry {
    repository: SharedEpisodeRepository,
    schema: Arc<ContractSchema>,
    changed: Arc<Notify>,
    managed: Option<crate::domain::ports::SharedDeploymentRepository>,
}
impl WorkerRegistry {
    pub fn new(
        repository: SharedEpisodeRepository,
        schema: Arc<ContractSchema>,
        changed: Arc<Notify>,
    ) -> Self {
        Self {
            repository,
            schema,
            changed,
            managed: None,
        }
    }
    pub fn with_managed(
        mut self,
        repository: crate::domain::ports::SharedDeploymentRepository,
    ) -> Self {
        self.managed = Some(repository);
        self
    }
    pub fn register(&self, value: &Value) -> Result<()> {
        self.schema.validate("WorkerRegistration", value)?;
        if let Some(repo) = &self.managed {
            let instances = repo
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .instances()?;
            if let Some(i) = instances.iter().find(|i| i.worker_id == value["worker_id"])
                && (i.state == crate::domain::deployment::InstanceState::Stopped
                    || !uenv_contracts::same_json(value, &i.registration)?)
            {
                return Err(ControlError::new("MANAGED_WORKER_REGISTRATION_MISMATCH"));
            }
        }
        let changed = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .register_worker(value)?;
        if changed {
            self.changed.notify_one();
        }
        Ok(())
    }
    pub fn heartbeat(&self, value: &Value, now: u64) -> Result<()> {
        self.schema.validate("Heartbeat", value)?;
        let changed = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .heartbeat_worker(value, now)?;
        if changed {
            self.changed.notify_one();
        }
        Ok(())
    }
    pub fn snapshots(&self) -> Result<Vec<Value>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .workers()
    }
    pub fn set_draining(&self, id: &str, value: bool) -> Result<()> {
        if self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .set_worker_draining(id, value)?
        {
            self.changed.notify_one();
        }
        Ok(())
    }
}
