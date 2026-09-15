use std::collections::BTreeMap;
use std::collections::BTreeSet;

use serde_json::Value;
use serde_json::json;

use crate::ControlError;
use crate::Result;
use crate::ports::Backend;
use crate::ports::ModelProvider;
use crate::ports::ToolHost;
use uenv_common::ports::Cancellation;
use uenv_common::ports::Clock;
use uenv_common::ports::FileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::array;
use uenv_contracts::bool_field;
use uenv_contracts::canonical_bytes;
use uenv_contracts::object;
use uenv_contracts::string;
use uenv_contracts::u64_field;

// Storage policy, not a dataset or RunSpec option. Large payloads must be
// externalized as ArtifactRef before they reach the trajectory writer.
const TRAJECTORY_SEGMENT_MAX_BYTES: usize = 4 * 1024 * 1024;

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Usage {
    pub generation_count: u64,
    pub tool_call_count: u64,
    pub output_token_count: u64,
}

impl Usage {
    pub fn to_value(&self) -> Value {
        json!({
            "generation_count": self.generation_count,
            "tool_call_count": self.tool_call_count,
            "output_token_count": self.output_token_count,
        })
    }

    pub fn from_value(value: &Value) -> Result<Self> {
        Ok(Self {
            generation_count: u64_field(value, "generation_count")?,
            tool_call_count: u64_field(value, "tool_call_count")?,
            output_token_count: u64_field(value, "output_token_count")?,
        })
    }
}

pub struct BudgetEnforcer {
    deadline_at_ms: u64,
    interaction_deadline_at_ms: u64,
    max_generations: u64,
    max_tool_calls: u64,
    max_total_output_tokens: u64,
    usage: Usage,
}

impl BudgetEnforcer {
    fn from_plan_with_deadlines(
        plan: &Value,
        usage: Usage,
        deadline_at_ms: u64,
        interaction_deadline_at_ms: u64,
    ) -> Result<Self> {
        let limits = plan
            .get("limits")
            .ok_or_else(|| ControlError::new("MISSING_LIMITS"))?;
        let result = Self {
            deadline_at_ms,
            interaction_deadline_at_ms,
            max_generations: u64_field(limits, "max_generations")?,
            max_tool_calls: u64_field(limits, "max_tool_calls")?,
            max_total_output_tokens: u64_field(limits, "max_total_output_tokens")?,
            usage,
        };
        result.validate_usage()?;
        Ok(result)
    }

    pub fn from_dispatch(dispatch: &Value, clock: &dyn Clock) -> Result<Self> {
        let plan = dispatch
            .get("plan")
            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_PLAN"))?;
        let usage = Usage::from_value(
            dispatch
                .get("consumed_usage")
                .ok_or_else(|| ControlError::new("MISSING_CONSUMED_USAGE"))?,
        )?;
        let transmitted_remaining = u64_field(dispatch, "remaining_timeout_ms")?;
        let now = clock.monotonic_ms();
        let deadline_at_ms = now
            .checked_add(transmitted_remaining)
            .ok_or_else(|| ControlError::new("INVALID_REMAINING_TIMEOUT"))?;
        let finalize_reserve_ms = u64_field(
            plan.get("limits")
                .ok_or_else(|| ControlError::new("MISSING_LIMITS"))?,
            "finalize_reserve_ms",
        )?;
        let interaction_deadline_at_ms = now
            .checked_add(transmitted_remaining.saturating_sub(finalize_reserve_ms))
            .ok_or_else(|| ControlError::new("INVALID_REMAINING_TIMEOUT"))?;
        Self::from_plan_with_deadlines(plan, usage, deadline_at_ms, interaction_deadline_at_ms)
    }

    fn validate_usage(&self) -> Result<()> {
        if self.usage.generation_count > self.max_generations
            || self.usage.tool_call_count > self.max_tool_calls
            || self.usage.output_token_count > self.max_total_output_tokens
        {
            return Err(ControlError::new("CONSUMED_USAGE_EXCEEDS_LIMITS"));
        }
        Ok(())
    }

    pub fn check_total(&self, clock: &dyn Clock) -> Result<()> {
        if clock.monotonic_ms() >= self.deadline_at_ms {
            return Err(ControlError::new("EPISODE_TIMEOUT"));
        }
        Ok(())
    }

    pub fn check_interaction(&self, clock: &dyn Clock) -> Result<()> {
        let now = clock.monotonic_ms();
        if now >= self.deadline_at_ms {
            return Err(ControlError::new("EPISODE_TIMEOUT"));
        }
        if now >= self.interaction_deadline_at_ms {
            return Err(ControlError::new("FINALIZE_RESERVE_REACHED"));
        }
        Ok(())
    }

    pub fn begin_model(&mut self, clock: &dyn Clock, requested: u64) -> Result<u64> {
        self.check_interaction(clock)?;
        if self.usage.generation_count >= self.max_generations {
            return Err(ControlError::new("GENERATION_LIMIT"));
        }
        if self.usage.output_token_count >= self.max_total_output_tokens {
            return Err(ControlError::new("OUTPUT_TOKEN_LIMIT"));
        }
        self.usage.generation_count += 1;
        let reserved = requested.min(self.max_total_output_tokens - self.usage.output_token_count);
        self.usage.output_token_count += reserved;
        Ok(reserved)
    }

    pub fn finish_model(&mut self, reserved: u64, output_tokens: u64) -> Result<()> {
        self.usage.output_token_count = self
            .usage
            .output_token_count
            .checked_sub(reserved)
            .ok_or_else(|| ControlError::new("INVALID_TOKEN_RESERVATION"))?
            .checked_add(output_tokens)
            .ok_or_else(|| ControlError::new("OUTPUT_TOKEN_LIMIT"))?;
        if self.usage.output_token_count > self.max_total_output_tokens {
            return Err(ControlError::new("OUTPUT_TOKEN_LIMIT"));
        }
        Ok(())
    }

    pub fn begin_tool(&mut self, clock: &dyn Clock) -> Result<()> {
        self.check_interaction(clock)?;
        if self.usage.tool_call_count >= self.max_tool_calls {
            return Err(ControlError::new("TOOL_CALL_LIMIT"));
        }
        self.usage.tool_call_count += 1;
        Ok(())
    }

    pub fn remaining_finalize_ms(&self, clock: &dyn Clock) -> Result<u64> {
        let now = clock.monotonic_ms();
        if now >= self.deadline_at_ms {
            return Err(ControlError::new("EPISODE_TIMEOUT"));
        }
        Ok(self.deadline_at_ms - now)
    }

    /// The original local monotonic deadline; scoring must never restart it.
    pub fn finalize_deadline_ms(&self) -> u64 {
        self.deadline_at_ms
    }

    pub fn remaining_interaction_ms(&self, clock: &dyn Clock) -> Result<u64> {
        let now = clock.monotonic_ms();
        if now >= self.deadline_at_ms {
            return Err(ControlError::new("EPISODE_TIMEOUT"));
        }
        if now >= self.interaction_deadline_at_ms {
            return Err(ControlError::new("FINALIZE_RESERVE_REACHED"));
        }
        Ok(self.interaction_deadline_at_ms - now)
    }

    pub fn usage(&self) -> Usage {
        self.usage.clone()
    }
}

pub struct TrajectoryWriter {
    schema: ContractSchema,
    run_id: String,
    episode_id: String,
    attempt_id: u64,
    task_id: String,
    events: Vec<Value>,
    next_sequence: u64,
    sealed: bool,
    complete: bool,
    spool: Option<crate::event_spool::EventSpool>,
}

impl TrajectoryWriter {
    pub(crate) fn begin_operation(&mut self) -> bool {
        let previous = self.complete;
        self.complete = false;
        previous
    }

    pub(crate) fn finish_operation(&mut self, previous_complete: bool) {
        self.complete = previous_complete;
    }

    pub fn from_plan(plan: &Value, schema: &ContractSchema) -> Result<Self> {
        Ok(Self {
            schema: schema.clone(),
            run_id: string(plan, "run_id")?.to_owned(),
            episode_id: string(plan, "episode_id")?.to_owned(),
            attempt_id: u64_field(plan, "attempt_id")?,
            task_id: plan
                .pointer("/task/task_id")
                .and_then(Value::as_str)
                .ok_or_else(|| ControlError::new("INVALID_TASK_ID"))?
                .to_owned(),
            events: Vec::new(),
            next_sequence: 0,
            sealed: false,
            complete: true,
            spool: None,
        })
    }

    pub fn with_spool(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
    ) -> Result<Self> {
        let mut writer = Self::from_plan(plan, schema)?;
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let (events, next) = spool.recover()?;
        if next != 0 {
            return Err(ControlError::new("ATTEMPT_ALREADY_STARTED"));
        }
        writer.events = events;
        writer.spool = Some(spool);
        Ok(writer)
    }

    pub fn record(&mut self, kind: &str, payload: Value, now_ms: u64) -> Result<String> {
        let result = self.try_record(kind, payload, now_ms);
        if result.is_err() {
            self.complete = false;
        }
        result
    }

    pub fn prepare_result(&self, result: &Value) -> Result<()> {
        if let Some(spool) = &self.spool {
            spool.prepare_result(result, self.complete)?;
        }
        Ok(())
    }

    /// Finish a prepared completion transaction without rerunning any component.
    pub fn recover_completed(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
        files: &mut dyn FileStore,
    ) -> Result<Option<Value>> {
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let Some(prepared) = spool.prepared_result()? else {
            return Ok(None);
        };
        let mut result = prepared["result"].clone();
        for field in ["run_id", "episode_id", "attempt_id"] {
            if result[field] != plan[field] {
                return Err(ControlError::new("PREPARED_RESULT_IDENTITY_MISMATCH"));
            }
        }
        let finished = u64_field(&result, "finished_at_ms")?;
        let mut writer = Self::recover_partial(plan, schema, root)?;
        let mut terminal = serde_json::json!({"execution_status":result["execution_status"],"usage":result["usage"]});
        if let Some(error) = result.get("error") {
            terminal["error"] = error.clone();
        }
        let terminals: Vec<_> = writer
            .events
            .iter()
            .filter(|e| e["kind"] == "terminal")
            .collect();
        if terminals.is_empty() {
            writer.record("terminal", terminal, finished)?;
        } else if terminals.len() != 1
            || writer.events.last().unwrap()["kind"] != "terminal"
            || !uenv_contracts::same_json(&terminals[0]["payload"], &terminal)?
        {
            return Err(ControlError::new("PREPARED_TERMINAL_MISMATCH"));
        }
        writer.complete = prepared["trajectory_status"] == "final_complete"
            && writer
                .events
                .iter()
                .enumerate()
                .all(|(i, e)| e["sequence"].as_u64() == Some(i as u64));
        result["trajectory_ref"] = writer.seal(finished, files)?;
        schema.validate("EpisodeResult", &result)?;
        uenv_common::validation::validate_result_for_plan(&result, plan, schema)?;
        Ok(Some(result))
    }

    pub fn persist_usage(&self, usage: &Usage) -> Result<()> {
        if let Some(spool) = &self.spool {
            spool.reserve_usage(&usage.to_value())?;
        }
        Ok(())
    }

    /// Recover evidence only. The same attempt is never restarted or scored
    /// after a process crash because in-flight effects may be unknown.
    pub fn recover_partial(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
    ) -> Result<Self> {
        let mut writer = Self::from_plan(plan, schema)?;
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let (events, next) = spool.recover()?;
        for event in &events {
            schema.validate("TrajectoryEvent", event)?;
        }
        writer.events = events;
        writer.next_sequence = next;
        writer.complete = false;
        writer.spool = Some(spool);
        Ok(writer)
    }

    fn try_record(&mut self, kind: &str, payload: Value, now_ms: u64) -> Result<String> {
        if self.sealed {
            return Err(ControlError::new("TRAJECTORY_ALREADY_SEALED"));
        }
        let sequence = self.next_sequence;
        self.next_sequence = self
            .next_sequence
            .checked_add(1)
            .ok_or_else(|| ControlError::new("TRAJECTORY_SEQUENCE_OVERFLOW"))?;
        if let Some(spool) = &mut self.spool {
            spool.reserve(sequence)?;
        }
        let payload_type = match kind {
            "state" => "StateEvent",
            "observation" => "Observation",
            "generation" => "GenerationEvent",
            "tool_call" => "ToolCall",
            "tool_result" => "ToolResult",
            "score" => "ScoreResult",
            "error" => "ErrorRecord",
            "terminal" => "TerminalEvent",
            _ => return Err(ControlError::new("UNKNOWN_TRAJECTORY_EVENT_KIND")),
        };
        self.schema.validate_shape(payload_type, &payload)?;
        let event_id = format!("{}:{}:{}", self.episode_id, self.attempt_id, sequence);
        let event = json!({
            "schema_version": "vnext.3",
            "event_id": event_id,
            "run_id": self.run_id,
            "episode_id": self.episode_id,
            "attempt_id": self.attempt_id,
            "task_id": self.task_id,
            "sequence": sequence,
            "occurred_at_ms": now_ms,
            "kind": kind,
            "payload": payload,
        });
        self.schema.validate_shape("TrajectoryEvent", &event)?;
        if contains_field(&event["payload"], "private_data") {
            return Err(ControlError::new("PRIVATE_DATA_IN_TRAJECTORY"));
        }
        if canonical_bytes(&event)?.len() + 1 > TRAJECTORY_SEGMENT_MAX_BYTES {
            return Err(ControlError::new("TRAJECTORY_EVENT_TOO_LARGE"));
        }
        if let Some(spool) = &mut self.spool {
            spool.append(&event)?;
        }
        self.events.push(event);
        Ok(event_id)
    }

    fn write_segments(&self, artifacts: &mut dyn FileStore) -> Result<Vec<Value>> {
        encode_jsonl_segments(&self.events, TRAJECTORY_SEGMENT_MAX_BYTES)?
            .iter()
            .map(|segment| artifacts.put_bytes(segment, "application/x-ndjson"))
            .collect()
    }

    fn write_manifest(
        &self,
        trajectory_status: &str,
        now_ms: u64,
        artifacts: &mut dyn FileStore,
    ) -> Result<Value> {
        let segments = self.write_segments(artifacts)?;
        let manifest = json!({
            "schema_version": "vnext.3",
            "run_id": self.run_id,
            "episode_id": self.episode_id,
            "attempt_id": self.attempt_id,
            "task_id": self.task_id,
            "event_segments": segments,
            "event_count": self.events.len(),
            "trajectory_status": trajectory_status,
            "created_at_ms": now_ms,
        });
        self.schema
            .validate_shape("TrajectoryManifest", &manifest)?;
        artifacts.put_json(&manifest)
    }

    pub fn checkpoint(&mut self, now_ms: u64, artifacts: &mut dyn FileStore) -> Result<Value> {
        let result = self.write_manifest("scoring_checkpoint", now_ms, artifacts);
        if result.is_err() {
            self.complete = false;
        }
        result
    }

    pub fn seal(&mut self, now_ms: u64, artifacts: &mut dyn FileStore) -> Result<Value> {
        let trajectory_status = if self.complete {
            "final_complete"
        } else {
            "final_partial"
        };
        let manifest = self.write_manifest(trajectory_status, now_ms, artifacts)?;
        self.sealed = true;
        Ok(manifest)
    }

    pub fn events(&self) -> &[Value] {
        &self.events
    }
}

fn encode_jsonl_segments(events: &[Value], max_bytes: usize) -> Result<Vec<Vec<u8>>> {
    if max_bytes == 0 {
        return Err(ControlError::new("INVALID_TRAJECTORY_SEGMENT_SIZE"));
    }

    let mut segments = Vec::new();
    let mut current = Vec::new();
    for event in events {
        let mut line = canonical_bytes(event)?;
        line.push(b'\n');
        if line.len() > max_bytes {
            return Err(ControlError::new("TRAJECTORY_EVENT_TOO_LARGE"));
        }
        if !current.is_empty() && current.len() + line.len() > max_bytes {
            segments.push(std::mem::take(&mut current));
        }
        current.extend(line);
    }
    if !current.is_empty() || segments.is_empty() {
        segments.push(current);
    }
    Ok(segments)
}

fn contains_field(value: &Value, field: &str) -> bool {
    match value {
        Value::Object(object) => {
            object.contains_key(field) || object.values().any(|value| contains_field(value, field))
        }
        Value::Array(values) => values.iter().any(|value| contains_field(value, field)),
        _ => false,
    }
}

pub struct AgentRuntime<'a> {
    pub schema: &'a ContractSchema,
    pub clock: &'a dyn Clock,
    pub cancellation: &'a dyn Cancellation,
    pub tool_host: &'a mut dyn ToolHost,
    pub model_provider: &'a mut dyn ModelProvider,
    pub budget: &'a mut BudgetEnforcer,
    pub trajectory: &'a mut TrajectoryWriter,
    public_inputs: BTreeSet<Vec<u8>>,
    model: Value,
    training: Option<Value>,
    tools: Vec<Value>,
    seed: u64,
    current_observation: Value,
    budget_denied: bool,
    last_generation_limited: bool,
    episode_id: String,
    attempt_id: u64,
    generation_ids: BTreeSet<String>,
    generated_calls: BTreeMap<String, Value>,
    fixed_parameter_version: Option<Value>,
    tool_call_ids: BTreeSet<String>,
    next_generation_index: u64,
    pending_tool: Option<(Value, bool, u64)>,
}

impl<'a> AgentRuntime<'a> {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        plan: &Value,
        schema: &'a ContractSchema,
        clock: &'a dyn Clock,
        cancellation: &'a dyn Cancellation,
        tool_host: &'a mut dyn ToolHost,
        model_provider: &'a mut dyn ModelProvider,
        budget: &'a mut BudgetEnforcer,
        trajectory: &'a mut TrajectoryWriter,
        initial_observation: &Value,
    ) -> Result<Self> {
        schema.validate_shape("Observation", initial_observation)?;
        let mut public_inputs = BTreeSet::new();
        uenv_common::references::collect_references(&plan["task"]["input"], &mut public_inputs);
        // Supervisor validated reset output before admitting it to the Agent.
        public_inputs.extend(uenv_common::trajectory::event_references(
            "observation",
            initial_observation,
        ));
        Ok(Self {
            schema,
            clock,
            cancellation,
            tool_host,
            model_provider,
            budget,
            trajectory,
            public_inputs,
            model: plan
                .get("model")
                .cloned()
                .ok_or_else(|| ControlError::new("MISSING_MODEL"))?,
            training: plan.get("training").cloned(),
            tools: array(plan, "tools")?.clone(),
            seed: u64_field(plan, "seed")?,
            current_observation: initial_observation.clone(),
            budget_denied: false,
            last_generation_limited: false,
            episode_id: string(plan, "episode_id")?.to_owned(),
            attempt_id: u64_field(plan, "attempt_id")?,
            generation_ids: BTreeSet::new(),
            generated_calls: BTreeMap::new(),
            fixed_parameter_version: None,
            tool_call_ids: BTreeSet::new(),
            next_generation_index: 0,
            pending_tool: None,
        })
    }

    pub fn generate(&mut self, messages: &Value) -> Result<Value> {
        let result = self.generate_inner(messages);
        self.record_budget_denial(result)
    }

    fn validate_event_files(&self, kind: &str, payload: &Value) -> Result<()> {
        for encoded in uenv_common::trajectory::event_references(kind, payload) {
            let reference: Value = serde_json::from_slice(&encoded)
                .map_err(|_| ControlError::new("INVALID_ARTIFACT_REFERENCE"))?;
            if !self.public_inputs.contains(&encoded)
                && !self.tool_host.can_read_artifact(&reference)?
            {
                return Err(ControlError::new("OUTPUT_ARTIFACT_ACCESS_DENIED"));
            }
        }
        Ok(())
    }

    fn generate_inner(&mut self, messages: &Value) -> Result<Value> {
        self.require_no_pending_tool()?;
        self.check_interaction_open()?;
        let messages = prepare_model_messages(messages, self.schema)
            .map_err(|error| error.in_phase("model"))?;
        self.validate_event_files("generation", &json!({"messages":messages}))
            .map_err(|error| error.in_phase("model"))?;
        let mut model = object(&self.model, "ModelSpec")?.clone();
        let generation = model
            .get_mut("generation")
            .and_then(Value::as_object_mut)
            .ok_or_else(|| ControlError::new("INVALID_MODEL_GENERATION"))?;
        let configured = generation
            .get("max_output_tokens")
            .and_then(Value::as_u64)
            .ok_or_else(|| ControlError::new("INVALID_MAX_OUTPUT_TOKENS"))?;
        let remaining_timeout_ms = self
            .budget
            .remaining_interaction_ms(self.clock)
            .map_err(|error| error.in_phase("model"))?;
        let remaining_tokens = self
            .budget
            .begin_model(self.clock, configured)
            .map_err(|error| error.in_phase("model"))?;
        let generation_id = format!(
            "{}:{}:generation:{}",
            self.episode_id, self.attempt_id, self.next_generation_index
        );
        self.next_generation_index = self
            .next_generation_index
            .checked_add(1)
            .ok_or_else(|| ControlError::new("GENERATION_INDEX_OVERFLOW").in_phase("model"))?;
        generation.insert(
            "max_output_tokens".to_owned(),
            json!(configured.min(remaining_tokens)),
        );
        let mut command = json!({
            "generation_id": generation_id,
            "model": model,
            "messages": messages,
            "tools": self.tools,
            "seed": self.seed,
            "remaining_timeout_ms": remaining_timeout_ms,
        });
        if let Some(training) = &self.training {
            command
                .as_object_mut()
                .unwrap()
                .insert("training".to_owned(), training.clone());
        }
        let trace_was_complete = self.trajectory.complete;
        self.trajectory.complete = false; // Execution may happen before a valid event returns.
        // Retain this reservation in memory and on disk if the response is lost
        // or invalid: the remote model may already have consumed these tokens.
        self.trajectory.persist_usage(&self.budget.usage())?;
        let event = self.model_provider.generate(&command).map_err(|error| {
            error
                .in_phase("model")
                .with_operation(generation_id.clone())
        })?;
        self.schema
            .validate_shape("GenerationEvent", &event)
            .map_err(|error| {
                error
                    .in_phase("model")
                    .with_operation(generation_id.clone())
            })?;
        if event.get("generation_id").and_then(Value::as_str) != Some(generation_id.as_str()) {
            return Err(ControlError::new("MODEL_GENERATION_ID_MISMATCH")
                .in_phase("model")
                .with_operation(generation_id));
        }
        if event.get("messages") != Some(&Value::Array(messages.clone())) {
            return Err(ControlError::new("MODEL_MESSAGES_MISMATCH")
                .in_phase("model")
                .with_operation(generation_id));
        }
        for field in ["model_id", "source"] {
            if event.get(field) != self.model.get(field) {
                return Err(ControlError::new("MODEL_IDENTITY_MISMATCH")
                    .in_phase("model")
                    .with_operation(generation_id));
            }
        }
        let output_tokens = self.validate_generation_trace(&event).map_err(|error| {
            error
                .in_phase("model")
                .with_operation(generation_id.clone())
        })?;
        self.validate_event_files("generation", &event)
            .map_err(|error| {
                error
                    .in_phase("model")
                    .with_operation(generation_id.clone())
            })?;
        if !self.generation_ids.insert(generation_id.clone()) {
            return Err(ControlError::new("DUPLICATE_GENERATION_ID")
                .in_phase("model")
                .with_operation(generation_id));
        }
        self.budget
            .finish_model(remaining_tokens, output_tokens)
            .map_err(|error| {
                error
                    .in_phase("model")
                    .with_operation(generation_id.clone())
            })?;
        if output_tokens > configured.min(remaining_tokens) {
            return Err(ControlError::new("MODEL_OUTPUT_LIMIT_EXCEEDED")
                .in_phase("model")
                .with_operation(generation_id));
        }
        self.trajectory
            .record("generation", event.clone(), self.clock.unix_time_ms())
            .map_err(|error| error.in_phase("persist").with_operation(generation_id))?;
        self.trajectory.persist_usage(&self.budget.usage())?;
        self.trajectory.complete = trace_was_complete;
        for call in optional_array(&event, "tool_calls")?.into_iter().flatten() {
            self.generated_calls
                .insert(string(call, "tool_call_id")?.to_owned(), call.clone());
        }
        if self
            .training
            .as_ref()
            .is_some_and(|v| v["version_policy"] == "fixed_episode")
        {
            self.fixed_parameter_version = event.get("parameter_version").cloned();
        }
        self.check_active()?;
        self.last_generation_limited = event["finish_reason"] == "length";
        Ok(event)
    }

    fn validate_generation_trace(&self, event: &Value) -> Result<u64> {
        if let Some(training) = &self.training {
            let policy = string(event, "policy_version")?;
            if policy.is_empty() {
                return Err(ControlError::new("MODEL_POLICY_VERSION_MISSING"));
            }
            match string(training, "version_policy")? {
                "fixed_episode" => {
                    if policy != string(training, "requested_policy_version")?
                        || self
                            .fixed_parameter_version
                            .as_ref()
                            .is_some_and(|v| event.get("parameter_version") != Some(v))
                    {
                        return Err(ControlError::new("MODEL_POLICY_VERSION_MISMATCH"));
                    }
                    u64_field(event, "parameter_version")?;
                }
                "per_generation" => {
                    u64_field(event, "parameter_version")?;
                }
                _ => return Err(ControlError::new("INVALID_VERSION_POLICY")),
            }
        }
        for part in array(event, "response")? {
            self.schema.validate_shape("ContentPart", part)?;
        }
        let finish_reason = string(event, "finish_reason")?;
        if !self.schema.definition("GenerationEvent")?["properties"]["finish_reason"]["enum"]
            .as_array()
            .is_some_and(|values| values.iter().any(|v| v == finish_reason))
        {
            return Err(ControlError::new("INVALID_FINISH_REASON"));
        }
        // Proposed calls are not executed here. The same bindings are checked
        // again when Agent requests the side effect through call_tool.
        let proposed = optional_array(event, "tool_calls")?;
        let requests_tools =
            event.get("finish_reason").and_then(Value::as_str) == Some("tool_calls");
        if requests_tools != proposed.is_some() || proposed.is_some_and(Vec::is_empty) {
            return Err(ControlError::new("MODEL_TOOL_CALLS_MISMATCH"));
        }
        let mut proposed_ids = BTreeSet::new();
        for call in proposed.into_iter().flatten() {
            self.schema.validate_shape("ToolCall", call)?;
            let id = string(call, "tool_call_id")?;
            if !proposed_ids.insert(id)
                || self.generated_calls.contains_key(id)
                || self.tool_call_ids.contains(id)
            {
                return Err(ControlError::new("DUPLICATE_TOOL_CALL_ID"));
            }
            if call.get("generation_id") != event.get("generation_id") {
                return Err(ControlError::new("MODEL_TOOL_GENERATION_MISMATCH"));
            }
            let binding = self
                .tools
                .iter()
                .find(|binding| binding.get("name") == call.get("name"))
                .ok_or_else(|| ControlError::new("TOOL_NOT_SELECTED"))?;
            if call.get("implementation") != binding.get("implementation") {
                return Err(ControlError::new("TOOL_CALL_BINDING_MISMATCH"));
            }
            if u64_field(call, "timeout_ms")? == 0 {
                return Err(ControlError::new("INVALID_TOOL_TIMEOUT"));
            }
        }
        let output_token_count = u64_field(event, "output_token_count")?;
        let output_token_ids = optional_array(event, "output_token_ids")?;
        if output_token_ids.is_some_and(|values| values.len() as u64 != output_token_count) {
            return Err(ControlError::new("OUTPUT_TOKEN_COUNT_MISMATCH"));
        }
        let output_logprobs = optional_array(event, "output_logprobs")?;
        if output_logprobs
            .is_some_and(|values| Some(values.len()) != output_token_ids.map(Vec::len))
        {
            return Err(ControlError::new("OUTPUT_LOGPROBS_LENGTH_MISMATCH"));
        }
        let loss_mask = optional_array(event, "loss_mask")?;
        if loss_mask.is_some_and(|values| Some(values.len()) != output_token_ids.map(Vec::len)) {
            return Err(ControlError::new("LOSS_MASK_LENGTH_MISMATCH"));
        }
        for field in ["input_token_ids", "output_token_ids"] {
            if optional_array(event, field)?
                .is_some_and(|values| values.iter().any(|v| v.as_u64().is_none()))
            {
                return Err(ControlError::new("INVALID_TOKEN_ID"));
            }
        }
        if output_logprobs.is_some_and(|values| {
            values
                .iter()
                .any(|v| !v.as_f64().is_some_and(f64::is_finite))
        }) {
            return Err(ControlError::new("INVALID_OUTPUT_LOGPROB"));
        }
        if loss_mask.is_some_and(|values| values.iter().any(|v| !matches!(v.as_u64(), Some(0 | 1))))
        {
            return Err(ControlError::new("INVALID_LOSS_MASK"));
        }

        let token_trace_required = self
            .training
            .as_ref()
            .and_then(|training| training.get("require_token_trace"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if token_trace_required {
            for field in [
                "policy_version",
                "parameter_version",
                "tokenizer",
                "input_token_ids",
                "output_token_ids",
                "output_logprobs",
                "loss_mask",
            ] {
                if event.get(field).is_none() {
                    return Err(ControlError::new(format!(
                        "TRAINING_TOKEN_TRACE_REQUIRED:{field}"
                    )));
                }
            }
        }
        Ok(output_token_count)
    }

    /// Synchronous host entry uses the same admission/completion transaction.
    pub fn step(&mut self, call: &Value) -> Result<Value> {
        let admitted = self.begin_step(call)?;
        if let Some(result) = admitted.get("result") {
            return Ok(result.clone());
        }
        let effective = &admitted["call"];
        let binding = self
            .tools
            .iter()
            .find(|b| b["name"] == effective["name"])
            .cloned()
            .ok_or_else(|| ControlError::new("TOOL_NOT_SELECTED"))?;
        let reply = self.tool_host.call_tool(&binding, effective);
        self.finish_step_reply(reply)
    }

    /// Admit once in Worker; the sandbox then executes the selected tool locally.
    pub fn begin_step(&mut self, call: &Value) -> Result<Value> {
        let result = self.begin_step_inner(call);
        self.record_budget_denial(result)
    }

    pub fn require_no_pending_tool(&self) -> Result<()> {
        if self.pending_tool.is_some() {
            return Err(ControlError::new("TOOL_CALL_IN_PROGRESS").in_phase("tool"));
        }
        Ok(())
    }

    fn begin_step_inner(&mut self, call: &Value) -> Result<Value> {
        self.require_no_pending_tool()?;
        self.check_interaction_open()?;
        self.schema
            .validate_shape("ToolCall", call)
            .map_err(|error| error.in_phase("tool"))?;
        let tool_call_id = string(call, "tool_call_id")?.to_owned();
        let generation_id = string(call, "generation_id")?;
        if !self.generation_ids.contains(generation_id) {
            return Err(ControlError::new("UNKNOWN_TOOL_CALL_GENERATION_ID")
                .in_phase("tool")
                .with_operation(tool_call_id));
        }
        if self.tool_call_ids.contains(&tool_call_id) {
            return Err(ControlError::new("DUPLICATE_TOOL_CALL_ID")
                .in_phase("tool")
                .with_operation(tool_call_id));
        }
        let generated = self
            .generated_calls
            .get(&tool_call_id)
            .ok_or_else(|| ControlError::new("TOOL_CALL_NOT_GENERATED").in_phase("tool"))?;
        for field in ["generation_id", "name", "implementation", "arguments"] {
            if call.get(field) != generated.get(field) {
                return Err(ControlError::new("TOOL_CALL_CHANGED").in_phase("tool"));
            }
        }
        let name = string(call, "name")?;
        let binding = self
            .tools
            .iter()
            .find(|binding| binding.get("name").and_then(Value::as_str) == Some(name))
            .ok_or_else(|| {
                ControlError::new("TOOL_NOT_SELECTED")
                    .in_phase("tool")
                    .with_operation(tool_call_id.clone())
            })?;
        if call.get("implementation") != binding.get("implementation") {
            return Err(ControlError::new("TOOL_CALL_BINDING_MISMATCH")
                .in_phase("tool")
                .with_operation(tool_call_id));
        }
        let configured_timeout = binding
            .pointer("/config/data/timeout_ms")
            .and_then(Value::as_u64)
            .unwrap_or(u64::MAX);
        let requested_timeout = u64_field(call, "timeout_ms")?;
        if requested_timeout > u64_field(generated, "timeout_ms")? {
            return Err(ControlError::new("TOOL_CALL_TIMEOUT_INCREASED").in_phase("tool"));
        }
        if requested_timeout == 0 || configured_timeout == 0 {
            return Err(ControlError::new("INVALID_TOOL_TIMEOUT")
                .in_phase("tool")
                .with_operation(tool_call_id));
        }
        let remaining_timeout_ms = self
            .budget
            .remaining_interaction_ms(self.clock)
            .map_err(|error| error.in_phase("tool").with_operation(tool_call_id.clone()))?;
        let mut effective_call = object(call, "ToolCall")?.clone();
        effective_call.insert(
            "timeout_ms".to_owned(),
            json!(
                requested_timeout
                    .min(configured_timeout)
                    .min(remaining_timeout_ms)
                    .max(1)
            ),
        );
        let mut effective_call = Value::Object(effective_call);
        // Validation is also a cross-process operation: it must use the Worker
        // deadline, not an unbounded timeout requested by the Agent.
        let argument_error = match self.tool_host.validate_call(binding, &effective_call) {
            Ok(()) => None,
            Err(error) if error.code == "INVALID_TOOL_ARGUMENTS" => Some(error),
            Err(error) => return Err(error),
        };
        let remaining_after_validation = self.budget.remaining_interaction_ms(self.clock)?;
        effective_call["timeout_ms"] =
            json!(u64_field(&effective_call, "timeout_ms")?.min(remaining_after_validation));
        self.budget
            .begin_tool(self.clock)
            .map_err(|error| error.in_phase("tool").with_operation(tool_call_id.clone()))?;
        self.trajectory.persist_usage(&self.budget.usage())?;
        self.tool_call_ids.insert(tool_call_id.clone());
        self.trajectory
            .record(
                "tool_call",
                effective_call.clone(),
                self.clock.unix_time_ms(),
            )
            .map_err(|error| {
                error
                    .in_phase("persist")
                    .with_operation(tool_call_id.clone())
            })?;
        let trace_was_complete = self.trajectory.complete;
        // Once execution starts, an invalid/missing reply leaves an uncertain
        // operation. A synthetic error record cannot make that trace complete.
        self.trajectory.complete = false;
        let deadline = self
            .clock
            .monotonic_ms()
            .saturating_add(u64_field(&effective_call, "timeout_ms")?);
        self.pending_tool = Some((effective_call.clone(), trace_was_complete, deadline));
        if let Some(error) = argument_error {
            let mut result = failed_tool_result(&effective_call, &error);
            result["observation"]["content"] = json!([{"kind":"text","text":"Invalid tool arguments. Follow the selected tool parameter schema."}]);
            return self
                .finish_step_reply(Ok(result))
                .map(|result| json!({"result":result}));
        }
        Ok(json!({"call":effective_call}))
    }

    pub fn complete_step(&mut self, result: &Value) -> Result<Value> {
        self.finish_step_reply(Ok(result.clone()))
    }

    fn finish_step_reply(&mut self, reply: Result<Value>) -> Result<Value> {
        let (effective_call, trace_was_complete, deadline) = self
            .pending_tool
            .take()
            .ok_or_else(|| ControlError::new("TOOL_CALL_NOT_ADMITTED").in_phase("tool"))?;
        let tool_call_id = string(&effective_call, "tool_call_id")?.to_owned();
        let reply = if self.clock.monotonic_ms() >= deadline {
            Err(ControlError::new("TOOL_TIMEOUT"))
        } else {
            reply
        };
        let result = match reply {
            Ok(result) => result,
            Err(failure) => {
                let failure = failure
                    .in_phase("tool")
                    .with_operation(tool_call_id.clone());
                let result = failed_tool_result(&effective_call, &failure);
                self.trajectory
                    .record("tool_result", result, self.clock.unix_time_ms())
                    .map_err(|error| {
                        error
                            .in_phase("persist")
                            .with_operation(tool_call_id.clone())
                    })?;
                return Err(failure);
            }
        };
        if let Err(failure) = self.schema.validate_shape("ToolResult", &result) {
            let failure = failure
                .in_phase("tool")
                .with_operation(tool_call_id.clone());
            let recorded = failed_tool_result(&effective_call, &failure);
            self.trajectory
                .record("tool_result", recorded, self.clock.unix_time_ms())
                .map_err(|error| {
                    error
                        .in_phase("persist")
                        .with_operation(tool_call_id.clone())
                })?;
            return Err(failure);
        }
        if result.get("tool_call_id") != effective_call.get("tool_call_id") {
            let failure = ControlError::new("TOOL_RESULT_ID_MISMATCH")
                .in_phase("tool")
                .with_operation(tool_call_id.clone());
            let recorded = failed_tool_result(&effective_call, &failure);
            self.trajectory
                .record("tool_result", recorded, self.clock.unix_time_ms())
                .map_err(|error| {
                    error
                        .in_phase("persist")
                        .with_operation(tool_call_id.clone())
                })?;
            return Err(failure);
        }
        self.validate_event_files("tool_result", &result)
            .map_err(|error| error.in_phase("tool").with_operation(tool_call_id.clone()))?;
        if result["status"] != "cancelled" {
            self.current_observation = result["observation"].clone();
        }
        self.trajectory
            .record("tool_result", result.clone(), self.clock.unix_time_ms())
            .map_err(|error| error.in_phase("persist").with_operation(tool_call_id))?;
        self.trajectory.complete = trace_was_complete;
        self.check_active()?;
        Ok(result)
    }

    pub fn usage(&self) -> Usage {
        self.budget.usage()
    }

    pub fn seed(&self) -> u64 {
        self.seed
    }

    /// IPC wait loops must observe cancellation even when the Agent is idle.
    pub fn check_rpc_active(&self) -> Result<()> {
        if self
            .pending_tool
            .as_ref()
            .is_some_and(|(_, _, deadline)| self.clock.monotonic_ms() >= *deadline)
        {
            return Err(ControlError::new("TOOL_TIMEOUT").in_phase("tool"));
        }
        self.check_active()?;
        self.budget.remaining_interaction_ms(self.clock)?;
        Ok(())
    }

    /// Current reset/step result; the SDK exposes the same observation.
    pub fn observation(&self) -> &Value {
        &self.current_observation
    }

    fn record_budget_denial(&mut self, result: Result<Value>) -> Result<Value> {
        if let Err(error) = &result
            && matches!(
                error.code.as_str(),
                "GENERATION_LIMIT"
                    | "OUTPUT_TOKEN_LIMIT"
                    | "TOOL_CALL_LIMIT"
                    | "FINALIZE_RESERVE_REACHED"
            )
        {
            self.budget_denied = true;
        }
        result
    }

    /// Derived from Worker-observed facts, never supplied by Agent.
    pub fn termination_reason(&self) -> &'static str {
        if self.current_observation["terminated"] == true {
            "environment_terminal"
        } else if self.current_observation["episode_truncated"] == true {
            "environment_truncated"
        } else if self.budget_denied
            || self.last_generation_limited
            || self.budget.remaining_interaction_ms(self.clock).is_err()
        {
            "budget_exhausted"
        } else {
            "final_answer"
        }
    }

    fn check_interaction_open(&self) -> Result<()> {
        self.check_active()?;
        if self
            .current_observation
            .get("terminated")
            .and_then(Value::as_bool)
            == Some(true)
            || self
                .current_observation
                .get("episode_truncated")
                .and_then(Value::as_bool)
                == Some(true)
        {
            return Err(ControlError::new("ENVIRONMENT_ALREADY_FINISHED").in_phase("environment"));
        }
        Ok(())
    }

    fn check_active(&self) -> Result<()> {
        if self.cancellation.is_cancelled() {
            return Err(ControlError::new("EPISODE_CANCELLED"));
        }
        Ok(())
    }
}

/// The canonical model-input conversion is shared by every Agent. Observations
/// keep their typed parts; GenerationEvent.messages records this actual text view.
fn prepare_model_messages(messages: &Value, schema: &ContractSchema) -> Result<Vec<Value>> {
    let mut messages = messages
        .as_array()
        .ok_or_else(|| ControlError::new("MESSAGES_MUST_BE_ARRAY"))?
        .clone();
    for message in &mut messages {
        schema.validate_shape("Message", message)?;
        let content = message
            .get_mut("content")
            .and_then(Value::as_array_mut)
            .ok_or_else(|| ControlError::new("INVALID_MESSAGE_CONTENT"))?;
        for part in content {
            schema.validate_shape("ContentPart", part)?;
            if part["kind"] == "structured" {
                // Package schema validation happens at the managed host/RPC edge.
                // No guessing that a text response is a typed model on the way back.
                let text = String::from_utf8(canonical_bytes(&part["structured"]["data"])?)
                    .map_err(|_| ControlError::new("STRUCTURED_CONTENT_SERIALIZATION_FAILED"))?;
                *part = json!({"kind": "text", "text": text});
            }
        }
    }
    Ok(messages)
}

fn failed_tool_result(call: &Value, failure: &ControlError) -> Value {
    let status = if failure.code.contains("TIMEOUT") {
        "timeout"
    } else if failure.code.contains("CANCELLED") {
        "cancelled"
    } else {
        "error"
    };
    json!({
        "tool_call_id": call["tool_call_id"],
        "status": status,
        "observation": {"content": [], "terminated": false, "episode_truncated": false},
        "output_truncated": false,
        "error": {
            "code": failure.code,
            "phase": "tool",
            "message": failure.code,
            "retryable": failure.retryable,
            "operation_id": call["tool_call_id"],
        }
    })
}

fn optional_array<'a>(value: &'a Value, field: &str) -> Result<Option<&'a Vec<Value>>> {
    match value.get(field) {
        None => Ok(None),
        Some(value) => value
            .as_array()
            .map(Some)
            .ok_or_else(|| ControlError::new(format!("INVALID_FIELD:{field}"))),
    }
}

pub fn ensure_plan_backend_started(
    plan: &Value,
    backend: &mut dyn Backend,
    remaining_timeout_ms: u64,
) -> Result<Value> {
    backend.open(
        plan.get("backend")
            .ok_or_else(|| ControlError::new("MISSING_BACKEND"))?,
        plan.get("runtime"),
        bool_field(plan, "internet_access")?,
        remaining_timeout_ms,
    )
}

#[cfg(test)]
mod trajectory_segment_tests {
    use super::*;

    #[test]
    fn splits_jsonl_only_between_complete_events() {
        let events = vec![json!({"i": 0}), json!({"i": 1}), json!({"i": 2})];
        let one_line_bytes = canonical_bytes(&events[0]).unwrap().len() + 1;
        let segments = encode_jsonl_segments(&events, one_line_bytes * 2).unwrap();

        assert_eq!(segments.len(), 2);
        let decoded: Vec<Value> = segments
            .iter()
            .flat_map(|segment| segment.split(|byte| *byte == b'\n'))
            .filter(|line| !line.is_empty())
            .map(|line| serde_json::from_slice(line).unwrap())
            .collect();
        assert_eq!(decoded, events);
    }

    #[test]
    fn rejects_an_event_larger_than_the_segment_limit() {
        let error = encode_jsonl_segments(&[json!({"payload": "too-large"})], 4).unwrap_err();
        assert_eq!(error.code, "TRAJECTORY_EVENT_TOO_LARGE");
    }

    #[test]
    fn any_record_failure_makes_the_final_manifest_partial() {
        let schema = ContractSchema::bundled();
        let plan = json!({
            "run_id": "run-1",
            "episode_id": "episode-1",
            "attempt_id": 1,
            "task": {"task_id": "task-1"}
        });
        let mut writer = TrajectoryWriter::from_plan(&plan, &schema).unwrap();
        assert_eq!(
            writer.record("unknown", json!({}), 1).unwrap_err().code,
            "UNKNOWN_TRAJECTORY_EVENT_KIND"
        );
        let mut artifacts = uenv_common::test_support::MemoryFileStore::default();
        let reference = writer.seal(2, &mut artifacts).unwrap();
        let manifest: Value = serde_json::from_slice(&artifacts.read(&reference).unwrap()).unwrap();
        assert_eq!(manifest["trajectory_status"], "final_partial");
    }
}
