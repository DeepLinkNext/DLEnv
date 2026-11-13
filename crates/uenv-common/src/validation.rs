use serde_json::Value;
use std::collections::BTreeSet;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::array;
use uenv_contracts::digest;
use uenv_contracts::object;
use uenv_contracts::string;
use uenv_contracts::u64_field;

/// Maximum portable R2 state payload; shared by producers and import readers.
pub const CHECKPOINT_STATE_MAX_BYTES: usize = 1024 * 1024;

pub fn read_checkpoint_state(
    files: &dyn crate::ports::FileStore,
    reference: &Value,
) -> Result<Value> {
    use std::io::Read;
    if reference["size_bytes"]
        .as_u64()
        .is_none_or(|n| n > CHECKPOINT_STATE_MAX_BYTES as u64)
    {
        return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
    }
    let mut bytes = Vec::new();
    files
        .open_reader(reference)?
        .take(CHECKPOINT_STATE_MAX_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| ControlError::new("CHECKPOINT_STATE_MISSING"))?;
    if bytes.len() > CHECKPOINT_STATE_MAX_BYTES {
        return Err(ControlError::new("CHECKPOINT_STATE_TOO_LARGE"));
    }
    serde_json::from_slice(&bytes).map_err(|_| ControlError::new("CHECKPOINT_STATE_INVALID"))
}

/// Checkpoints resume Agent operations; interactive instance sessions have no
/// operation checkpoint boundary and cannot accept a pause intent.
pub fn validate_checkpoint_execution(plan: &Value) -> Result<()> {
    if plan["execution_kind"] == "instance_interaction" {
        return Err(ControlError::new("CHECKPOINT_EXECUTION_UNSUPPORTED"));
    }
    Ok(())
}

pub fn seal_plan(plan: &Value) -> Result<Value> {
    let mut object = object(plan, "ExecutionPlan")?.clone();
    object.remove("plan_digest");
    // checkpoint_resume is an execution directive pointing at digest-verified
    // checkpoint state, not part of the locked execution configuration; the
    // checkpoint manifest digest computed by Runtime
    // already excludes it. Excluding it here keeps one attempt's identity
    // stable across a same-attempt (Worker-local) resume. The field itself
    // stays in the returned Plan; only the digest input is stripped.
    let mut digest_input = object.clone();
    digest_input.remove("checkpoint_resume");
    let sealed_digest = digest(&Value::Object(digest_input))?;
    object.insert("plan_digest".to_owned(), Value::String(sealed_digest));
    Ok(Value::Object(object))
}

pub fn validate_execution_plan(plan: &Value, schema: &ContractSchema) -> Result<()> {
    schema.validate_shape("ExecutionPlan", plan)?;
    if plan["execution_kind"] == "instance_interaction" {
        let limits = plan
            .get("limits")
            .ok_or_else(|| ControlError::new("MISSING_LIMITS"))?;
        schema.validate_shape("Limits", limits)?;
        if u64_field(limits, "finalize_reserve_ms")? > u64_field(limits, "total_timeout_ms")? {
            return Err(ControlError::new("INVALID_FINALIZE_RESERVE"));
        }
        validate_run_purpose(plan)?;
        if seal_plan(plan)?.get("plan_digest") != plan.get("plan_digest") {
            return Err(ControlError::new("PLAN_DIGEST_MISMATCH"));
        }
        return Ok(());
    }
    if plan["resolved_dataset"]["dataset"] != plan["task"]["dataset"] {
        return Err(ControlError::new("DATASET_IDENTITY_MISMATCH"));
    }
    schema.validate_shape("ResolvedComponent", &plan["dataset_package"])?;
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
    if config.get("execution_kind").and_then(Value::as_str) == Some("instance_interaction") {
        if string(config, "purpose")? != "trajectory_collection" {
            return Err(ControlError::new("INSTANCE_INTERACTION_PURPOSE_INVALID"));
        }
        if config.get("training").is_some()
            || config.get("dataset_package").is_some()
            || config.get("agent").is_some()
            || config.get("model").is_some()
            || config.get("backend").is_some()
            || config
                .get("tools")
                .and_then(Value::as_array)
                .is_some_and(|tools| !tools.is_empty())
            || config.get("scoring").is_some()
        {
            return Err(ControlError::new(
                "INSTANCE_INTERACTION_COMPONENTS_FORBIDDEN",
            ));
        }
        return Ok(());
    }
    if config
        .pointer("/model/max_transport_retries")
        .and_then(Value::as_u64)
        != Some(0)
    {
        return Err(ControlError::new("UNSUPPORTED_MODEL_TRANSPORT_RETRIES"));
    }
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
    if scoring.keys().any(|key| key != "enabled") {
        return Err(ControlError::new("UNKNOWN_SCORING_FIELD"));
    }
    let enabled = scoring
        .get("enabled")
        .and_then(Value::as_bool)
        .ok_or_else(|| ControlError::new("INVALID_SCORING_ENABLED"))?;
    if !enabled && purpose != "trajectory_collection" {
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
    if plan["execution_kind"] == "instance_interaction" {
        if result["execution_kind"] != "instance_interaction" {
            return Err(ControlError::new("RESULT_EXECUTION_KIND_MISMATCH"));
        }
    } else if result.get("sample_id") != plan.pointer("/task/sample_id")
        || result.get("dataset") != plan.pointer("/task/dataset")
    {
        return Err(ControlError::new("RESULT_IDENTITY_MISMATCH"));
    }
    if plan["execution_kind"] != "instance_interaction"
        && plan["scoring"]["enabled"] == false
        && result.get("score").is_some()
    {
        return Err(ControlError::new("UNEXPECTED_SCORE"));
    }
    if let Some(score) = result.get("score") {
        schema.validate_shape("ScoreResult", score)?;
        if score.get("scorer") != plan.get("dataset_package") {
            return Err(ControlError::new("RESULT_SCORER_MISMATCH"));
        }
    }
    if string(result, "execution_status")? == "completed"
        && plan["execution_kind"] != "instance_interaction"
    {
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
        if plan["execution_kind"] != "instance_interaction"
            && plan["scoring"]["enabled"] == true
            && result.pointer("/score/status").and_then(Value::as_str) != Some("ok")
        {
            return Err(ControlError::new("MISSING_SUCCESSFUL_SCORE"));
        }
    }
    Ok(())
}

#[cfg(test)]
mod interaction_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn seal_plan_digest_ignores_checkpoint_resume_but_keeps_the_field() {
        let base = json!({
            "episode_id":"episode-1", "run_id":"run-1", "attempt_id":1, "seed":7,
            "task":{"x":1}
        });
        let sealed = seal_plan(&base).unwrap();
        let mut resumed = sealed.clone();
        resumed["checkpoint_resume"] = json!({"manifest":{"generation":3},"state":{}});
        // Attaching the resume directive must not change the sealed digest,
        // or a same-attempt Worker-local resume would invalidate the Plan
        // (and its trajectory spool identity) it is resuming.
        assert_eq!(
            seal_plan(&resumed).unwrap()["plan_digest"],
            sealed["plan_digest"]
        );
        let resealed = seal_plan(&resumed).unwrap();
        assert_eq!(
            resealed["checkpoint_resume"],
            json!({"manifest":{"generation":3},"state":{}})
        );
        // Locked configuration changes still change the digest.
        let mut changed = sealed.clone();
        changed["seed"] = json!(8);
        assert_ne!(
            seal_plan(&changed).unwrap()["plan_digest"],
            sealed["plan_digest"]
        );
    }

    #[test]
    fn interaction_plan_and_result_do_not_require_dataset_identity() {
        let schema = ContractSchema::bundled();
        let plan = json!({
            "episode_id":"episode-1", "run_id":"run-1", "purpose":"trajectory_collection", "seed":0,
            "execution_kind":"instance_interaction", "attempt_id":1,
            "limits":{"total_timeout_ms":60000,"finalize_reserve_ms":0,"max_generations":1,"max_tool_calls":0,"max_total_output_tokens":1},
            "tools":[], "required_capabilities":[], "internet_access":false,
            "deadline_at_ms":60000,
            "scheduling_resources":{"cpu_cores":1,"memory_bytes":1,"process_limit":1,"disk_bytes":1},
            "instance":{"image":"sandbox:latest","cluster_name":"dbox","ttl_seconds":60,"user":"u","project":"p","credential_ref":"c","network_policy":"restricted","session_timeout_ms":1000,"resources":{"cpu_cores":1,"memory_bytes":1,"process_limit":1,"disk_bytes":1}}
        });
        let plan = seal_plan(&plan).unwrap();
        validate_execution_plan(&plan, &schema).unwrap();
        let result = json!({
            "run_id":"run-1", "episode_id":"episode-1", "attempt_id":1,
            "execution_kind":"instance_interaction", "execution_status":"completed",
            "final_answer":[], "termination_reason":"environment_terminal",
            "finished_at_ms":10, "usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0},
            "cleanup_status":"completed"
        });
        validate_result_for_plan(&result, &plan, &schema).unwrap();
    }
}
