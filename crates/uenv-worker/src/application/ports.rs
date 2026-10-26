//! Operations required by Worker attempt coordination.
use serde_json::Value;
use std::path::Path;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::{ControlError, Result};
use uenv_runtime::rpc::RpcCancellation;

pub trait AttemptExecutor: Send + Sync + 'static {
    fn available_resources(&self, _registration: &Value) -> Option<Value> {
        None
    }
    fn recover(&self, _plan: &Value) -> Result<()> {
        Err(ControlError::new("CLEANUP_NOT_CONFIRMED"))
    }
    fn execute(
        &self,
        dispatch: &Value,
        snapshot: Option<&super::preparation_snapshot::PreparedSnapshot>,
        files: &mut LocalFileStore,
        cancellation: &RpcCancellation,
    ) -> Result<Value>;
}

#[tonic::async_trait]
pub trait WorkerServer: Send + Sync + 'static {
    async fn report_preparation(&self, report: &Value) -> Result<()>;
    async fn download_inputs(&self, dispatch: &Value, files: &Path) -> Result<()>;
    async fn heartbeat(&self, registration: &Value, heartbeat: &Value) -> Result<()>;
    async fn confirm_cleanup(&self, confirmation: &Value) -> Result<bool>;
    async fn report_result(
        &self,
        report: &Value,
        files: &Path,
        schema: std::sync::Arc<uenv_contracts::ContractSchema>,
    ) -> Result<bool>;
    async fn report_instance_state(&self, report: &Value) -> Result<bool> {
        let _ = report;
        Err(ControlError::new("INSTANCE_REPORT_UNAVAILABLE"))
    }
    async fn report_instance_operation(&self, report: &Value) -> Result<bool> {
        let _ = report;
        Err(ControlError::new("INSTANCE_REPORT_UNAVAILABLE"))
    }
    async fn acquire_model_permit(&self, _request: &Value) -> Result<Value> {
        Err(ControlError::new("MODEL_ADMISSION_UNAVAILABLE"))
    }
    async fn release_model_permit(&self, _request: &Value) -> Result<()> {
        Err(ControlError::new("MODEL_ADMISSION_UNAVAILABLE"))
    }
}
