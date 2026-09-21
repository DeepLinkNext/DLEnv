use serde_json::{Value, json};
use uenv_contracts::{ControlError, Result};

pub fn issue(worker_id: &str, epoch: u64, expires_at_ms: u64) -> Result<Value> {
    let mut nonce = [0_u8; 32];
    getrandom::fill(&mut nonce).map_err(|_| ControlError::new("ENTROPY_UNAVAILABLE"))?;
    let id = nonce.iter().map(|b| format!("{b:02x}")).collect::<String>();
    Ok(json!({"lease_id":id,"worker_id":worker_id,"epoch":epoch,"expires_at_ms":expires_at_ms}))
}
