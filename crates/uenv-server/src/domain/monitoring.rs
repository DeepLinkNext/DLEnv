//! Read-only projection of persisted scheduling state, not another state store.
use std::collections::BTreeMap;
#[derive(Debug, Default, PartialEq)]
pub struct SchedulingMetrics {
    pub episodes: BTreeMap<String, u64>,
    pub registered_workers: u64,
    pub reserved_attempts: u64,
    pub pending_cleanup: u64,
}
