//! Dispatch assignment and lifetime checks; no communication credentials.
use crate::contracts::{string, u64_field};
use crate::{ControlError, Result};
use serde_json::Value;

/// Interactive sessions retain the acceptance-time TTL and total budget across
/// dispatch, forwarding and Worker recovery; none starts a new relative clock.
pub fn instance_deadline(plan: &Value) -> Result<u64> {
    let deadline = u64_field(plan, "deadline_at_ms")?;
    let accepted = deadline.saturating_sub(u64_field(&plan["limits"], "total_timeout_ms")?);
    Ok(deadline
        .min(
            accepted
                .saturating_add(u64_field(&plan["instance"], "ttl_seconds")?.saturating_mul(1000)),
        )
        .min(accepted.saturating_add(u64_field(&plan["instance"], "session_timeout_ms")?)))
}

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

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn instance_deadline_preserves_the_earliest_acceptance_time_limit() {
        for (total, ttl, session, expected) in [
            (90_000, 60, 120_000, 61_000),
            (90_000, 120, 30_000, 31_000),
            (90_000, 120, 120_000, 91_000),
        ] {
            let plan = json!({"deadline_at_ms":1000+total,"limits":{"total_timeout_ms":total},
                "instance":{"ttl_seconds":ttl,"session_timeout_ms":session}});
            assert_eq!(instance_deadline(&plan).unwrap(), expected);
        }
    }
}
