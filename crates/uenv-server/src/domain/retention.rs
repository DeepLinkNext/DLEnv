//! A derived maintenance snapshot. RunSpec remains the only retention policy.
use serde_json::Value;
use std::collections::BTreeSet;
pub struct RetentionSnapshot {
    pub files: Vec<Value>,
    pub checkpoints: Vec<Value>,
    pub protected_digests: BTreeSet<String>,
    /// Minimal result identity + trajectory_ref; bool indicates expiry.
    pub trajectories: Vec<(Value, bool)>,
}
