//! Dispatch authentication, bound to the plan, worker and Server epoch.
use crate::ControlError;
use crate::Result;
use crate::contracts::canonical_bytes;
use crate::contracts::string;
use crate::contracts::u64_field;
use hmac::Hmac;
use hmac::Mac;
use serde_json::Value;
use serde_json::json;
use sha2::Sha256;

pub fn message(
    lease: &Value,
    plan: &Value,
    worker_id: &str,
    remaining: u64,
    usage: &Value,
) -> Result<Vec<u8>> {
    canonical_bytes(&json!([
        lease["lease_id"],
        lease["epoch"],
        lease["expires_at_ms"],
        plan["plan_digest"],
        worker_id,
        remaining,
        usage
    ]))
}
pub fn verify(
    key: &[u8],
    worker_id: &str,
    dispatch: &Value,
    epoch: u64,
    now_ms: u64,
) -> Result<()> {
    verify_ownership(key, worker_id, dispatch, epoch)?;
    if u64_field(&dispatch["lease"], "expires_at_ms")? <= now_ms {
        return Err(ControlError::new("STALE_LEASE"));
    }
    Ok(())
}
/// Authenticate ownership without granting permission to start after expiry.
pub fn verify_ownership(key: &[u8], worker_id: &str, dispatch: &Value, epoch: u64) -> Result<()> {
    let lease = &dispatch["lease"];
    let plan = &dispatch["plan"];
    if key.len() < 32 || u64_field(lease, "epoch")? != epoch {
        return Err(ControlError::new("STALE_LEASE"));
    }
    let token = string(lease, "token")?;
    if token.len() != 64 || !token.is_ascii() {
        return Err(ControlError::new("INVALID_LEASE_TOKEN"));
    }
    let bytes = (0..64)
        .step_by(2)
        .map(|i| {
            u8::from_str_radix(&token[i..i + 2], 16)
                .map_err(|_| ControlError::new("INVALID_LEASE_TOKEN"))
        })
        .collect::<Result<Vec<_>>>()?;
    let mut mac =
        Hmac::<Sha256>::new_from_slice(key).map_err(|_| ControlError::new("INVALID_LEASE_KEY"))?;
    let remaining = u64_field(dispatch, "remaining_timeout_ms")?;
    mac.update(&message(
        lease,
        plan,
        worker_id,
        remaining,
        &dispatch["consumed_usage"],
    )?);
    mac.verify_slice(&bytes)
        .map_err(|_| ControlError::new("INVALID_LEASE_TOKEN"))?;
    // The grant is authenticated. Recomputing it from the Worker's wall clock
    // would reject valid packets after transit and introduce clock-skew drift.
    if remaining == 0 || remaining > u64_field(&plan["limits"], "total_timeout_ms")? {
        return Err(ControlError::new("DISPATCH_BUDGET_INCREASED"));
    }
    Ok(())
}
