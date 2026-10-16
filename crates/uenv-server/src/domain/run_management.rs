//! Durable registration and observation transactions; no training framework dependency.
use serde_json::Value;
use uenv_contracts::Result;

pub trait RunManagementRepository: Send {
    fn register_managed(&mut self, kind: &str, registration: &Value, now: u64) -> Result<Value>;
    fn managed_record(&self, target: &Value) -> Result<Value>;
    fn stop_managed(&mut self, target: &Value, now: u64) -> Result<Value>;
    fn claim_management(&mut self, request: &Value, now: u64) -> Result<Value>;
    fn observe_management(&mut self, observation: &Value, now: u64) -> Result<Value>;
    fn workspace_quota(&mut self, request: &Value) -> Result<Value>;
    fn begin_training_attempt(&mut self, request: &Value, now: u64) -> Result<Value>;
    fn run_catalog(&self, query: &Value, now: u64) -> Result<Value>;
}
