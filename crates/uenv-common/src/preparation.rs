//! Fixed publication identities derived from an already validated execution plan.
//! No request-provided cache key, local path, credential or model enters this identity.
use serde_json::{Value, json};
use uenv_contracts::{ContractSchema, Result};

/// Resolve the effective runtime with the same precedence for preparation,
/// execution and scheduling identity. The package digest locks the fallback
/// manifest when a caller only has the resolved plan.
pub fn runtime<'a>(plan: &'a Value, manifest: Option<&'a Value>) -> Option<&'a Value> {
    plan.get("runtime").or_else(|| {
        (plan["backend"]["implementation"]["id"] != "backends/process")
            .then(|| plan["task"].get("runtime").or_else(|| manifest.and_then(|m| m.get("runtime"))))
            .flatten()
    })
}

pub fn selection(plan: &Value) -> Result<Option<Value>> {
    if plan["execution_kind"] == "instance_interaction" {
        return Ok(None);
    }
    let mut tools = plan["tools"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|binding| binding["implementation"].clone())
        .collect::<Vec<_>>();
    tools.sort_by_cached_key(|value| value.to_string());
    tools.dedup();
    let mut selected = json!({
        "dataset": plan["resolved_dataset"],
        "dataset_package": plan["dataset_package"],
        "agent": plan["agent"]["implementation"],
        "tools": tools,
        "backend": plan["backend"]["implementation"],
    });
    if let Some(runtime) = runtime(plan, None) {
        selected["runtime"] = runtime.clone();
    }
    ContractSchema::bundled().validate("ResourceSelection", &selected)?;
    Ok(Some(selected))
}

pub fn key(selected: &Value) -> Result<String> {
    ContractSchema::bundled().validate("ResourceSelection", selected)?;
    uenv_contracts::digest(selected)
}
