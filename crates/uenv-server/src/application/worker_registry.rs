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
        }
    }
    pub fn register(&self, value: &Value) -> Result<()> {
        self.schema.validate("WorkerRegistration", value)?;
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
}
