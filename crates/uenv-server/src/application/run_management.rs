//! Shared management use cases. Transport and SQL remain outside this module.
use crate::domain::ports::SharedEpisodeRepository;
use serde_json::Value;
use std::sync::Arc;
use uenv_contracts::{ContractSchema, ControlError, Result};

pub struct RunManagementApplication {
    pub schema: Arc<ContractSchema>,
    repository: SharedEpisodeRepository,
}
impl RunManagementApplication {
    pub fn new(schema: Arc<ContractSchema>, repository: SharedEpisodeRepository) -> Self {
        Self { schema, repository }
    }
    pub fn warm_resources(&self, request: &Value, now: u64) -> Result<Value> {
        self.schema.validate("ResourceWarmupRequest", request)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .warm_resources(request, now)
    }
    /// A control-plane credential may prepare only its own registered Worker.
    /// Management callers retain their existing multi-Worker operation.
    pub fn warm_worker_resources(&self, worker: &str, request: &Value, now: u64) -> Result<Value> {
        self.schema.validate("ResourceWarmupRequest", request)?;
        if request["worker_ids"] != serde_json::json!([worker]) {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        self.warm_resources(request, now)
    }
    pub fn warmup_status(&self, query: &Value) -> Result<Value> {
        self.schema.validate("ResourceWarmupQuery", query)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .warmup_status(uenv_contracts::string(query, "intent_id")?)
    }
    pub fn register(&self, kind: &str, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate(
            if kind == "run" {
                "ManagedRunRegistration"
            } else {
                "TrainingRegistration"
            },
            value,
        )?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .register_managed(kind, value, now)
    }
    pub fn get(&self, value: &Value) -> Result<Value> {
        self.schema.validate("ManagedQuery", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .managed_record(value)
    }
    pub fn stop(&self, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate("ManagedQuery", value)?;
        let mut repository = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        let result = repository.stop_managed(value, now)?;
        if value["kind"] == "run" {
            // Registration can precede the first Episode. No new batch can cross the stop intent.
            if let Err(error) = repository.cancel_run(uenv_contracts::string(value, "id")?, now) {
                if error.code != "RUN_NOT_FOUND" {
                    return Err(error);
                }
            }
        }
        Ok(result)
    }
    pub fn claim(&self, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate("ManagementClaim", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .claim_management(value, now)
    }
    pub fn observe(&self, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate("ManagementObservation", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .observe_management(value, now)
    }
    pub fn workspace_quota(&self, value: &Value) -> Result<Value> {
        self.schema.validate("WorkspaceQuotaRequest", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .workspace_quota(value)
    }
    pub fn begin_training_attempt(&self, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate("TrainingAttemptRequest", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .begin_training_attempt(value, now)
    }
    pub fn catalog(&self, value: &Value, now: u64) -> Result<Value> {
        self.schema.validate("RunCatalogQuery", value)?;
        let result = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .run_catalog(value, now)?;
        self.schema.validate("RunCatalogPage", &result)?;
        Ok(result)
    }
}
