//! Shared package/data contract and content digest rules.

use crate::HubError;
use crate::Result;
use serde_json::Value;

pub(crate) fn invalid(message: impl Into<String>) -> HubError {
    HubError::InvalidManifest(message.into())
}
pub(crate) fn contract(name: &str, value: &Value) -> Result<()> {
    uenv_contracts::ContractSchema::bundled()
        .validate(name, value)
        .map_err(|e| invalid(e.code))
}
pub(crate) fn canonical(value: &Value) -> Result<String> {
    String::from_utf8(uenv_contracts::canonical_bytes(value).map_err(|e| invalid(e.code))?)
        .map_err(|e| invalid(e.to_string()))
}
pub(crate) fn digest(value: &Value) -> Result<String> {
    uenv_contracts::digest(value).map_err(|e| invalid(e.code))
}
