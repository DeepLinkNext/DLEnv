//! Trusted current Worker readiness used by task placement.
//!
//! `registration.capacity` / heartbeat `available_slots` remain part of the
//! snapshot for static (`resource_estimate=false`) slot admission and metrics.
//! When dynamic estimates are enabled, placement ignores slot exhaustion and
//! packs against `resource_capacity` (see docs/worker/261106).
use serde_json::Value;
use uenv_contracts::{Result, u64_field};

pub const HEARTBEAT_MAX_AGE_MS: u64 = 15_000;

/// Portable checkpoint v2 import and DispatchRequest-fenced pause control.
pub fn checkpoint_supported(registration: &Value) -> bool {
    registration["capabilities"]
        .as_array()
        .is_some_and(|items| items.iter().any(|value| value == "checkpoint.v2"))
}

/// Negotiated by the Worker implementation, never a user-selected bypass.
pub fn resource_admission_supported(registration: &Value) -> bool {
    registration["capabilities"]
        .as_array()
        .is_some_and(|items| items.iter().any(|value| value == "resource_admission.v1"))
}

pub fn heartbeat_is_current(snapshot: &Value, now: u64) -> Result<bool> {
    Ok(!snapshot["heartbeat"].is_null()
        && now.saturating_sub(u64_field(snapshot, "seen_at_ms")?) <= HEARTBEAT_MAX_AGE_MS)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkerState {
    MissingHeartbeat,
    Offline,
    Draining,
    Ready,
    Unready,
}

/// Liveness takes precedence over the last heartbeat's admission flags.
/// Offline does not assert that the remote process has stopped.
pub fn current_state(snapshot: &Value, now: u64) -> Result<WorkerState> {
    if snapshot["heartbeat"].is_null() {
        Ok(WorkerState::MissingHeartbeat)
    } else if !heartbeat_is_current(snapshot, now)? {
        Ok(WorkerState::Offline)
    } else if snapshot["draining"] == true || snapshot["heartbeat"]["draining"] == true {
        Ok(WorkerState::Draining)
    } else if current_capacity(snapshot, now)?.is_some() {
        Ok(WorkerState::Ready)
    } else {
        Ok(WorkerState::Unready)
    }
}

pub struct WorkerCapacity<'a> {
    pub registration: &'a Value,
    pub effective_load: u64,
    pub allocations: Vec<Value>,
    /// Only reservations explicitly observed by this exact heartbeat may be
    /// added back to its free-space reading. Pending dispatches stay charged.
    pub observed_allocations: Vec<Value>,
}

/// Unknown leases make resource usage unknowable and exclude the snapshot.
pub fn current_capacity(snapshot: &Value, now: u64) -> Result<Option<WorkerCapacity<'_>>> {
    let heartbeat = &snapshot["heartbeat"];
    if snapshot["draining"] == true
        || !heartbeat_is_current(snapshot, now)?
        || heartbeat["preparation_ready"] != true
        || heartbeat["draining"] == true
    {
        return Ok(None);
    }
    let known = snapshot["known_leases"].as_array().unwrap();
    if heartbeat["active_leases"]
        .as_array()
        .unwrap()
        .iter()
        .any(|lease| !known.contains(lease))
    {
        return Ok(None);
    }
    let registration = &snapshot["registration"];
    let reservations = snapshot["reservations"].as_array().unwrap();
    let reported = u64_field(registration, "capacity")?
        .saturating_sub(u64_field(heartbeat, "available_slots")?);
    Ok(Some(WorkerCapacity {
        registration,
        effective_load: (reservations.len() as u64).max(reported),
        observed_allocations: reservations
            .iter()
            .filter(|d| {
                heartbeat
                    .get("resource_observation")
                    .and_then(|o| o.get("observed_leases"))
                    .unwrap_or(&heartbeat["active_leases"])
                    .as_array()
                    .unwrap()
                    .contains(&d["lease"]["lease_id"])
            })
            .map(|d| {
                super::resource_fit::allocation(
                    registration,
                    &d["plan"],
                    d.pointer("/scheduling_estimate/resources")
                        .unwrap_or(&d["plan"]["backend"]["resources"]),
                )
            })
            .collect(),
        allocations: reservations
            .iter()
            .map(|d| {
                super::resource_fit::allocation(
                    registration,
                    &d["plan"],
                    d.pointer("/scheduling_estimate/resources")
                        .unwrap_or(&d["plan"]["backend"]["resources"]),
                )
            })
            .collect(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    fn snapshot() -> Value {
        json!({"registration":{"capacity":4},"seen_at_ms":100,"draining":false,
            "heartbeat":{"preparation_ready":true,"available_slots":2,"active_leases":["known"],"draining":false},
            "known_leases":["known"],"reservations":[{"plan":{"backend":{"resources":{"cpu_cores":1}}}}]})
    }
    #[test]
    fn load_uses_larger_of_reservations_and_heartbeat_and_keeps_full_workers() {
        let mut s = snapshot();
        let capacity = current_capacity(&s, 15_100).unwrap().unwrap();
        assert_eq!(capacity.effective_load, 2);
        assert_eq!(capacity.allocations, vec![json!({"cpu_cores":1})]);
        s["heartbeat"]["available_slots"] = json!(4);
        assert_eq!(
            current_capacity(&s, 100).unwrap().unwrap().effective_load,
            1
        );
        s["heartbeat"]["available_slots"] = json!(0);
        assert_eq!(
            current_capacity(&s, 100).unwrap().unwrap().effective_load,
            4
        );
    }
    #[test]
    fn stale_draining_or_unknown_usage_is_not_capacity() {
        let s = snapshot();
        assert!(current_capacity(&s, 15_101).unwrap().is_none());
        for (key, value) in [("draining", json!(true)), ("heartbeat", Value::Null)] {
            let mut candidate = s.clone();
            candidate[key] = value;
            assert!(current_capacity(&candidate, 100).unwrap().is_none());
        }
        let mut s = s;
        s["heartbeat"]["draining"] = json!(true);
        assert!(current_capacity(&s, 100).unwrap().is_none());
        s["heartbeat"]["draining"] = json!(false);
        s["heartbeat"]["active_leases"] = json!(["unknown"]);
        assert!(current_capacity(&s, 100).unwrap().is_none());
    }

    #[test]
    fn observed_state_expires_drain_and_recovers_on_new_heartbeat() {
        let mut s = snapshot();
        assert_eq!(current_state(&s, 15_100).unwrap(), WorkerState::Ready);
        s["heartbeat"]["draining"] = json!(true);
        assert_eq!(current_state(&s, 15_100).unwrap(), WorkerState::Draining);
        assert_eq!(current_state(&s, 15_101).unwrap(), WorkerState::Offline);
        s["heartbeat"]["draining"] = json!(false);
        s["seen_at_ms"] = json!(15_101);
        assert_eq!(current_state(&s, 15_101).unwrap(), WorkerState::Ready);
        s["heartbeat"]["preparation_ready"] = json!(false);
        assert_eq!(current_state(&s, 15_101).unwrap(), WorkerState::Unready);
        s["heartbeat"] = Value::Null;
        assert_eq!(
            current_state(&s, 15_101).unwrap(),
            WorkerState::MissingHeartbeat
        );
    }
}
