//! Read-only projection of persisted scheduling state, not another state store.
use std::collections::BTreeMap;
#[derive(Debug, Default, PartialEq)]
pub struct SchedulingMetrics {
    pub episodes: BTreeMap<String, u64>,
    pub registered_workers: u64,
    pub reserved_attempts: u64,
    pub pending_cleanup: u64,
    pub shadow_gate: ShadowGateStatus,
    pub online_profiles: u64,
    pub frozen_profiles: u64,
    pub estimate_sources: BTreeMap<String, u64>,
}

/// Predeclared shadow rollout thresholds. The gate remains closed until enough
/// selected attempts have trustworthy memory results and all error/storage bounds pass.
pub const SHADOW_GATE_MIN_SAMPLED_ATTEMPTS: u64 = 100;
pub const SHADOW_GATE_MIN_COVERAGE_PERCENT: u64 = 80;
pub const SHADOW_GATE_MAX_FALSE_REJECT_PERCENT: u64 = 5;
pub const SHADOW_GATE_MAX_UNDERESTIMATE_PERCENT: u64 = 5;
pub const SHADOW_GATE_MAX_OBSERVATIONS: u64 = 50_000;
pub const SHADOW_GATE_MAX_STORAGE_BYTES: u64 = 32 * 1024 * 1024;
pub const SHADOW_GATE_MAX_P95_SCHEDULING_US: u64 = 50_000;

/// Cohort health is measured over completed/cleanup outcomes for the same
/// workload profile. Cancellations and deadlines are neutral. The 100 outcome
/// window limits recency drift; 20 observations avoid freezing on a handful of
/// executions; a 25% execution/cleanup failure rate freezes only downward moves.
pub const PROFILE_HEALTH_WINDOW: u64 = 100;
pub const PROFILE_HEALTH_MIN_OUTCOMES: u64 = 20;
pub const PROFILE_HEALTH_FREEZE_ERROR_PERCENT: u64 = 25;

#[derive(Debug, Default, PartialEq)]
pub struct ShadowGateStatus {
    pub observations: u64,
    pub static_fit_candidates: u64,
    pub false_rejects: u64,
    pub selected_attempts: u64,
    pub sampled_attempts: u64,
    pub underestimates: u64,
    pub storage_bytes: u64,
    pub p95_scheduling_us: u64,
    pub frozen_profiles: u64,
    pub passed: bool,
    /// Placement rejections attributed to the dimension that blocked the
    /// static (registered-capacity) view. This is the bottleneck signal:
    /// only a dimension that actually blocks placements can repay a
    /// dynamic-estimate investment.
    pub static_rejections: BTreeMap<String, u64>,
    /// Rejections in the estimate view split by cause: rejections that only
    /// appear under the heartbeat clamp are counted separately from
    /// estimate rejections that also fail registered capacity.
    pub estimate_rejections: BTreeMap<String, u64>,
    pub clamp_only_rejections: BTreeMap<String, u64>,
}
