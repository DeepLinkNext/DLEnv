//! Scheduling-only estimates. These values never replace Worker execution limits.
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
pub const MEMORY_CANARY_TARGET_PERCENT: u64 = 90;
pub const MEMORY_CANARY_SAMPLES: u64 = 10;
const FAST_UP_NUMERATOR: u64 = 110;
const FAST_UP_DENOMINATOR: u64 = 100;

/// Increase memory estimates quickly after a sufficiently supported high-water sample.
/// This first implementation deliberately has no automatic downward transition; canary
/// evaluation and the shadow rollout gate must be implemented before reductions are safe.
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
    resources["memory_bytes"] = json!(1073741824u64);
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
        "runtime_image": plan.pointer("/task/runtime/image"),
        "agent": plan.pointer("/agent/implementation"),
        "backend": backend,
        "backend_resources": plan.pointer("/backend/resources"),
        "tools": tools,
        "model": {
            "model_id": plan.pointer("/model/model_id"),
            "source": plan.pointer("/model/source"),
            "generation": plan.pointer("/model/generation")
        },
        "schema": 2
    });
    let digest = uenv_contracts::digest(&identity)?;
    Ok(format!("resource-v2:{digest}"))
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
        assert_eq!(estimate.resources["memory_bytes"], 1073741824u64);
        assert_eq!(
            estimate.resources["cpu_cores"],
            plan["backend"]["resources"]["cpu_cores"]
        );
        assert_eq!(plan["backend"]["resources"]["memory_bytes"], 9);
        assert!(
            profile_key(&plan)
                .unwrap()
                .starts_with("resource-v2:sha256:")
        );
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
    fn memory_profile_needs_ten_samples_and_only_moves_up() {
        assert_eq!(apply_memory_fast_up(9, 100, 200), 100);
        assert_eq!(apply_memory_fast_up(10, 100, 109), 100);
        assert_eq!(apply_memory_fast_up(10, 100, 111), 111);
        assert_eq!(apply_memory_fast_up(100, 200, 100), 200);
    }
}
