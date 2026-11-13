//! Server capability filtering; resource arithmetic is shared with Worker admission.
use serde_json::Value;
pub use uenv_common::resource_admission::*;

pub fn compatible(worker: &Value, plan: &Value) -> bool {
    if plan.get("checkpoint_resume").is_some_and(|v| !v.is_null())
        && !super::worker_capacity::checkpoint_supported(worker)
    {
        return false;
    }
    // Instance plans carry no dataset or catalog components; only the
    // plan's explicit capabilities constrain placement. The env-gateway
    // backend is a Worker runtime capability, not a catalog item.
    if plan["execution_kind"] == "instance_interaction" {
        let Some(capabilities) = worker["capabilities"].as_array() else {
            return false;
        };
        let Some(required) = plan["required_capabilities"].as_array() else {
            return false;
        };
        return required.iter().all(|value| capabilities.contains(value));
    }
    let Some(capabilities) = worker["capabilities"].as_array() else {
        return false;
    };
    let Some(required) = plan["required_capabilities"].as_array() else {
        return false;
    };
    if required.iter().any(|v| !capabilities.contains(v)) {
        return false;
    }
    let Some(components) = worker["components"].as_array() else {
        return false;
    };
    components.contains(&plan["backend"]["implementation"])
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn checkpoint_resume_requires_v2_without_restricting_ordinary_work() {
        let mut worker = json!({"capabilities":[],"components":[{"id":"backend"}]});
        let mut plan =
            json!({"required_capabilities":[],"backend":{"implementation":{"id":"backend"}}});
        assert!(compatible(&worker, &plan));
        plan["checkpoint_resume"] = json!({"state":{"version":2}});
        assert!(!compatible(&worker, &plan));
        worker["capabilities"] = json!(["checkpoint.v1"]);
        assert!(!compatible(&worker, &plan));
        worker["capabilities"] = json!(["checkpoint.v2"]);
        assert!(compatible(&worker, &plan));
    }
}
