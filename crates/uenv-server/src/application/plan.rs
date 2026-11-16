//! Server-owned submission validation, plan resolution and retry construction.
use serde_json::Map;
use serde_json::Value;
use serde_json::json;
use std::collections::{BTreeMap, BTreeSet};
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::validation::seal_plan;
use uenv_common::validation::validate_execution_plan;
use uenv_common::validation::validate_run_purpose;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::array;
use uenv_contracts::object;
use uenv_contracts::string;
use uenv_contracts::u64_field;
/// Validate the shared submission before resolving each member independently.
/// `stored_run` is a read-only comparison value for this run_id, never a fallback
/// configuration. Production must repeat this check in the persistence transaction.
pub fn validate_batch_submission(
    batch: &Value,
    stored_run: Option<&Value>,
    schema: &ContractSchema,
) -> Result<()> {
    schema.validate_shape("BatchRequest", batch)?;
    let run = &batch["run_spec"];
    schema.validate_shape("RunSpec", run)?;
    validate_run_purpose(run)?;
    let run_id = string(run, "run_id")?;
    if let Some(stored) = stored_run {
        if string(stored, "run_id")? != run_id {
            return Err(ControlError::new("RUN_ID_MISMATCH"));
        }
        if !uenv_contracts::same_json(stored, run)? {
            return Err(ControlError::new("RUN_CONFIG_CONFLICT"));
        }
    }
    let batch_id = string(batch, "batch_id")?;
    let episodes = array(batch, "episodes")?;
    if episodes.is_empty() {
        return Err(ControlError::new("EMPTY_BATCH"));
    }
    let mut request_ids = BTreeSet::new();
    let mut episode_ids = BTreeSet::new();
    for (index, episode) in episodes.iter().enumerate() {
        schema.validate_shape("EpisodeRequest", episode)?;
        if string(episode, "batch_id")? != batch_id {
            return Err(ControlError::new("BATCH_ID_MISMATCH"));
        }
        if episode["sample_index"].as_u64() != Some(index as u64) {
            return Err(ControlError::new("SAMPLE_INDEX_MISMATCH"));
        }
        if !request_ids.insert(string(episode, "request_id")?)
            || !episode_ids.insert(string(episode, "episode_id")?)
        {
            return Err(ControlError::new("DUPLICATE_BATCH_MEMBER"));
        }
    }
    Ok(())
}

pub struct PlanResolver<'a> {
    pub schema: &'a ContractSchema,
    pub catalog: &'a ComponentCatalog,
    pub datasets: &'a uenv_common::dataset_catalog::DatasetCatalog,
    pub agent_profile: Option<&'a AgentToolProfile>,
}

impl PlanResolver<'_> {
    /// Resolve one validated batch member using the same BatchRequest.run_spec.
    /// This is an internal calculation, not a separate configuration RPC.
    pub fn resolve(&self, episode: &Value, run: &Value, accepted_at_ms: u64) -> Result<Value> {
        self.schema.validate_shape("EpisodeRequest", episode)?;
        self.schema.validate_shape("RunSpec", run)?;
        validate_run_purpose(run)?;

        if run["execution_kind"] == "instance_interaction" {
            let instance = run
                .get("instance")
                .ok_or_else(|| ControlError::new("MISSING_INSTANCE_SPEC"))?;
            let episode_id = string(episode, "episode_id")?.to_owned();
            let seed = episode.get("seed").cloned().unwrap_or_else(|| json!(0));
            let limits = run
                .get("limits")
                .ok_or_else(|| ControlError::new("MISSING_LIMITS"))?;
            // REST aliases (`public`/`open`) may still arrive via gRPC native
            // RunSpec; seal only canonical values Worker local_instance accepts.
            let network_policy = match instance
                .get("network_policy")
                .and_then(Value::as_str)
                .map(str::trim)
            {
                Some("restricted") => "restricted",
                Some("internet") | Some("public") | Some("open") => "internet",
                Some(other) => {
                    return Err(ControlError::new(format!(
                        "UNSUPPORTED_INSTANCE_NETWORK_POLICY:{other}"
                    )));
                }
                None => {
                    return Err(ControlError::new("MISSING_INSTANCE_NETWORK_POLICY"));
                }
            };
            let mut instance = instance.clone();
            instance["network_policy"] = json!(network_policy);
            let plan = json!({
                "episode_id": episode_id,
                "run_id": run["run_id"],
                "purpose": "trajectory_collection",
                "execution_kind": "instance_interaction",
                "seed": seed,
                "instance": instance,
                "limits": limits,
                "tools": [],
                // Workers advertise `local_instance.v1` when local Docker
                // instance sessions are enabled (see uenv-worker main).
                "required_capabilities": ["local_instance.v1"],
                "internet_access": network_policy == "internet",
                "attempt_id": 1,
                "deadline_at_ms": accepted_at_ms + limits["total_timeout_ms"].as_u64().ok_or_else(|| ControlError::new("INVALID_TOTAL_TIMEOUT"))?,
                "scheduling_resources": instance["resources"]
            });
            let plan = seal_plan(&plan)?;
            return Ok(plan);
        }

        let task = episode
            .get("task")
            .ok_or_else(|| ControlError::new("MISSING_FIELD:EpisodeRequest.task"))?;
        let task_schema = task
            .pointer("/input/schema_ref")
            .and_then(Value::as_str)
            .ok_or_else(|| ControlError::new("INVALID_TASK_SCHEMA"))?;
        let private_schema = episode
            .get("private_data")
            .filter(|_| run["scoring"]["enabled"] == true)
            .map(|private_data| {
                private_data
                    .get("schema_ref")
                    .and_then(Value::as_str)
                    .ok_or_else(|| ControlError::new("INVALID_PRIVATE_SCHEMA"))
            })
            .transpose()?;

        let mut selected = BTreeMap::<String, Value>::new();
        let mut required = BTreeSet::<String>::new();

        let mut plan = Map::new();
        plan.insert("run_id".to_owned(), run["run_id"].clone());
        for field in ["episode_id", "task", "seed"] {
            plan.insert(
                field.to_owned(),
                episode.get(field).cloned().ok_or_else(|| {
                    ControlError::new(format!("MISSING_FIELD:EpisodeRequest.{field}"))
                })?,
            );
        }
        if let Some(value) = episode
            .get("private_data")
            .filter(|_| run["scoring"]["enabled"] == true)
        {
            plan.insert("private_data".to_owned(), value.clone());
        }
        for field in [
            "purpose",
            "execution_kind",
            "instance",
            "model",
            "limits",
            "training",
            "scoring",
            "scheduling_resources",
        ] {
            if let Some(value) = run.get(field) {
                plan.insert(field.to_owned(), value.clone());
            }
        }

        let package = run
            .get("dataset_package")
            .ok_or_else(|| ControlError::new("MISSING_DATASET_PACKAGE"))?;
        let resolved_package =
            self.resolve_role(package, "environment", &mut selected, &mut required)?;
        if run["scoring"]["enabled"] == true {
            self.resolve_role(package, "scorer", &mut selected, &mut required)?;
        }
        let mut sample = json!({"task":task});
        if run["scoring"]["enabled"] == true {
            if let Some(private) = episode.get("private_data") {
                sample["private_data"] = private.clone();
            }
        }
        let resolved_dataset = self.datasets.validate_sample(
            &sample,
            &resolved_package,
            run.get("runtime"),
            run["scoring"]["enabled"] == true,
        )?;
        if episode["resolved_dataset"] != resolved_dataset {
            return Err(ControlError::new("DATASET_RELEASE_DIGEST_MISMATCH"));
        }
        plan.insert("resolved_dataset".to_owned(), resolved_dataset);
        plan.insert("dataset_package".to_owned(), resolved_package);
        for role in ["agent", "backend"] {
            let spec = run
                .get(role)
                .ok_or_else(|| ControlError::new(format!("MISSING_FIELD:RunSpec.{role}")))?;
            let mut resolved_spec = object(spec, role)?.clone();
            let requested = spec
                .get("implementation")
                .ok_or_else(|| ControlError::new("MISSING_COMPONENT_IMPLEMENTATION"))?;
            if role == "agent" {
                let config_schema = spec
                    .pointer("/config/schema_ref")
                    .and_then(Value::as_str)
                    .ok_or_else(|| ControlError::new("INVALID_COMPONENT_CONFIG"))?;
                let metadata = self.catalog.get(requested)?;
                if metadata.role_config_schemas.get(role).map(String::as_str) != Some(config_schema)
                {
                    return Err(ControlError::new("COMPONENT_CONFIG_SCHEMA_MISMATCH"));
                }
            }
            let resolved = self.resolve_role(requested, role, &mut selected, &mut required)?;
            resolved_spec.insert("implementation".to_owned(), resolved);
            plan.insert(role.to_owned(), Value::Object(resolved_spec));
        }

        let environment_metadata = self.catalog.get(&plan["dataset_package"])?;
        if let Some(prior) = &environment_metadata.resource_prior {
            self.schema.validate_shape("Resources", prior)?;
            plan.insert("scheduling_prior".to_owned(), prior.clone());
        }
        if !environment_metadata.task_schemas.contains(task_schema) {
            return Err(ControlError::new("COMPONENT_TASK_SCHEMA_MISMATCH"));
        }
        if let Some(private_schema) = private_schema
            && !environment_metadata
                .private_schemas
                .contains(private_schema)
        {
            return Err(ControlError::new("SCORER_PRIVATE_SCHEMA_MISMATCH"));
        }
        if environment_metadata.requires_internet_access {
            required.insert("internet_access.v1".to_owned());
        }

        let resolved_agent = plan
            .get("agent")
            .and_then(|v| v.get("implementation"))
            .ok_or_else(|| ControlError::new("MISSING_RESOLVED_AGENT"))?;
        let resolved_tools = self.resolve_tools(
            resolved_agent,
            array(run, "tools")?,
            &mut selected,
            &mut required,
        )?;
        // External services declare their network need through the same
        // registered capability, independent of the selected dataset.
        if resolved_tools
            .iter()
            .any(|t| t["execution_scope"] == "external_service")
        {
            required.insert("internet_access.v1".to_owned());
        }
        let internet_access = required.contains("internet_access.v1");
        // Derive task policy before adding the independent scoring capability.
        let scoring_internet_access = run["scoring"]["enabled"] == true
            && environment_metadata.requires_scoring_internet_access;
        if scoring_internet_access {
            required.insert("internet_access.v1".to_owned());
            plan.insert("scoring_internet_access".to_owned(), Value::Bool(true));
        }
        plan.insert("tools".to_owned(), Value::Array(resolved_tools));

        let backend = plan
            .get("backend")
            .and_then(|v| v.get("implementation"))
            .ok_or_else(|| ControlError::new("MISSING_RESOLVED_BACKEND"))?;
        let backend_metadata = self.catalog.get(backend)?;
        if (internet_access || scoring_internet_access)
            && !backend_metadata.supports_internet_access
        {
            return Err(ControlError::new("INTERNET_ACCESS_UNAVAILABLE"));
        }
        // Execution settings are forwarded unchanged. Resource interpretation
        // and selection belong to the Worker and its installed package.
        if let Some(runtime) = run.get("runtime") {
            plan.insert("runtime".to_owned(), runtime.clone());
        }
        if let Some(key) = episode.get("preparation_key") {
            plan.insert("preparation_key".to_owned(), key.clone());
        }

        plan.insert("attempt_id".to_owned(), json!(1));
        plan.insert(
            "required_capabilities".to_owned(),
            Value::Array(required.into_iter().map(Value::String).collect()),
        );
        plan.insert("internet_access".to_owned(), Value::Bool(internet_access));
        plan.insert(
            "deadline_at_ms".to_owned(),
            json!(
                accepted_at_ms
                    + run
                        .pointer("/limits/total_timeout_ms")
                        .and_then(Value::as_u64)
                        .ok_or_else(|| ControlError::new("INVALID_TOTAL_TIMEOUT"))?
            ),
        );
        let plan = seal_plan(&Value::Object(plan))?;
        validate_execution_plan(&plan, self.schema)?;
        Ok(plan)
    }

    fn resolve_role(
        &self,
        requested: &Value,
        role: &str,
        selected: &mut BTreeMap<String, Value>,
        required: &mut BTreeSet<String>,
    ) -> Result<Value> {
        if !self.catalog.get(requested)?.roles.contains(role) {
            return Err(ControlError::new(format!("COMPONENT_ROLE_MISMATCH:{role}")));
        }
        self.resolve_component(requested, selected, required)
    }

    fn resolve_component(
        &self,
        requested: &Value,
        selected: &mut BTreeMap<String, Value>,
        required: &mut BTreeSet<String>,
    ) -> Result<Value> {
        let metadata = self.catalog.get(requested)?.clone();
        self.schema
            .validate_shape("ResolvedComponent", &metadata.component)?;
        if !matches_ref(requested, &metadata.component)? {
            return Err(ControlError::new("COMPONENT_RESOLUTION_MISMATCH"));
        }
        let id = string(&metadata.component, "id")?.to_owned();
        if let Some(existing) = selected.get(&id) {
            if existing != &metadata.component {
                return Err(ControlError::new("CONFLICTING_COMPONENT_LOCK"));
            }
            return Ok(existing.clone());
        }
        selected.insert(id, metadata.component.clone());
        required.extend(metadata.required_capabilities);
        Ok(metadata.component)
    }

    fn resolve_tools(
        &self,
        agent: &Value,
        bindings: &[Value],
        selected: &mut BTreeMap<String, Value>,
        required: &mut BTreeSet<String>,
    ) -> Result<Vec<Value>> {
        let agent_profile = self
            .agent_profile
            .ok_or_else(|| ControlError::new("AGENT_PROFILE_NOT_INSTALLED"))?;
        if !matches_ref(agent, &agent_profile.agent)? {
            return Err(ControlError::new("AGENT_PROFILE_MISMATCH"));
        }
        let names: Vec<&str> = bindings
            .iter()
            .map(|binding| string(binding, "name"))
            .collect::<Result<_>>()?;
        if names.iter().copied().collect::<BTreeSet<_>>().len() != names.len() {
            return Err(ControlError::new("DUPLICATE_TOOL_NAME"));
        }
        let provided: BTreeSet<String> = names.iter().map(|name| (*name).to_owned()).collect();
        if !agent_profile.required_names.is_subset(&provided) {
            return Err(ControlError::new("MISSING_REQUIRED_TOOLS"));
        }
        let mut resolved = Vec::with_capacity(bindings.len());
        for binding in bindings {
            let name = string(binding, "name")?;
            let requested = binding
                .get("implementation")
                .ok_or_else(|| ControlError::new("MISSING_TOOL_IMPLEMENTATION"))?;
            let config_schema = binding
                .pointer("/config/schema_ref")
                .and_then(Value::as_str)
                .ok_or_else(|| ControlError::new("INVALID_TOOL_CONFIG"))?;
            let metadata = self.catalog.get(requested)?;
            if metadata.role_config_schemas.get("tool").map(String::as_str) != Some(config_schema) {
                return Err(ControlError::new("TOOL_CONFIG_SCHEMA_MISMATCH"));
            }

            let support = metadata
                .tool
                .as_ref()
                .ok_or_else(|| ControlError::new("TOOL_METADATA_MISSING"))?;
            if let Some(owner) = &support.native_agent {
                if owner != agent {
                    return Err(ControlError::new("NATIVE_TOOL_AGENT_MISMATCH"));
                }
                if metadata.component["version"] != owner["version"]
                    || metadata.component["digest"] != owner["digest"]
                {
                    return Err(ControlError::new("NATIVE_TOOL_VERSION_MISMATCH"));
                }
            }
            if support.execution_scope == "agent_state" && !support.required_capabilities.is_empty()
            {
                return Err(ControlError::new("STATE_TOOL_REQUESTS_EXTERNAL_CAPABILITY"));
            }
            let implementation = self.resolve_role(requested, "tool", selected, required)?;
            required.extend(support.required_capabilities.iter().cloned());
            let mut tool = json!({
                "name": name,
                "implementation": implementation,
                "config": binding.get("config").cloned().ok_or_else(|| ControlError::new("MISSING_TOOL_CONFIG"))?,
                "execution_scope": support.execution_scope,
                "required_capabilities": support.required_capabilities,
            });
            if let Some(owner) = &support.native_agent {
                tool["native_agent"] = owner.clone();
            }
            resolved.push(tool);
        }
        Ok(resolved)
    }
}

pub fn retry_execution_plan(
    plan: &Value,
    schema: &ContractSchema,
    failed_attempts: u64,
    max_attempts: u64,
) -> Result<Value> {
    validate_execution_plan(plan, schema)?;
    let attempt_id = u64_field(plan, "attempt_id")?;
    if failed_attempts >= max_attempts {
        return Err(ControlError::new("MAX_ATTEMPTS_REACHED"));
    }
    let mut next = object(plan, "ExecutionPlan")?.clone();
    next.insert("attempt_id".to_owned(), json!(attempt_id + 1));
    seal_plan(&Value::Object(next))
}

/// Build the plan for a checkpoint-resume attempt. This is not a failure
/// retry: the attempt counter still advances for fencing, but the resume is
/// not charged against `max_attempts`, and the locked configuration is
/// carried over unchanged apart from `checkpoint_resume`.
pub fn resume_execution_plan(
    plan: &Value,
    resume: &Value,
    schema: &ContractSchema,
) -> Result<Value> {
    validate_execution_plan(plan, schema)?;
    let attempt_id = u64_field(plan, "attempt_id")?;
    let mut next = object(plan, "ExecutionPlan")?.clone();
    next.insert("attempt_id".to_owned(), json!(attempt_id + 1));
    next.insert("checkpoint_resume".to_owned(), resume.clone());
    seal_plan(&Value::Object(next))
}

fn matches_ref(requested: &Value, resolved: &Value) -> Result<bool> {
    Ok(string(requested, "id")? == string(resolved, "id")?
        && string(requested, "version")? == string(resolved, "version")?
        && requested
            .get("digest")
            .is_none_or(|value| Some(value) == resolved.get("digest")))
}
