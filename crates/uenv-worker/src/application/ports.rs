//! Operations required by Worker attempt coordination.
use serde_json::Value;
use std::path::Path;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::{ControlError, Result};
use uenv_runtime::rpc::RpcCancellation;

pub trait AttemptExecutor: Send + Sync + 'static {
    fn recover(&self, _plan: &Value) -> Result<()> {
        Err(ControlError::new("CLEANUP_NOT_CONFIRMED"))
    }
    fn execute(
        &self,
        dispatch: &Value,
        files: &mut LocalFileStore,
        cancellation: &RpcCancellation,
    ) -> Result<Value>;
}

#[tonic::async_trait]
pub trait WorkerServer: Send + Sync + 'static {
    async fn download_inputs(&self, dispatch: &Value, files: &Path) -> Result<()>;
    async fn heartbeat(&self, registration: &Value, heartbeat: &Value) -> Result<()>;
    async fn confirm_cleanup(&self, confirmation: &Value) -> Result<bool>;
    async fn report_result(&self, report: &Value, files: &Path) -> Result<bool>;
}
