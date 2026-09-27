//! Dispatch assignment and lifetime checks; no communication credentials.
use crate::contracts::{string, u64_field};
use crate::{ControlError, Result};
use serde_json::Value;

pub fn verify(worker_id: &str, dispatch: &Value, epoch: u64, now_ms: u64) -> Result<()> {
    verify_ownership(worker_id, dispatch, epoch)?;
    if u64_field(&dispatch["lease"], "expires_at_ms")? <= now_ms {
        return Err(ControlError::new("STALE_LEASE"));
    }
    let remaining = u64_field(dispatch, "remaining_timeout_ms")?;
    if remaining == 0 || remaining > u64_field(&dispatch["plan"]["limits"], "total_timeout_ms")? {
        return Err(ControlError::new("DISPATCH_BUDGET_INCREASED"));
    }
    Ok(())
}
/// Check assignment without permitting execution after expiry (used by cancellation).
pub fn verify_ownership(worker_id: &str, dispatch: &Value, epoch: u64) -> Result<()> {
    let lease = &dispatch["lease"];
    if u64_field(lease, "epoch")? != epoch {
        return Err(ControlError::new("STALE_LEASE"));
    }
    if string(lease, "worker_id")? != worker_id {
        return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
    }
    Ok(())
}
