//! Scheduling-only estimates. These values never replace Worker execution limits.
//!
//! Three quantities stay distinct and must not be conflated:
//! - the *execution hard limit* (`backend.resources`): enforced by the Worker
//!   sandbox; estimates never change it.
//! - the *acknowledged budget*: a user/platform-declared budget for the
//!   workload — the package `scheduling_prior` (floored at the execution
//!   resources) when present, otherwise the declared `backend.resources`
//!   themselves. Cold start dispatches with this budget.
//! - the *scheduling estimate ceiling*: the acknowledged budget expressed as
//!   the largest value a provisional (not yet trusted) estimate may request.
//!   Worker registered capacity is neither of these: it is only the hard
//!   machine fit constraint applied afterwards by placement.
use serde_json::{Value, json};
use uenv_contracts::{ControlError, Result};

#[derive(Clone, Debug, PartialEq)]
pub struct ResourceEstimate {
    pub resources: Value,
    pub source: &'static str,
    pub profile_version: u64,
}

pub const ONLINE_PROFILE_MIN_TRUSTED_SAMPLES: u64 = 10;
pub const MEMORY_SLOWDOWN_WINDOW_SAMPLES: u64 = 100;
pub const MEMORY_SLOWDOWN_LOW_P90_PERCENT: u64 = 70;
pub const MEMORY_SLOWDOWN_REQUIRED_WINDOWS: u64 = 3;
pub const MEMORY_CANDIDATE_TARGET_PERCENT: u64 = 90;
pub const MEMORY_CANDIDATE_SAMPLES: u64 = 10;
const FAST_UP_NUMERATOR: u64 = 110;
const FAST_UP_DENOMINATOR: u64 = 100;
/// Safety margin applied to the largest fully observed memory peak while a
/// profile is still provisional (below the trusted-sample threshold).
pub const PROVISIONAL_MEMORY_MARGIN_PERCENT: u64 = 125;

/// The scheduling estimate ceiling for memory: the acknowledged budget for
/// this Plan. A package prior is floored at the execution resources first, so
/// the ceiling never sits below the declared execution resources.
pub fn scheduling_estimate_ceiling(plan: &Value) -> Option<u64> {
    if plan.get("execution_kind").and_then(Value::as_str) == Some("instance_interaction") {
        return plan
            .pointer("/scheduling_resources/memory_bytes")
            .and_then(Value::as_u64)
            .or_else(|| {
                plan.pointer("/instance/resources/memory_bytes")
                    .and_then(Value::as_u64)
            });
    }
    let execution = plan
        .pointer("/backend/resources/memory_bytes")
        .and_then(Value::as_u64)?;
    let ceiling = plan
        .pointer("/scheduling_prior/memory_bytes")
        .and_then(Value::as_u64)
        .map_or(execution, |prior| prior.max(execution));
    Some(ceiling)
}

/// Cold/provisional admissions pay the machine exploration reserve; trusted
/// online profiles and explicit request overrides pack against full capacity.
pub fn pays_exploration_reserve(source: &str) -> bool {
    !matches!(source, "online_profile" | "request_spec")
}

/// Stable instance profile key: mapped official image when present, else the
/// Plan image. Shared globally across Workers (see docs/worker/261106).
pub fn instance_image_profile_key(plan: &Value) -> Result<String> {
    let image = plan
        .pointer("/instance/extra_params/official_image")
        .and_then(Value::as_str)
        .or_else(|| plan.pointer("/instance/image").and_then(Value::as_str))
        .filter(|s| !s.is_empty())
        .ok_or_else(|| ControlError::new("MISSING_INSTANCE_IMAGE"))?;
    let platform = plan
        .pointer("/instance/platform")
        .and_then(Value::as_str)
        .unwrap_or("linux/amd64");
    let identity = json!({
        "image": image,
        "platform": platform,
        "schema": 1
    });
    let digest = uenv_contracts::digest(&identity)?;
    Ok(format!("instance-image-v1:{digest}"))
}

/// Profile key used for estimate lookup and sample write-back.
pub fn scheduling_profile_key(plan: &Value) -> Result<String> {
    if plan.get("execution_kind").and_then(Value::as_str) == Some("instance_interaction") {
        instance_image_profile_key(plan)
    } else {
        profile_key(plan)
    }
}

/// Bound a profile prediction by the Plan's acknowledged budget without
/// erasing contradictory observations, failure lower bounds, or freezes.
/// Old databases may contain a fixed 1-GiB seed for a smaller hard limit;
/// this projection corrects admission without rewriting those records.
/// Estimates within the budget keep the existing slow-down/candidate-observation policy.
pub fn bounded_profile_memory(
    memory: u64,
    ceiling: u64,
    observed_peak: u64,
    lower_bound: u64,
    frozen: bool,
) -> u64 {
    if frozen || memory <= ceiling {
        return memory.max(lower_bound);
    }
    ceiling.max(observed_peak).max(lower_bound)
}

/// Provisional memory estimate from not-yet-trusted evidence.
///
/// `observed_peak` is the largest *complete* observed peak (a truncated,
/// OOM-killed or incomplete attempt never contributes here — it only raises
/// `lower_bound`). The result carries the safety margin over the observed
/// peak, is clamped to the acknowledged-budget ceiling, but is never pushed
/// below the observed lower bound: when the lower bound itself exceeds the
/// ceiling, the lower bound wins (protection over budget cosmetics) and the
/// caller must not treat the value as margin-carrying.
pub fn provisional_memory(observed_peak: u64, lower_bound: u64, ceiling: u64) -> Option<u64> {
    if observed_peak == 0 && lower_bound == 0 {
        return None;
    }
    let with_margin = observed_peak
        .saturating_mul(PROVISIONAL_MEMORY_MARGIN_PERCENT)
        .div_ceil(100);
    let mut value = with_margin.max(lower_bound);
    if value > ceiling && lower_bound <= ceiling {
        value = ceiling;
    }
    Some(value)
}

/// Increase memory estimates quickly after a sufficiently supported high-water sample.
/// Reductions are handled separately by the repository's conservative candidate
/// observation window; this upward-only helper never lowers an estimate.
pub fn apply_memory_fast_up(trusted_count: u64, effective: u64, p95: u64) -> u64 {
    if trusted_count >= ONLINE_PROFILE_MIN_TRUSTED_SAMPLES
        && p95.saturating_mul(FAST_UP_DENOMINATOR) > effective.saturating_mul(FAST_UP_NUMERATOR)
    {
        p95.max(effective)
    } else {
        effective
    }
}

/// Memory is the only dynamically measured dimension. Until CPU, disk and process
/// telemetry have reliable episode attribution, keep their previous reservation values.
pub fn platform_default(plan: &Value) -> Result<Value> {
    let mut resources = plan
        .pointer("/backend/resources")
        .cloned()
        .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
    let ceiling = scheduling_estimate_ceiling(plan)
        .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
    resources["memory_bytes"] = json!(1073741824u64.min(ceiling));
    Ok(resources)
}

pub fn resolve_estimate(plan: &Value, enabled: bool) -> Result<ResourceEstimate> {
    let execution = plan
        .pointer("/backend/resources")
        .ok_or_else(|| ControlError::new("MISSING_EXECUTION_RESOURCES"))?;
    if !enabled {
        return Ok(ResourceEstimate {
            resources: execution.clone(),
            source: "execution_resources",
            profile_version: 0,
        });
    }
    if let Some(resources) = plan.get("scheduling_resources") {
        return Ok(ResourceEstimate {
            resources: resources.clone(),
            source: "request_spec",
            profile_version: 0,
        });
    }
    if let Some(resources) = plan.get("scheduling_prior") {
        return Ok(ResourceEstimate {
            resources: floored_prior(execution, resources),
            source: "hub_prior",
            profile_version: 0,
        });
    }
    Ok(ResourceEstimate {
        resources: platform_default(plan)?,
        source: "platform_default",
        profile_version: 0,
    })
}

/// A package author's prior is an estimate, not a measured admission: until a
/// dimension has passed its own shadow/gate admission, its scheduling value
/// may not fall below the Plan execution resources for that dimension. This
/// floor applies only to the local-profile prior path; explicit
/// `scheduling_resources` overrides and instance reservations never pass
/// through here.
fn floored_prior(execution: &Value, prior: &Value) -> Value {
    let mut floored = prior.clone();
    for field in ["memory_bytes", "disk_bytes", "process_limit"] {
        if let (Some(estimate), Some(floor)) = (prior[field].as_u64(), execution[field].as_u64())
            && estimate < floor
        {
            floored[field] = json!(floor);
        }
    }
    if let (Some(estimate), Some(floor)) =
        (prior["cpu_cores"].as_f64(), execution["cpu_cores"].as_f64())
        && estimate < floor
    {
        floored["cpu_cores"] = execution["cpu_cores"].clone();
    }
    floored
}

/// Stable identity inputs available on a resolved Plan. Per-episode IDs and input data are
/// intentionally excluded so compatible executions contribute to the same workload profile.
pub fn profile_key(plan: &Value) -> Result<String> {
    let dataset = plan
        .get("dataset_package")
        .ok_or_else(|| ControlError::new("MISSING_PROFILE_DATASET"))?;
    let backend = plan
        .pointer("/backend/implementation")
        .ok_or_else(|| ControlError::new("MISSING_PROFILE_BACKEND"))?;
    let tools = plan
        .get("tools")
        .and_then(Value::as_array)
        .map(|tools| {
            Value::Array(
                tools
                    .iter()
                    .map(|tool| json!({"implementation":tool.get("implementation")}))
                    .collect(),
            )
        })
        .unwrap_or_else(|| json!([]));
    // Include only immutable component identities, execution resource family, and
    // non-secret model workload settings. In particular, never persist endpoint URLs,
    // credential references, episode IDs, task inputs, or per-episode seeds in keys.
    let identity = json!({
        "dataset": dataset,
        "dataset_selection": {
            "id": plan.pointer("/task/dataset/id"),
            "revision": plan.pointer("/task/dataset/revision"),
            "split": plan.pointer("/task/dataset/split"),
            "subset": plan.pointer("/task/dataset/subset")
        },
        "runtime": uenv_common::preparation::runtime(plan, None),
        "scoring_enabled": plan.pointer("/scoring/enabled").and_then(Value::as_bool).unwrap_or(false),
        "agent": plan.pointer("/agent/implementation"),
        "backend": backend,
        "backend_resources": plan.pointer("/backend/resources"),
        "tools": tools,
        "model": {
            "model_id": plan.pointer("/model/model_id"),
            "source": plan.pointer("/model/source"),
            "generation": plan.pointer("/model/generation")
        },
        "schema": 3
    });
    let digest = uenv_contracts::digest(&identity)?;
    // v3 could mix overridden images and scored/unscored work. Preserve its
    // history, but never use that mixed evidence for the corrected identity.
    Ok(format!("resource-v4:{digest}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn disabled_estimation_preserves_execution_resources() {
        let plan = json!({"backend":{"resources":{"cpu_cores":2,"memory_bytes":9}}});
        assert_eq!(
            resolve_estimate(&plan, false).unwrap().resources,
            plan["backend"]["resources"]
        );
    }

    #[test]
    fn enabled_estimation_is_separate_and_has_stable_workload_identity() {
        let plan = json!({"episode_id":"private-episode","dataset_package":{"id":"pkg","version":"1","digest":"sha256:x"},"backend":{"implementation":{"id":"container"},"resources":{"memory_bytes":9}}});
        let estimate = resolve_estimate(&plan, true).unwrap();
        assert_eq!(estimate.source, "platform_default");
        assert_eq!(estimate.resources["memory_bytes"], 9);
        assert_eq!(
            estimate.resources["cpu_cores"],
            plan["backend"]["resources"]["cpu_cores"]
        );
        assert_eq!(plan["backend"]["resources"]["memory_bytes"], 9);
        assert!(
            profile_key(&plan)
                .unwrap()
                .starts_with("resource-v4:sha256:")
        );
    }

    #[test]
    fn profile_budget_bound_preserves_observations_freezes_and_canaries() {
        assert_eq!(bounded_profile_memory(1024, 512, 64, 0, false), 512);
        assert_eq!(bounded_profile_memory(1024, 512, 768, 0, false), 768);
        assert_eq!(bounded_profile_memory(1024, 512, 64, 1536, false), 1536);
        assert_eq!(bounded_profile_memory(1024, 512, 64, 0, true), 1024);
        assert_eq!(bounded_profile_memory(256, 512, 300, 0, false), 256);
    }

    #[test]
    fn explicit_scheduling_resources_override_online_cold_start_without_changing_execution() {
        let plan = json!({"backend":{"resources":{"cpu_cores":2,"memory_bytes":8,"disk_bytes":4,"process_limit":3}},"scheduling_resources":{"cpu_cores":1,"memory_bytes":16,"disk_bytes":4,"process_limit":3}});
        let estimate = resolve_estimate(&plan, true).unwrap();
        assert_eq!(estimate.source, "request_spec");
        assert_eq!(estimate.resources, plan["scheduling_resources"]);
        assert_eq!(plan["backend"]["resources"]["memory_bytes"], 8);
    }

    #[test]
    fn hub_prior_is_used_after_request_override_and_before_platform_default() {
        let plan = json!({
            "backend":{"resources":{"cpu_cores":2,"memory_bytes":8,"disk_bytes":4,"process_limit":3}},
            "scheduling_prior":{"cpu_cores":1,"memory_bytes":16,"disk_bytes":8,"process_limit":6}
        });
        let estimate = resolve_estimate(&plan, true).unwrap();
        assert_eq!(estimate.source, "hub_prior");
        // Unadmitted dimensions are floored at the Plan execution resources:
        // cpu rises 1 -> 2, dimensions above the Plan keep the prior value.
        assert_eq!(
            estimate.resources,
            json!({"cpu_cores":2,"memory_bytes":16,"disk_bytes":8,"process_limit":6})
        );
        let request = json!({"backend":plan["backend"],"scheduling_prior":plan["scheduling_prior"],
            "scheduling_resources":{"cpu_cores":1,"memory_bytes":32,"disk_bytes":8,"process_limit":6}});
        assert_eq!(
            resolve_estimate(&request, true).unwrap().source,
            "request_spec"
        );
    }

    #[test]
    fn hub_prior_below_plan_is_floored_per_dimension_and_equal_values_are_kept() {
        let execution = json!({"cpu_cores":2.5,"memory_bytes":16,"disk_bytes":8,"process_limit":6});
        for prior in [
            json!({"cpu_cores":0.5,"memory_bytes":1,"disk_bytes":1,"process_limit":1}),
            json!({"cpu_cores":2.5,"memory_bytes":16,"disk_bytes":8,"process_limit":6}),
        ] {
            let plan = json!({"backend":{"resources":execution},"scheduling_prior":prior});
            assert_eq!(resolve_estimate(&plan, true).unwrap().resources, execution);
        }
        // The floor never rewrites the locked execution resources themselves.
        let plan = json!({"backend":{"resources":execution},"scheduling_prior":{"cpu_cores":9,"memory_bytes":64,"disk_bytes":32,"process_limit":24}});
        assert_eq!(plan["backend"]["resources"], execution);
        assert_eq!(
            resolve_estimate(&plan, true).unwrap().resources,
            plan["scheduling_prior"]
        );
    }

    #[test]
    fn profile_key_separates_execution_families_without_storing_secrets_or_episode_ids() {
        let first = json!({"episode_id":"episode-a","dataset_package":{"id":"pkg","version":"1","digest":"sha256:x"},"agent":{"implementation":{"id":"agent","digest":"sha256:agent"}},"backend":{"implementation":{"id":"container","digest":"sha256:backend"},"resources":{"memory_bytes":100}},"tools":[],"model":{"endpoint":"https://secret.example","credential_ref":"secret-ref","model_id":"m1","source":"real","generation":{"max_output_tokens":100}}});
        let mut different = first.clone();
        different["episode_id"] = json!("episode-b");
        assert_eq!(
            profile_key(&first).unwrap(),
            profile_key(&different).unwrap()
        );
        different["backend"]["resources"]["memory_bytes"] = json!(200);
        assert_ne!(
            profile_key(&first).unwrap(),
            profile_key(&different).unwrap()
        );
        different = first.clone();
        different["model"]["endpoint"] = json!("https://another-secret.example");
        different["model"]["credential_ref"] = json!("another-secret");
        assert_eq!(
            profile_key(&first).unwrap(),
            profile_key(&different).unwrap()
        );
    }

    #[test]
    fn profile_identity_follows_effective_runtime_and_scoring_workload() {
        let mut plan = json!({"dataset_package":{"id":"pkg","digest":"sha256:a"},
            "backend":{"implementation":{"id":"backends/docker"},"resources":{"memory_bytes":100}},
            "task":{"runtime":{"image":"task@sha256:a"}},"scoring":{"enabled":false}});
        let task_key = profile_key(&plan).unwrap();
        plan["runtime"] = plan["task"]["runtime"].clone();
        assert_eq!(profile_key(&plan).unwrap(), task_key);
        plan["runtime"]["image"] = json!("override@sha256:b");
        let override_key = profile_key(&plan).unwrap();
        assert_ne!(override_key, task_key);
        plan["task"]["runtime"]["image"] = json!("ignored@sha256:c");
        assert_eq!(profile_key(&plan).unwrap(), override_key);
        plan["scoring"]["enabled"] = json!(true);
        assert_ne!(profile_key(&plan).unwrap(), override_key);
    }

    #[test]
    fn provisional_memory_applies_margin_and_respects_ceiling_and_lower_bound() {
        // No evidence at all: no provisional estimate.
        assert_eq!(provisional_memory(0, 0, 1_000), None);
        // Complete peak carries the 25% margin.
        assert_eq!(provisional_memory(800, 0, 10_000), Some(1_000));
        // Margin is clamped to the acknowledged-budget ceiling.
        assert_eq!(provisional_memory(800, 0, 900), Some(900));
        // A lower bound above the observed peak wins over the margin.
        assert_eq!(provisional_memory(100, 500, 10_000), Some(500));
        // Lower bound above the ceiling: protection wins, never clamped
        // below the observed lower bound.
        assert_eq!(provisional_memory(800, 2_000, 900), Some(2_000));
        // Lower-bound-only evidence (e.g. OOM) dispatches at the bound.
        assert_eq!(provisional_memory(0, 700, 10_000), Some(700));
    }

    #[test]
    fn pays_exploration_reserve_by_source() {
        assert!(pays_exploration_reserve("platform_default"));
        assert!(pays_exploration_reserve("online_profile_provisional"));
        assert!(pays_exploration_reserve("hub_prior"));
        assert!(!pays_exploration_reserve("online_profile"));
        assert!(!pays_exploration_reserve("request_spec"));
    }

    #[test]
    fn instance_image_profile_key_is_stable_for_same_image() {
        let plan = json!({
            "execution_kind": "instance_interaction",
            "instance": {
                "image": "registry.example/img:1",
                "extra_params": {"official_image": "swebench/sweb.eval.x86_64.x:latest"}
            },
            "scheduling_resources": {"memory_bytes": 1073741824u64, "cpu_cores": 1, "process_limit": 64, "disk_bytes": 1073741824u64}
        });
        let a = instance_image_profile_key(&plan).unwrap();
        let b = scheduling_profile_key(&plan).unwrap();
        assert_eq!(a, b);
        assert!(a.starts_with("instance-image-v1:"));
        assert_eq!(
            scheduling_estimate_ceiling(&plan),
            Some(1073741824u64)
        );
    }

    #[test]
    fn scheduling_estimate_ceiling_uses_acknowledged_budget() {
        let plain = json!({"backend":{"resources":{"memory_bytes":100}}});
        assert_eq!(scheduling_estimate_ceiling(&plain), Some(100));
        let prior_above = json!({"backend":{"resources":{"memory_bytes":100}},"scheduling_prior":{"memory_bytes":250}});
        assert_eq!(scheduling_estimate_ceiling(&prior_above), Some(250));
        // A prior below the execution resources is floored by them.
        let prior_below = json!({"backend":{"resources":{"memory_bytes":100}},"scheduling_prior":{"memory_bytes":40}});
        assert_eq!(scheduling_estimate_ceiling(&prior_below), Some(100));
    }

    #[test]
    fn memory_profile_needs_ten_samples_and_only_moves_up() {
        assert_eq!(apply_memory_fast_up(9, 100, 200), 100);
        assert_eq!(apply_memory_fast_up(10, 100, 109), 100);
        assert_eq!(apply_memory_fast_up(10, 100, 111), 111);
        assert_eq!(apply_memory_fast_up(100, 200, 100), 200);
    }
}
