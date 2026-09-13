use hmac::Hmac;
use hmac::Mac;
use serde_json::Value;
use serde_json::json;
use sha2::Sha256;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
#[allow(clippy::too_many_arguments)]
pub fn issue(
    key: &[u8],
    worker_id: &str,
    plan: &Value,
    epoch: u64,
    expires_at_ms: u64,
    remaining: u64,
    usage: &Value,
) -> Result<Value> {
    if key.len() < 32 {
        return Err(ControlError::new("LEASE_KEY_TOO_SHORT"));
    }
    let mut nonce = [0_u8; 32];
    getrandom::fill(&mut nonce).map_err(|_| ControlError::new("ENTROPY_UNAVAILABLE"))?;
    let id = nonce.iter().map(|b| format!("{b:02x}")).collect::<String>();
    let mut lease = json!({"lease_id":id,"epoch":epoch,"expires_at_ms":expires_at_ms});
    let mut mac =
        Hmac::<Sha256>::new_from_slice(key).map_err(|_| ControlError::new("INVALID_LEASE_KEY"))?;
    mac.update(&uenv_common::lease::message(
        &lease, plan, worker_id, remaining, usage,
    )?);
    lease["token"] = json!(
        mac.finalize()
            .into_bytes()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
    );
    Ok(lease)
}
