//! Unified package/data registry. Reuses the existing token database and file hashes.

use crate::HubError;
use crate::Result;
use serde_json::Value;
use uenv_contracts::hub_http::Role;
use uenv_contracts::hub_http::TokenInfo;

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
pub(crate) fn authorize(p: &TokenInfo, id: &str, write: bool) -> Result<()> {
    let namespace = id
        .split('/')
        .next()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| invalid("EMPTY_ID"))?;
    if p.role == Role::Admin {
        return Ok(());
    }
    if write && p.role != Role::Publisher {
        return Err(HubError::Forbidden("publisher role required".into()));
    }
    if !p.namespaces.iter().any(|n| n == "*" || n == namespace) {
        return Err(HubError::Forbidden("namespace access denied".into()));
    }
    Ok(())
}
