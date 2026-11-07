//! Candidate ranking only; no SQL, RPC or resource ownership changes.
use crate::domain::resource_fit::DominantResourceUtilization;
use serde::Deserialize;
use serde_json::Value;
#[derive(Debug, Clone, Copy, Default, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PlacementStrategy {
    #[default]
    RoundRobin,
    LeastLoaded,
}
#[derive(Clone)]
pub struct Candidate {
    pub registration: Value,
    pub effective_load: u64,
    pub projected_resource_utilization: DominantResourceUtilization,
    pub preparation_ready: bool,
}
pub fn rank_candidates(
    candidates: &[Candidate],
    strategy: PlacementStrategy,
    after: Option<&str>,
) -> Vec<String> {
    rank_candidates_with_slot_load(candidates, strategy, after, true)
}

/// When `use_slot_load` is false (dynamic estimate mode), ranking ignores the
/// registration `capacity` slot ratio and orders by projected resource
/// utilization instead.
pub fn rank_candidates_with_slot_load(
    candidates: &[Candidate],
    strategy: PlacementStrategy,
    after: Option<&str>,
    use_slot_load: bool,
) -> Vec<String> {
    let mut ranked = candidates.to_vec();
    let consider_load = use_slot_load
        && (strategy == PlacementStrategy::LeastLoaded
            || candidates.iter().any(|c| c.preparation_ready));
    ranked.sort_by(|a, b| {
        let id = |c: &Candidate| c.registration["worker_id"].as_str().unwrap().to_owned();
        // Static mode: slot-load ratio remains primary. Estimate mode: resource
        // utilization is the only load signal (capacity is not an admission gate).
        let ratio = if consider_load {
            ((a.effective_load as u128 + 1) * b.registration["capacity"].as_u64().unwrap() as u128)
                .cmp(
                    &((b.effective_load as u128 + 1)
                        * a.registration["capacity"].as_u64().unwrap() as u128),
                )
        } else {
            std::cmp::Ordering::Equal
        };
        let resources = if strategy == PlacementStrategy::LeastLoaded || !use_slot_load {
            a.projected_resource_utilization
                .cmp(&b.projected_resource_utilization)
        } else {
            std::cmp::Ordering::Equal
        };
        let ai = id(a);
        let bi = id(b);
        let order = if use_slot_load {
            ratio.then(resources)
        } else {
            resources.then(ratio)
        };
        order
            .then_with(|| b.preparation_ready.cmp(&a.preparation_ready))
            .then_with(|| {
                after
                    .is_some_and(|p| ai.as_str() <= p)
                    .cmp(&after.is_some_and(|p| bi.as_str() <= p))
            })
            .then_with(|| ai.cmp(&bi))
    });
    ranked
        .into_iter()
        .map(|c| c.registration["worker_id"].as_str().unwrap().to_owned())
        .collect()
}
