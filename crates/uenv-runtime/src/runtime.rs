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
use uenv_contracts::ContractSchema;
use uenv_contracts::array;
use uenv_contracts::bool_field;
use uenv_contracts::canonical_bytes;
use uenv_contracts::object;
use uenv_contracts::string;
use uenv_contracts::u64_field;

// Compatibility for existing runtime::TrajectoryWriter imports.
pub use crate::trajectory_writer::TrajectoryWriter;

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

    fn reject_unstarted_model(&mut self, reserved: u64) -> Result<()> {
        let output_token_count = self
            .usage
            .output_token_count
            .checked_sub(reserved)
            .ok_or_else(|| ControlError::new("INVALID_TOKEN_RESERVATION"))?;
        let generation_count = self
            .usage
            .generation_count
            .checked_sub(1)
            .ok_or_else(|| ControlError::new("INVALID_GENERATION_RESERVATION"))?;
        self.usage.output_token_count = output_token_count;
        self.usage.generation_count = generation_count;
        Ok(())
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

    /// Merge a checkpoint boundary with prior consumed usage. A lost model
    /// response may leave a newer durable reservation than the safe boundary;
    /// neither Worker restart nor cross-Worker resume may erase that charge.
    pub fn restore_usage(&mut self, usage: &Value) -> Result<()> {
        let restored = Usage::from_value(usage)?;
        self.usage.generation_count = self.usage.generation_count.max(restored.generation_count);
        self.usage.tool_call_count = self.usage.tool_call_count.max(restored.tool_call_count);
        self.usage.output_token_count = self
            .usage
            .output_token_count
            .max(restored.output_token_count);
        self.validate_usage()
    }
}

/// Checkpoint wiring owned by one attempt. The ledger and sink are supplied
/// by the Worker; the Runtime only sequences operations and safe boundaries.
pub struct CheckpointContext {
    pub ledger: Box<dyn crate::ports::OperationLedger>,
    pub sink: Box<dyn crate::ports::CheckpointSink>,
    pub epoch: String,
    pub plan_digest: String,
    pub next_operation_seq: u64,
    pub last_manifest: Option<Value>,
}

pub struct AgentRuntime<'a> {
    pub schema: &'a ContractSchema,
    pub clock: &'a dyn Clock,
    pub cancellation: &'a dyn Cancellation,
    pub tool_host: &'a mut dyn ToolHost,
    pub model_provider: &'a mut dyn ModelProvider,
    pub budget: &'a mut BudgetEnforcer,
    pub trajectory: &'a mut TrajectoryWriter,
    checkpoint: Option<CheckpointContext>,
    checkpoint_backend: Option<&'a mut dyn Backend>,
    checkpoint_files: Option<&'a mut dyn uenv_common::ports::FileStore>,
    replay_until: u64,
    checkpoint_unsupported: Option<String>,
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
    tool_call_ids: BTreeSet<String>,
    next_generation_index: u64,
    pending_tool: Option<(Value, bool, u64, Option<String>, bool)>,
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
            checkpoint: None,
            checkpoint_backend: None,
            checkpoint_files: None,
            replay_until: 0,
            checkpoint_unsupported: None,
            budget_denied: false,
            last_generation_limited: false,
            episode_id: string(plan, "episode_id")?.to_owned(),
            attempt_id: u64_field(plan, "attempt_id")?,
            generation_ids: BTreeSet::new(),
            generated_calls: BTreeMap::new(),
            tool_call_ids: BTreeSet::new(),
            next_generation_index: 0,
            pending_tool: None,
        })
    }

    /// Enable durable checkpointing for this attempt. When `resume_state` is
    /// present the committed prefix is re-driven from the original observation.
    /// Its operations never execute twice; usage starts at the saved boundary.
    pub fn enable_checkpointing(
        &mut self,
        ledger: Box<dyn crate::ports::OperationLedger>,
        sink: Box<dyn crate::ports::CheckpointSink>,
        epoch: String,
        plan_digest: String,
        resume_state: Option<&Value>,
        backend: &'a mut dyn Backend,
        files: &'a mut dyn uenv_common::ports::FileStore,
    ) -> Result<()> {
        let next_operation_seq = 0;
        if let Some(state) = resume_state {
            // The agent re-drives the same deterministic operation script
            // from the start: operation sequence numbers and generation
            // indexes are allocated from zero again, and the ledger replays
            // the already-completed prefix instead of re-executing it. The
            // checkpoint's counters describe how much of the script was
            // committed; only usage (budget consumption) carries over.
            self.replay_until = crate::checkpoint::state_next_operation_seq(state)?;
            for reference in crate::checkpoint::replay_artifact_references(state)? {
                self.public_inputs.insert(canonical_bytes(&reference)?);
            }
            if state
                .get("next_generation_index")
                .and_then(Value::as_u64)
                .is_none()
            {
                return Err(ControlError::new(
                    crate::checkpoint::CHECKPOINT_STATE_INVALID,
                ));
            }
            self.budget.restore_usage(
                state.get("usage").ok_or_else(|| {
                    ControlError::new(crate::checkpoint::CHECKPOINT_STATE_INVALID)
                })?,
            )?;
        }
        self.checkpoint_backend = Some(backend);
        self.checkpoint_files = Some(files);
        self.checkpoint = Some(CheckpointContext {
            ledger,
            sink,
            epoch,
            plan_digest,
            next_operation_seq,
            last_manifest: None,
        });
        Ok(())
    }

    /// The most recent manifest committed by this attempt, if any.
    pub fn last_checkpoint_manifest(&self) -> Option<Value> {
        self.checkpoint
            .as_ref()
            .and_then(|ctx| ctx.last_manifest.clone())
    }

    /// Admit the next operation against the ledger. Returns the recorded
    /// result when this operation already completed in the ledger epoch.
    fn admit_operation(
        &mut self,
        kind: &str,
        digest_payload: &Value,
    ) -> Result<(Option<String>, Option<Value>)> {
        let Some(ctx) = self.checkpoint.as_mut() else {
            return Ok((None, None));
        };
        let seq = ctx.next_operation_seq;
        ctx.next_operation_seq = seq
            .checked_add(1)
            .ok_or_else(|| ControlError::new("OPERATION_SEQUENCE_OVERFLOW"))?;
        let operation_id = format!("{}:op:{}", self.episode_id, seq);
        let digest = crate::checkpoint::request_digest(kind, digest_payload)?;
        match ctx
            .ledger
            .admit(&operation_id, kind, &digest)
            .map_err(|error| error.in_phase("checkpoint"))?
        {
            crate::ports::OperationAdmission::Replay(value) => {
                Ok((Some(operation_id), Some(value)))
            }
            crate::ports::OperationAdmission::Execute if seq < self.replay_until => Err(
                ControlError::new(crate::checkpoint::CHECKPOINT_STATE_INVALID),
            ),
            crate::ports::OperationAdmission::Execute => Ok((Some(operation_id), None)),
        }
    }

    /// Snapshot the environment before atomically committing its operation,
    /// usage and replay prefix. A failed snapshot leaves an accepted tool
    /// operation unknown, so recovery cannot replay an inconsistent boundary.
    fn commit_checkpoint(&mut self, operation_id: &str, result: &Value) -> Result<()> {
        if self.checkpoint.is_none() {
            return Ok(());
        }
        let timeout_ms = self.budget.remaining_finalize_ms(self.clock)?;
        if self.checkpoint_unsupported.is_none()
            && !self.tool_host.checkpoint_replay_safe(timeout_ms)?
        {
            self.checkpoint_unsupported = Some("CHECKPOINT_COMPONENT_UNSUPPORTED".to_owned());
        }
        if let Some(reason) = &self.checkpoint_unsupported {
            self.checkpoint.as_mut().unwrap().sink.invalidate()?;
            if self.checkpoint.as_mut().unwrap().sink.pause_requested() {
                return Err(ControlError::new(reason).in_phase("checkpoint"));
            }
            // Unsupported components execute normally. They cannot publish a
            // partial checkpoint which silently omits their process state.
            return Ok(());
        }
        self.checkpoint.as_mut().unwrap().sink.checkpoint_started();
        let snapshot = self
            .checkpoint_backend
            .as_mut()
            .ok_or_else(|| ControlError::new(crate::checkpoint::CHECKPOINT_STATE_INVALID))?
            .snapshot_workspace(
                *self.checkpoint_files.as_mut().ok_or_else(|| {
                    ControlError::new(crate::checkpoint::CHECKPOINT_STATE_INVALID)
                })?,
                timeout_ms,
            );
        let snapshot = match snapshot {
            Ok(value) => value,
            Err(error)
                if matches!(
                    error.code.as_str(),
                    "WORKSPACE_SNAPSHOT_UNSUPPORTED"
                        | "WORKSPACE_SNAPSHOT_TIMEOUT"
                        | "WORKSPACE_SNAPSHOT_STORAGE_FULL"
                ) =>
            {
                self.checkpoint_unsupported = Some(error.code.clone());
                self.checkpoint.as_mut().unwrap().sink.invalidate()?;
                if self.checkpoint.as_mut().unwrap().sink.pause_requested() {
                    return Err(error.in_phase("checkpoint"));
                }
                return Ok(());
            }
            Err(error) => return Err(error.in_phase("checkpoint")),
        };
        let workspace_snapshot_ref = snapshot.as_ref().map(|s| s["manifest_ref"].clone());
        let workspace_chunks = snapshot
            .as_ref()
            .map(|s| s["chunks"].clone())
            .unwrap_or_else(|| json!([]));
        let ctx = self.checkpoint.as_mut().unwrap();
        let state = json!({
            "version": crate::checkpoint::CHECKPOINT_STATE_VERSION,
            "episode_id": self.episode_id,
            "attempt_id": self.attempt_id,
            "epoch": ctx.epoch,
            "plan_digest": ctx.plan_digest,
            "next_operation_seq": ctx.next_operation_seq,
            "next_generation_index": self.next_generation_index,
            "usage": self.budget.usage().to_value(),
            "current_observation": self.current_observation,
            "seed": self.seed,
            "workspace_snapshot_ref": workspace_snapshot_ref,
            "workspace_chunks": workspace_chunks,
            "pending_operation": Value::Null,
        });
        let manifest = match ctx
            .sink
            .commit_checkpoint(&state, Some((operation_id, result)))
        {
            Ok(manifest) => manifest,
            Err(error) if error.code == "CHECKPOINT_STATE_TOO_LARGE" => {
                self.checkpoint_unsupported = Some(error.code.clone());
                ctx.sink.invalidate()?;
                if ctx.sink.pause_requested() {
                    return Err(error.in_phase("checkpoint"));
                }
                return Ok(());
            }
            Err(error) => return Err(error.in_phase("checkpoint")),
        };
        ctx.last_manifest = Some(manifest);
        if ctx.sink.pause_requested() {
            return Err(ControlError::new(crate::checkpoint::EPISODE_PAUSED).in_phase("checkpoint"));
        }
        Ok(())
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
        let (messages, enable_tools) = if messages.is_array() {
            (messages, true)
        } else {
            self.schema
                .validate_shape("GenerationRequest", messages)
                .map_err(|error| error.in_phase("model"))?;
            (
                &messages["messages"],
                messages
                    .get("enable_tools")
                    .and_then(Value::as_bool)
                    .unwrap_or(true),
            )
        };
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
        // Admission remains bounded by the interaction deadline in begin_model.
        // A request already admitted may return within the original total deadline.
        let remaining_timeout_ms = self
            .budget
            .remaining_finalize_ms(self.clock)
            .map_err(|error| error.in_phase("model"))?;
        // Ledger admission precedes budget accounting: a replayed generation
        // was already counted by the attempt that executed it.
        let (operation_id, replayed_event) = self.admit_operation(
            "model",
            &json!({
                "messages": messages,
                "tools": if enable_tools { self.tools.clone() } else { Vec::<Value>::new() },
                "model_id": self.model.get("model_id").cloned().unwrap_or(Value::Null),
                "seed": self.seed,
            }),
        )?;
        let replayed = replayed_event.is_some();
        let remaining_tokens = if replayed {
            configured
        } else {
            self.budget
                .begin_model(self.clock, configured)
                .map_err(|error| error.in_phase("model"))?
        };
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
            "tools": if enable_tools { self.tools.clone() } else { Vec::<Value>::new() },
            "enable_tools": enable_tools,
            "seed": self.seed,
            "remaining_timeout_ms": remaining_timeout_ms,
        });
        if let Some(training) = &self.training {
            command
                .as_object_mut()
                .unwrap()
                .insert("training".to_owned(), training.clone());
        }
        // Execution may happen before a valid event returns.
        let trace_was_complete = self.trajectory.begin_operation();
        // Retain this reservation in memory and on disk if the response is lost
        // or invalid: the remote model may already have consumed these tokens.
        self.trajectory.persist_usage(&self.budget.usage())?;
        let event = if let Some(event) = replayed_event {
            event
        } else {
            match self.model_provider.generate(&command) {
                Err(error)
                    if error.code == "MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED"
                        && self
                            .model
                            .pointer("/tokenization/provider")
                            .and_then(Value::as_str)
                            == Some("vllm") =>
                {
                    // The trusted Provider measured input with the explicitly configured
                    // tokenizer and refused before any generation POST. Never apply this
                    // rollback to a generic 400, timeout, or lost/started response.
                    self.budget.reject_unstarted_model(remaining_tokens)?;
                    self.trajectory.persist_usage(&self.budget.usage())?;
                    self.trajectory.record("error", json!({
                    "code": error.code,
                    "phase": "model",
                    "message": "Measured input exceeds the context window before generation",
                    "retryable": false,
                    "operation_id": generation_id,
                }), self.clock.unix_time_ms())?;
                    // A recoverable refusal cannot repair an earlier incomplete operation.
                    self.trajectory.finish_operation(trace_was_complete);
                    return Err(error.in_phase("model").with_operation(generation_id));
                }
                Err(error)
                    if error.code == "MODEL_CONTINUATION_BUDGET_EXHAUSTED"
                        && self
                            .training
                            .as_ref()
                            .is_some_and(|t| t["require_token_trace"] == true)
                        && !self.generation_ids.is_empty() =>
                {
                    // Worker validated the exact generation identity and a typed, unstarted
                    // admission refusal. Unknown/started failures retain their reservation.
                    self.budget.reject_unstarted_model(remaining_tokens)?;
                    self.trajectory.persist_usage(&self.budget.usage())?;
                    self.trajectory.finish_operation(trace_was_complete);
                    // Reuse the existing Agent budget-stop signal, not a claim that
                    // generated output reached its cap: continuation also includes tools.
                    return Err(ControlError::new("OUTPUT_TOKEN_LIMIT").in_phase("model"));
                }
                Err(error) => {
                    return Err(error
                        .in_phase("model")
                        .with_operation(generation_id.clone()));
                }
                Ok(event) => event,
            }
        };
        // A replayed event carries the original attempt's generation_id; it
        // is the authoritative identity for this operation in this rollout.
        let generation_id = if replayed {
            uenv_contracts::string(&event, "generation_id")
                .map_err(|error| error.in_phase("model"))?
                .to_owned()
        } else {
            generation_id
        };
        self.schema
            .validate_shape("GenerationEvent", &event)
            .map_err(|error| {
                error
                    .in_phase("model")
                    .with_operation(generation_id.clone())
            })?;
        if (!enable_tools && event.get("tools_enabled") != Some(&Value::Bool(false)))
            || event
                .get("tools_enabled")
                .is_some_and(|v| v != &Value::Bool(enable_tools))
        {
            return Err(ControlError::new("MODEL_TOOL_MODE_MISMATCH")
                .in_phase("model")
                .with_operation(generation_id));
        }
        if !enable_tools && event.get("tool_calls").is_some() {
            return Err(ControlError::new("MODEL_TOOLS_DISABLED")
                .in_phase("model")
                .with_operation(generation_id));
        }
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
        if !replayed {
            self.budget
                .finish_model(remaining_tokens, output_tokens)
                .map_err(|error| {
                    error
                        .in_phase("model")
                        .with_operation(generation_id.clone())
                })?;
        }
        if output_tokens > configured.min(remaining_tokens) {
            return Err(ControlError::new("MODEL_OUTPUT_LIMIT_EXCEEDED")
                .in_phase("model")
                .with_operation(generation_id));
        }
        // The response has passed validation and settled its reservation.
        // Persist that settlement before publishing a generation event, so
        // recovery cannot charge a recorded response as an unknown call.
        self.trajectory.persist_usage(&self.budget.usage())?;
        self.trajectory
            .record("generation", event.clone(), self.clock.unix_time_ms())
            .map_err(|error| error.in_phase("persist").with_operation(generation_id))?;
        self.trajectory.finish_operation(trace_was_complete);
        if !replayed && let Some(operation_id) = operation_id {
            self.commit_checkpoint(&operation_id, &event)?;
        }
        for call in optional_array(&event, "tool_calls")?.into_iter().flatten() {
            self.generated_calls
                .insert(string(call, "tool_call_id")?.to_owned(), call.clone());
        }
        self.check_active()?;
        self.budget.check_interaction(self.clock)?;
        self.last_generation_limited = event["finish_reason"] == "length";
        Ok(event)
    }

    fn validate_generation_trace(&self, event: &Value) -> Result<u64> {
        let scalar_version = event.get("parameter_version");
        let version_range = event.get("parameter_version_range");
        if scalar_version.is_some() && version_range.is_some() {
            return Err(ControlError::new("MODEL_PARAMETER_VERSION_AMBIGUOUS"));
        }
        if let Some(version) = scalar_version {
            if version.as_u64().is_none() {
                return Err(ControlError::new("MODEL_PARAMETER_VERSION_INVALID"));
            }
        }
        if let Some(range) = version_range {
            self.schema.validate_shape("ParameterVersionRange", range)?;
            if u64_field(range, "min")? > u64_field(range, "max")? {
                return Err(ControlError::new("MODEL_PARAMETER_VERSION_RANGE_INVALID"));
            }
        }
        if self.training.is_some() && scalar_version.is_none() && version_range.is_none() {
            return Err(ControlError::new("MODEL_PARAMETER_VERSION_MISSING"));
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
        // Preserve completed model proposals, including unknown names without a
        // fabricated implementation. Only selected bindings can pass step admission.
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
            match self
                .tools
                .iter()
                .find(|binding| binding.get("name") == call.get("name"))
            {
                Some(binding) => {
                    if call.get("implementation") != binding.get("implementation") {
                        return Err(ControlError::new("TOOL_CALL_BINDING_MISMATCH"));
                    }
                    if u64_field(call, "timeout_ms")? == 0 {
                        return Err(ControlError::new("INVALID_TOOL_TIMEOUT"));
                    }
                }
                None if call.get("implementation").is_some() => {
                    return Err(ControlError::new("TOOL_NOT_SELECTED"));
                }
                None => {} // Evidence only; begin_step still rejects this name.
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
        // Validation does not admit execution. Recheck interaction in begin_tool,
        // then bound the admitted operation by its declared timeout and total deadline.
        let remaining_after_validation = self.budget.remaining_finalize_ms(self.clock)?;
        effective_call["timeout_ms"] = json!(
            requested_timeout
                .min(configured_timeout)
                .min(remaining_after_validation)
        );
        // Ledger admission happens before budget accounting: a replayed
        // operation was already counted by the attempt that executed it.
        let (operation_id, replayed_result) = self.admit_operation(
            "tool",
            &json!({
                "tool_call_id": effective_call["tool_call_id"],
                "name": effective_call["name"],
                "implementation": effective_call["implementation"],
                "arguments": effective_call["arguments"],
            }),
        )?;
        if replayed_result.is_none() {
            self.budget
                .begin_tool(self.clock)
                .map_err(|error| error.in_phase("tool").with_operation(tool_call_id.clone()))?;
            self.trajectory.persist_usage(&self.budget.usage())?;
        }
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
        // Once execution starts, an invalid/missing reply leaves an uncertain
        // operation. A synthetic error record cannot make that trace complete.
        let trace_was_complete = self.trajectory.begin_operation();
        let deadline = self
            .clock
            .monotonic_ms()
            .saturating_add(u64_field(&effective_call, "timeout_ms")?);
        self.pending_tool = Some((
            effective_call.clone(),
            trace_was_complete,
            deadline,
            operation_id,
            replayed_result.is_some(),
        ));
        if let Some(result) = replayed_result {
            // The recorded result is delivered without re-executing the tool;
            // finish_step_reply re-records it in this attempt's trajectory.
            let finished = self.finish_step_reply(Ok(result))?;
            return Ok(json!({"result": finished}));
        }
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
        let (effective_call, trace_was_complete, deadline, operation_id, replayed) = self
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
        self.trajectory.finish_operation(trace_was_complete);
        if !replayed && let Some(operation_id) = operation_id {
            self.commit_checkpoint(&operation_id, &result)?;
        }
        self.check_active()?;
        self.budget.check_interaction(self.clock)?;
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
            .is_some_and(|(_, _, deadline, _, _)| self.clock.monotonic_ms() >= *deadline)
        {
            return Err(ControlError::new("TOOL_TIMEOUT").in_phase("tool"));
        }
        self.check_active()?;
        self.budget.check_total(self.clock)?;
        // A pending tool is already admitted; only its declared deadline, total
        // deadline and cancellation can interrupt waiting for its actual reply.
        if self.pending_tool.is_none() {
            self.budget.remaining_interaction_ms(self.clock)?;
        }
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
    observer: Option<&dyn crate::ports::AttemptObserver>,
) -> Result<Value> {
    backend.open_observed(
        plan.get("backend")
            .ok_or_else(|| ControlError::new("MISSING_BACKEND"))?,
        plan.get("runtime"),
        bool_field(plan, "internet_access")?,
        remaining_timeout_ms,
        observer,
    )
}

#[cfg(test)]
mod unstarted_admission_reservation_tests {
    use super::{BudgetEnforcer, Usage};
    #[test]
    fn rejection_validates_both_usage_fields_before_mutating_either() {
        for (generations, tokens, reserved) in [(0, 10, 5), (1, 2, 5)] {
            let mut budget = BudgetEnforcer {
                deadline_at_ms: 10,
                interaction_deadline_at_ms: 5,
                max_generations: 2,
                max_tool_calls: 2,
                max_total_output_tokens: 20,
                usage: Usage {
                    generation_count: generations,
                    tool_call_count: 0,
                    output_token_count: tokens,
                },
            };
            assert!(budget.reject_unstarted_model(reserved).is_err());
            assert_eq!(budget.usage.generation_count, generations);
            assert_eq!(budget.usage.output_token_count, tokens);
        }
    }
}
