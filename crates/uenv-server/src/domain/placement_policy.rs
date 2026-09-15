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
    let mut ranked = candidates.to_vec();
    let consider_load = strategy == PlacementStrategy::LeastLoaded
        || candidates.iter().any(|c| c.preparation_ready);
    ranked.sort_by(|a, b| {
        let id = |c: &Candidate| c.registration["worker_id"].as_str().unwrap().to_owned();
        // Load remains primary; locality only breaks equal-load ties. With
        // round-robin, activate load comparison when locality differs so a warm
        // Worker cannot collect all work while cold Workers remain idle.
        let ratio = if consider_load {
            ((a.effective_load as u128 + 1) * b.registration["capacity"].as_u64().unwrap() as u128)
                .cmp(
                    &((b.effective_load as u128 + 1)
                        * a.registration["capacity"].as_u64().unwrap() as u128),
                )
        } else {
            std::cmp::Ordering::Equal
        };
        let resources = if strategy == PlacementStrategy::LeastLoaded {
            a.projected_resource_utilization
                .cmp(&b.projected_resource_utilization)
        } else {
            std::cmp::Ordering::Equal
        };
        let ai = id(a);
        let bi = id(b);
        ratio
            .then(resources)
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
