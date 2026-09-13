use serde_json::Value;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::array;
use uenv_contracts::digest;
use uenv_contracts::object;
use uenv_contracts::string;
use uenv_contracts::u64_field;
pub fn seal_plan(plan: &Value) -> Result<Value> {
    let mut object = object(plan, "ExecutionPlan")?.clone();
    object.remove("plan_digest");
    let value = Value::Object(object.clone());
    object.insert("plan_digest".to_owned(), Value::String(digest(&value)?));
    Ok(Value::Object(object))
}

pub fn validate_execution_plan(plan: &Value, schema: &ContractSchema) -> Result<()> {
    schema.validate_shape("ExecutionPlan", plan)?;
    schema.validate_shape("ResolvedComponent", &plan["dataset_package"])?;
    schema.validate_shape("TypedConfig", &plan["environment"])?;
    if plan["scoring"]["enabled"] == true {
        schema.validate_shape("TypedConfig", &plan["scoring"]["config"])?;
    }
    if seal_plan(plan)?.get("plan_digest") != plan.get("plan_digest") {
        return Err(ControlError::new("PLAN_DIGEST_MISMATCH"));
    }
    let task = plan
        .get("task")
        .ok_or_else(|| ControlError::new("MISSING_TASK"))?;
    if digest(
        task.get("input")
            .ok_or_else(|| ControlError::new("MISSING_TASK_INPUT"))?,
    )? != string(task, "input_digest")?
    {
        return Err(ControlError::new("INPUT_DIGEST_MISMATCH"));
    }
    let tools = array(plan, "tools")?;
    let names: Vec<&str> = tools
        .iter()
        .map(|v| string(v, "name"))
        .collect::<Result<_>>()?;
    if names.iter().copied().collect::<BTreeSet<_>>().len() != names.len() {
        return Err(ControlError::new("DUPLICATE_TOOL_NAME"));
    }
    let required: Vec<&str> = array(plan, "required_capabilities")?
        .iter()
        .map(|v| {
            v.as_str()
                .ok_or_else(|| ControlError::new("INVALID_CAPABILITY"))
        })
        .collect::<Result<_>>()?;
    if required.iter().copied().collect::<BTreeSet<_>>().len() != required.len() {
        return Err(ControlError::new("DUPLICATE_CAPABILITY"));
    }
    let required_set: BTreeSet<&str> = required.into_iter().collect();
    for tool in tools {
        schema.validate_shape("ResolvedToolBinding", tool)?;
        if let Some(owner) = tool.get("native_agent") {
            if Some(owner) != plan.pointer("/agent/implementation") {
                return Err(ControlError::new("NATIVE_TOOL_AGENT_MISMATCH"));
            }
            if tool["implementation"]["version"] != owner["version"]
                || tool["implementation"]["digest"] != owner["digest"]
            {
                return Err(ControlError::new("NATIVE_TOOL_VERSION_MISMATCH"));
            }
        }
        for capability in array(tool, "required_capabilities")? {
            let capability = capability
                .as_str()
                .ok_or_else(|| ControlError::new("INVALID_CAPABILITY"))?;
            if !required_set.contains(capability) {
                return Err(ControlError::new("MISSING_TOOL_CAPABILITIES"));
            }
        }
    }
    let limits = plan
        .get("limits")
        .ok_or_else(|| ControlError::new("MISSING_LIMITS"))?;
    schema.validate_shape("Limits", limits)?;
    if u64_field(limits, "finalize_reserve_ms")? > u64_field(limits, "total_timeout_ms")? {
        return Err(ControlError::new("INVALID_FINALIZE_RESERVE"));
    }
    validate_run_purpose(plan)?;
    if plan["scoring"]["enabled"] == false && plan.get("private_data").is_some() {
        return Err(ControlError::new("PRIVATE_DATA_WITHOUT_SCORER"));
    }
    Ok(())
}

/// Shared semantic check for the submission and resolved plan boundaries.
pub fn validate_run_purpose(config: &Value) -> Result<()> {
    let purpose = string(config, "purpose")?;
    if !["evaluation", "training", "trajectory_collection"].contains(&purpose) {
        return Err(ControlError::new("INVALID_PURPOSE"));
    }
    match (purpose, config.get("training")) {
        ("training", None) => return Err(ControlError::new("MISSING_TRAINING_CONFIGURATION")),
        ("evaluation" | "trajectory_collection", Some(_)) => {
            return Err(ControlError::new("UNEXPECTED_TRAINING_CONFIGURATION"));
        }
        _ => {}
    }
    let scoring = config
        .get("scoring")
        .ok_or_else(|| ControlError::new("MISSING_SCORING_CONFIGURATION"))?;
    let scoring = object(scoring, "scoring")?;
    if scoring
        .keys()
        .any(|key| key != "enabled" && key != "config")
    {
        return Err(ControlError::new("UNKNOWN_SCORING_FIELD"));
    }
    let enabled = scoring
        .get("enabled")
        .and_then(Value::as_bool)
        .ok_or_else(|| ControlError::new("INVALID_SCORING_ENABLED"))?;
    if enabled != scoring.contains_key("config") {
        return Err(ControlError::new("SCORING_CONFIG_MISMATCH"));
    }
    if enabled {
        object(&scoring["config"], "scoring.config")?;
    } else if purpose != "trajectory_collection" {
        return Err(ControlError::new("SCORING_REQUIRED"));
    }
    Ok(())
}

/// Server must apply this together with full schema and lease validation.
/// The plan is the source of scoring intent; absent results never disable scoring.
pub fn validate_result_for_plan(
    result: &Value,
    plan: &Value,
    schema: &ContractSchema,
) -> Result<()> {
    schema.validate_shape("EpisodeResult", result)?;
    for field in ["run_id", "episode_id", "attempt_id"] {
        if result.get(field) != plan.get(field) {
            return Err(ControlError::new("RESULT_IDENTITY_MISMATCH"));
        }
    }
    if result.get("task_id") != plan.pointer("/task/task_id") {
        return Err(ControlError::new("RESULT_IDENTITY_MISMATCH"));
    }
    if plan["scoring"]["enabled"] == false && result.get("score").is_some() {
        return Err(ControlError::new("UNEXPECTED_SCORE"));
    }
    if let Some(score) = result.get("score") {
        schema.validate_shape("ScoreResult", score)?;
        if score.get("scorer") != plan.get("dataset_package") {
            return Err(ControlError::new("RESULT_SCORER_MISMATCH"));
        }
    }
    if string(result, "execution_status")? == "completed" {
        for field in [
            "final_answer",
            "termination_reason",
            "trajectory_ref",
            "started_at_ms",
        ] {
            if result.get(field).is_none_or(Value::is_null) {
                return Err(ControlError::new("INCOMPLETE_RESULT"));
            }
        }
        if plan["scoring"]["enabled"] == true
            && result.pointer("/score/status").and_then(Value::as_str) != Some("ok")
        {
            return Err(ControlError::new("MISSING_SUCCESSFUL_SCORE"));
        }
    }
    Ok(())
}

pub fn verify_actual_tools(expected: &[Value], actual: &[Value]) -> Result<()> {
    fn routes(values: &[Value]) -> Result<BTreeMap<String, Value>> {
        let mut routes = BTreeMap::new();
        for value in values {
            let name = string(value, "name")?.to_owned();
            if routes.insert(name, value.clone()).is_some() {
                return Err(ControlError::new("DUPLICATE_ACTUAL_TOOL_NAME"));
            }
        }
        Ok(routes)
    }
    if routes(expected)? != routes(actual)? {
        return Err(ControlError::new("ACTUAL_TOOL_ROUTING_MISMATCH"));
    }
    Ok(())
}
