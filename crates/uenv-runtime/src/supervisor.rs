use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use serde_json::Map;
use serde_json::Value;
use serde_json::json;

use crate::ControlError;
use crate::Result;
use crate::ports::AgentHost;
use crate::ports::Backend;
use crate::ports::EnvironmentHost;
use crate::ports::ModelProvider;
use crate::ports::ScorerHost;
use crate::ports::ToolHost;
use crate::runtime::AgentRuntime;
use crate::runtime::BudgetEnforcer;
use crate::runtime::ensure_plan_backend_started;
use crate::scoring::BackendScoringContext;
use crate::scoring::run_score;
use crate::tool_validation::verify_actual_tools;
use crate::trajectory_writer::TrajectoryWriter;
use uenv_common::ports::Cancellation;
use uenv_common::ports::Clock;
use uenv_common::ports::FileStore;
use uenv_common::ports::NEVER_CANCELLED;
use uenv_common::validation::validate_execution_plan;
use uenv_common::validation::validate_result_for_plan;
use uenv_contracts::ContractSchema;
use uenv_contracts::array;
use uenv_contracts::u64_field;

pub struct EpisodeSupervisor<'a> {
    observer: Option<&'a dyn crate::ports::AttemptObserver>,
    schema: &'a ContractSchema,
    clock: &'a dyn Clock,
    cancellation: &'a dyn Cancellation,
    host_capabilities: BTreeSet<String>,
    spool_directory: Option<PathBuf>,
    checkpoint: std::cell::RefCell<Option<CheckpointWiring>>,
    last_checkpoint_manifest: std::cell::RefCell<Option<Value>>,
}

/// Worker-supplied durable checkpoint plumbing for one attempt.
pub struct CheckpointWiring {
    pub ledger: Box<dyn crate::ports::OperationLedger>,
    pub sink: Box<dyn crate::ports::CheckpointSink>,
    pub epoch: String,
}

struct CompletedAttempt {
    final_answer: Value,
    termination_reason: String,
    score: Option<Value>,
}

impl<'a> EpisodeSupervisor<'a> {
    pub fn new(
        schema: &'a ContractSchema,
        clock: &'a dyn Clock,
        host_capabilities: BTreeSet<String>,
    ) -> Self {
        Self {
            schema,
            clock,
            cancellation: &NEVER_CANCELLED,
            host_capabilities,
            spool_directory: None,
            observer: None,
            checkpoint: std::cell::RefCell::new(None),
            last_checkpoint_manifest: std::cell::RefCell::new(None),
        }
    }

    pub fn with_cancellation(
        schema: &'a ContractSchema,
        clock: &'a dyn Clock,
        cancellation: &'a dyn Cancellation,
        host_capabilities: BTreeSet<String>,
    ) -> Self {
        Self {
            schema,
            clock,
            cancellation,
            host_capabilities,
            spool_directory: None,
            observer: None,
            checkpoint: std::cell::RefCell::new(None),
            last_checkpoint_manifest: std::cell::RefCell::new(None),
        }
    }

    pub fn with_observer(mut self, observer: &'a dyn crate::ports::AttemptObserver) -> Self {
        self.observer = Some(observer);
        self
    }
    fn phase(&self, phase: &'static str) {
        if let Some(observer) = self.observer {
            observer.phase(phase);
        }
    }

    /// Worker supplies the durable journal directory independently of file storage.
    pub fn with_spool(mut self, directory: &Path) -> Self {
        self.spool_directory = Some(directory.to_path_buf());
        self
    }

    /// Worker supplies the durable operation ledger and checkpoint sink.
    /// Without this, execution is unchanged and no checkpoint is written.
    pub fn with_checkpointing(
        self,
        ledger: Box<dyn crate::ports::OperationLedger>,
        sink: Box<dyn crate::ports::CheckpointSink>,
        epoch: String,
    ) -> Self {
        *self.checkpoint.borrow_mut() = Some(CheckpointWiring {
            ledger,
            sink,
            epoch,
        });
        self
    }

    /// The only per-attempt execution entry. All effective choices come from
    /// `dispatch.plan`; scheduling estimates are audit metadata only, never execution limits.
    /// Injected ports are process dependencies, not configuration.
    #[allow(clippy::too_many_arguments)]
    pub fn execute(
        &self,
        dispatch: &Value,
        agent_host: &mut dyn AgentHost,
        environment_host: &mut dyn EnvironmentHost,
        mut scorer_host: Option<&mut dyn ScorerHost>,
        backend: &mut dyn Backend,
        tool_host: &mut dyn ToolHost,
        model_provider: &mut dyn ModelProvider,
        artifacts: &mut dyn FileStore,
    ) -> Result<Value> {
        self.schema.validate_shape("DispatchRequest", dispatch)?;
        let plan = dispatch
            .get("plan")
            .ok_or_else(|| ControlError::new("MISSING_EXECUTION_PLAN"))?;
        validate_execution_plan(plan, self.schema)?;
        // A resume request is validated against the locked Plan before any
        // component starts; a mismatched or unverifiable checkpoint fails
        // here instead of degrading into a silent fresh run.
        let resume_state = if plan.get("checkpoint_resume").is_some() {
            Some(crate::checkpoint::validate_resume(plan)?)
        } else {
            None
        };
        if (plan["scoring"]["enabled"] == true) != scorer_host.is_some() {
            return Err(ControlError::new("SCORER_HOST_MISMATCH"));
        }
        let required: BTreeSet<String> = array(plan, "required_capabilities")?
            .iter()
            .map(|value| {
                value
                    .as_str()
                    .map(str::to_owned)
                    .ok_or_else(|| ControlError::new("INVALID_CAPABILITY"))
            })
            .collect::<Result<_>>()?;
        if !required.is_subset(&self.host_capabilities) {
            return Err(ControlError::new("UNAVAILABLE_HOST_CAPABILITIES"));
        }

        let started_at_ms = self.clock.unix_time_ms();
        let mut budget = BudgetEnforcer::from_dispatch(dispatch, self.clock)?;
        let mut trajectory = match self.spool_directory.as_deref() {
            Some(root) => TrajectoryWriter::with_spool(plan, self.schema, root)?,
            None => TrajectoryWriter::from_plan(plan, self.schema)?,
        };
        self.phase("prepare");
        let attempt = (|| {
            self.check_cancelled()?;
            budget.check_total(self.clock)?;
            // Backend creation is inside the same cleanup domain as every later phase.
            // close() is idempotent and is attempted even when open() fails part-way.
            let open_timeout_ms = budget
                .remaining_interaction_ms(self.clock)
                .map_err(|error| error.in_phase("prepare"))?;
            let session =
                ensure_plan_backend_started(plan, backend, open_timeout_ms, self.observer)
                    .map_err(|error| error.in_phase("prepare"))?;
            // On resume the workspace snapshot is restored inside
            // run_components, after the environment reset has re-initialized
            // component state, so the reset cannot clobber restored files.
            trajectory
                .record(
                    "state",
                    json!({"phase": "preparing", "session": session}),
                    self.clock.unix_time_ms(),
                )
                .map_err(|error| error.in_phase("persist"))?;
            let environment_prepare_timeout_ms = budget
                .remaining_interaction_ms(self.clock)
                .map_err(|error| error.in_phase("prepare"))?;
            environment_host
                .prepare(
                    &plan["dataset_package"],
                    &session,
                    environment_prepare_timeout_ms,
                )
                .map_err(|error| error.in_phase("prepare"))?;
            self.check_cancelled()?;
            let planned_tools = array(plan, "tools")?;
            let tool_prepare_timeout_ms = budget
                .remaining_interaction_ms(self.clock)
                .map_err(|error| error.in_phase("prepare"))?;
            let routable_tools = tool_host
                .prepare(planned_tools, &session, tool_prepare_timeout_ms)
                .map_err(|error| error.in_phase("prepare"))?;
            verify_actual_tools(planned_tools, &routable_tools)
                .map_err(|error| error.in_phase("prepare"))?;
            self.check_cancelled()?;
            let agent_prepare_timeout_ms = budget
                .remaining_interaction_ms(self.clock)
                .map_err(|error| error.in_phase("prepare"))?;
            let visible_tools = agent_host
                .prepare(
                    &plan["agent"],
                    planned_tools,
                    uenv_contracts::string(&plan["model"], "model_id")?,
                    agent_prepare_timeout_ms,
                )
                .map_err(|error| error.in_phase("prepare"))?;
            verify_actual_tools(planned_tools, &visible_tools)
                .map_err(|error| error.in_phase("prepare"))?;
            self.check_cancelled()?;
            self.run_components(
                plan,
                agent_host,
                environment_host,
                &mut scorer_host,
                backend,
                tool_host,
                model_provider,
                artifacts,
                &mut budget,
                &mut trajectory,
                resume_state.as_ref(),
            )
        })();

        // A pause that committed its checkpoint is a successful outcome, not
        // an execution failure: the result carries the manifest and the
        // Server keeps the episode resumable instead of terminal.
        let paused_manifest = match &attempt {
            Err(failure) if failure.code == crate::checkpoint::EPISODE_PAUSED => {
                self.last_checkpoint_manifest.borrow().clone()
            }
            _ => None,
        };
        let (execution_status, error, completed) = match attempt {
            Err(_) if paused_manifest.is_some() => ("paused", None, None),
            Ok(completed)
                if completed.score.as_ref().is_none_or(|score| {
                    score.get("status").and_then(Value::as_str) == Some("ok")
                }) =>
            {
                ("completed", None, Some(completed))
            }
            Ok(completed) => {
                let error = completed
                    .score
                    .as_ref()
                    .and_then(|score| score.get("error"))
                    .cloned()
                    .unwrap_or_else(|| error_record(&ControlError::new("SCORER_FAILED"), "score"));
                let code = error
                    .get("code")
                    .and_then(Value::as_str)
                    .unwrap_or("SCORER_FAILED")
                    .to_owned();
                let status = execution_status_for(&code);
                let _ = trajectory.record("error", error.clone(), self.clock.unix_time_ms());
                (status, Some(error), Some(completed))
            }
            Err(failure) => {
                let status = execution_status_for(&failure.code);
                let error = error_record(&failure, failure.phase.unwrap_or("agent"));
                let _ = trajectory.record("error", error.clone(), self.clock.unix_time_ms());
                (status, Some(error), None)
            }
        };

        let _ = trajectory.record(
            "state",
            json!({"phase": "cleaning"}),
            self.clock.unix_time_ms(),
        );
        self.phase("cleanup");
        let scorer_cleanup = match scorer_host.as_mut() {
            Some(host) => host.close(),
            None => Ok(()),
        };
        let agent_cleanup = agent_host.close();
        let tool_cleanup = tool_host.close();
        let environment_cleanup = environment_host.close();
        let mut final_memory_peak = None;
        let backend_cleanup = backend.close_with_resource_boundary(&mut |sample| {
            final_memory_peak = sample.and_then(|sample| sample["memory_peak_bytes"].as_u64());
            if let Some(observer) = self.observer {
                observer.task_scope_ending(final_memory_peak);
            }
        });
        // LinuxBackend captures the final peak after stopping processes and
        // before removing its cgroup, including role/container cleanup.
        self.phase("finished");
        let observed_resource_sample = backend.resource_sample();
        let cleanup_status = if scorer_cleanup.is_ok()
            && agent_cleanup.is_ok()
            && environment_cleanup.is_ok()
            && tool_cleanup.is_ok()
            && backend_cleanup.is_ok()
        {
            "completed"
        } else {
            let _ = trajectory.record(
                "error",
                error_record(&ControlError::new("CLEANUP_FAILED"), "cleanup"),
                self.clock.unix_time_ms(),
            );
            "failed"
        };

        let finished_at_ms = self.clock.unix_time_ms();

        let mut result = Map::from_iter([
            ("run_id".to_owned(), plan["run_id"].clone()),
            ("episode_id".to_owned(), plan["episode_id"].clone()),
            ("attempt_id".to_owned(), plan["attempt_id"].clone()),
            ("dataset".to_owned(), plan["task"]["dataset"].clone()),
            ("sample_id".to_owned(), plan["task"]["sample_id"].clone()),
            (
                "execution_status".to_owned(),
                Value::String(execution_status.to_owned()),
            ),
            ("usage".to_owned(), budget.usage().to_value()),
            ("started_at_ms".to_owned(), json!(started_at_ms)),
            ("finished_at_ms".to_owned(), json!(finished_at_ms)),
            (
                "cleanup_status".to_owned(),
                Value::String(cleanup_status.to_owned()),
            ),
        ]);
        let mut observed_resource_sample = observed_resource_sample;
        if let Some(observer) = self.observer {
            let mode = if plan.get("checkpoint_resume").is_some() {
                "resume"
            } else {
                "fresh"
            };
            let memory = observer.phase_memory();
            let activity = observer.phase_activity();
            if !memory.is_empty() || !activity.is_empty() {
                let sample = observed_resource_sample.get_or_insert_with(|| json!({}));
                if !memory.is_empty() {
                    sample["phase_memory"] =
                        phase_memory_observation(mode, memory, final_memory_peak);
                }
                if !activity.is_empty() {
                    sample["phase_activity"] = json!({"stages": activity, "mode": mode});
                }
            }
        }
        if let Some(mut sample) = observed_resource_sample
            && let Some(object) = sample.as_object_mut()
        {
            object.insert(
                "duration_ms".to_owned(),
                json!(finished_at_ms.saturating_sub(started_at_ms)),
            );
            result.insert("resource_sample".to_owned(), sample);
        }
        if let Some(completed) = completed {
            result.insert("final_answer".to_owned(), completed.final_answer);
            result.insert(
                "termination_reason".to_owned(),
                json!(completed.termination_reason),
            );
            if let Some(score) = completed.score {
                result.insert("score".to_owned(), score);
            }
        }
        if let Some(error) = error {
            result.insert("error".to_owned(), error);
        }
        if let Some(manifest) = paused_manifest.clone() {
            result.insert("checkpoint".to_owned(), manifest);
        }
        let mut result = Value::Object(result);
        // Publish completion intent before its terminal event. Restart can finish
        // this transaction without fabricating another model/scorer invocation.
        trajectory.prepare_result(&result)?;
        let finished = result["finished_at_ms"].as_u64().unwrap();
        let mut terminal =
            json!({"execution_status":result["execution_status"],"usage":result["usage"]});
        if let Some(error) = result.get("error") {
            terminal["error"] = error.clone();
        }
        let _ = trajectory.record("terminal", terminal, finished);
        result["trajectory_ref"] = trajectory.seal(finished, artifacts)?;
        validate_result_for_plan(&result, plan, self.schema)?;
        Ok(result)
    }

    #[allow(clippy::too_many_arguments)]
    fn run_components(
        &self,
        plan: &Value,
        agent_host: &mut dyn AgentHost,
        environment_host: &mut dyn EnvironmentHost,
        scorer_host: &mut Option<&mut dyn ScorerHost>,
        backend: &mut dyn Backend,
        tool_host: &mut dyn ToolHost,
        model_provider: &mut dyn ModelProvider,
        artifacts: &mut dyn FileStore,
        budget: &mut BudgetEnforcer,
        trajectory: &mut TrajectoryWriter,
        resume_state: Option<&Value>,
    ) -> Result<CompletedAttempt> {
        if let Some(state) = resume_state {
            // The environment component is a fresh process: reset with the
            // locked task and seed re-initializes its internal state (the
            // component contract makes reset deterministic in task+seed).
            // The agent re-drives its deterministic operation script from
            // the initial observation; the operation ledger replays the
            // committed prefix and live execution resumes at the first
            // uncommitted operation, so the checkpoint's latest observation
            // must not be substituted for the initial one. The workspace
            // snapshot is restored after reset so reset cannot clobber it.
            let reset_timeout_ms = budget
                .remaining_interaction_ms(self.clock)
                .map_err(|error| error.in_phase("environment"))?;
            let previous_complete = trajectory.begin_operation();
            let observation = match environment_host.reset(
                &plan["task"],
                u64_field(plan, "seed")?,
                reset_timeout_ms,
            ) {
                Ok(observation) => {
                    trajectory.finish_operation(previous_complete);
                    observation
                }
                Err(error) => {
                    if !error.code.starts_with("RPC_")
                        && !error.code.ends_with("TIMEOUT")
                        && error.code != "EPISODE_CANCELLED"
                    {
                        trajectory.finish_operation(previous_complete);
                    }
                    return Err(error.in_phase("environment"));
                }
            };
            self.schema
                .validate_shape("Observation", &observation)
                .map_err(|error| error.in_phase("environment"))?;
            self.check_cancelled()?;
            validate_public_artifact_references(
                &observation,
                &plan["task"],
                environment_host,
                artifacts,
            )
            .map_err(|error| error.in_phase("environment"))?;
            if let Some(reference) =
                plan.pointer("/checkpoint_resume/manifest/workspace_snapshot_ref")
            {
                // The snapshot object was delivered with the dispatch and is
                // digest-verified by the file store on read.
                let snapshot = json!({"manifest_ref":reference,"chunks":state["workspace_chunks"]});
                backend
                    .restore_workspace(
                        &snapshot,
                        artifacts,
                        budget.remaining_interaction_ms(self.clock)?,
                    )
                    .map_err(|error| error.in_phase("prepare"))?;
                if let Some(observer) = self.observer {
                    let mut seen = std::collections::BTreeSet::new();
                    let bytes = std::iter::once(reference)
                        .chain(state["workspace_chunks"].as_array().into_iter().flatten())
                        .filter_map(|reference| {
                            let digest = reference["digest"].as_str()?;
                            seen.insert(digest)
                                .then(|| reference["size_bytes"].as_u64())
                                .flatten()
                        })
                        .fold(0_u64, u64::saturating_add);
                    observer.restored_workspace_payload(bytes);
                }
            }
            trajectory
                .record(
                    "observation",
                    observation.clone(),
                    self.clock.unix_time_ms(),
                )
                .map_err(|error| error.in_phase("persist"))?;
            trajectory
                .record(
                    "state",
                    json!({"phase": "running", "resumed": true}),
                    self.clock.unix_time_ms(),
                )
                .map_err(|error| error.in_phase("persist"))?;
            return self.run_agent_loop(
                plan,
                agent_host,
                environment_host,
                scorer_host,
                backend,
                tool_host,
                model_provider,
                artifacts,
                budget,
                trajectory,
                &observation,
                Some(state),
            );
        }
        let reset_timeout_ms = budget
            .remaining_interaction_ms(self.clock)
            .map_err(|error| error.in_phase("environment"))?;
        let previous_complete = trajectory.begin_operation();
        let observation =
            match environment_host.reset(&plan["task"], u64_field(plan, "seed")?, reset_timeout_ms)
            {
                Ok(value) => value,
                Err(error) => {
                    // A definite component error is a recorded execution failure.
                    // Losing the process/transport leaves reset effects unknown.
                    if !error.code.starts_with("RPC_")
                        && !error.code.ends_with("TIMEOUT")
                        && error.code != "EPISODE_CANCELLED"
                    {
                        trajectory.finish_operation(previous_complete);
                    }
                    return Err(error.in_phase("environment"));
                }
            };
        self.schema
            .validate_shape("Observation", &observation)
            .map_err(|error| error.in_phase("environment"))?;
        self.check_cancelled()?;
        validate_public_artifact_references(
            &observation,
            &plan["task"],
            environment_host,
            artifacts,
        )
        .map_err(|error| error.in_phase("environment"))?;
        trajectory
            .record(
                "observation",
                observation.clone(),
                self.clock.unix_time_ms(),
            )
            .map_err(|error| error.in_phase("persist"))?;
        trajectory.finish_operation(previous_complete);
        trajectory
            .record(
                "state",
                json!({"phase": "running"}),
                self.clock.unix_time_ms(),
            )
            .map_err(|error| error.in_phase("persist"))?;

        self.run_agent_loop(
            plan,
            agent_host,
            environment_host,
            scorer_host,
            backend,
            tool_host,
            model_provider,
            artifacts,
            budget,
            trajectory,
            &observation,
            None,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn run_agent_loop(
        &self,
        plan: &Value,
        agent_host: &mut dyn AgentHost,
        environment_host: &mut dyn EnvironmentHost,
        scorer_host: &mut Option<&mut dyn ScorerHost>,
        backend: &mut dyn Backend,
        tool_host: &mut dyn ToolHost,
        model_provider: &mut dyn ModelProvider,
        artifacts: &mut dyn FileStore,
        budget: &mut BudgetEnforcer,
        trajectory: &mut TrajectoryWriter,
        observation: &Value,
        resume_state: Option<&Value>,
    ) -> Result<CompletedAttempt> {
        // Runtime admits new work only before the interaction cutoff. The
        // control RPC may await an already admitted, validated completion using
        // the existing finalization reserve, never beyond the original total.
        let agent_timeout_ms = budget
            .remaining_finalize_ms(self.clock)
            .map_err(|error| error.in_phase("agent"))?;
        let (final_answer, termination_reason) = {
            let mut runtime = AgentRuntime::new(
                plan,
                self.schema,
                self.clock,
                self.cancellation,
                tool_host,
                model_provider,
                budget,
                trajectory,
                observation,
            )?;
            if let Some(wiring) = self.checkpoint.borrow_mut().take() {
                let digest = match resume_state {
                    Some(state) => state["plan_digest"]
                        .as_str()
                        .map(str::to_owned)
                        .ok_or_else(|| {
                            ControlError::new(crate::checkpoint::CHECKPOINT_STATE_INVALID)
                        })?,
                    None => crate::checkpoint::plan_digest(plan)?,
                };
                runtime.enable_checkpointing(
                    wiring.ledger,
                    wiring.sink,
                    wiring.epoch,
                    digest,
                    resume_state,
                    backend,
                    artifacts,
                )?;
            }
            self.phase("execute");
            let submitted = match agent_host.run_agent(
                &plan["task"],
                observation,
                &mut runtime,
                agent_timeout_ms,
            ) {
                Ok(answer) => answer,
                Err(error) if error.code == "FINALIZE_RESERVE_REACHED" => json!([]),
                Err(error) => {
                    *self.last_checkpoint_manifest.borrow_mut() =
                        runtime.last_checkpoint_manifest();
                    return Err(error.in_phase("agent"));
                }
            };
            *self.last_checkpoint_manifest.borrow_mut() = runtime.last_checkpoint_manifest();
            runtime.require_no_pending_tool()?;
            (submitted, runtime.termination_reason().to_owned())
        };
        self.check_cancelled()?;
        let tool_freeze_timeout_ms = budget
            .remaining_finalize_ms(self.clock)
            .map_err(|error| error.in_phase("tool"))?;
        tool_host
            .freeze(tool_freeze_timeout_ms)
            .map_err(|error| error.in_phase("tool"))?;
        self.phase("finalize");
        let final_answer = environment_host
            .finalize(&final_answer, budget.remaining_finalize_ms(self.clock)?)
            .map_err(|error| error.in_phase("environment"))?;
        self.check_cancelled()?;
        let parts = final_answer
            .as_array()
            .ok_or_else(|| ControlError::new("INVALID_FINAL_ANSWER").in_phase("agent"))?;
        for part in parts {
            self.schema
                .validate_shape("ContentPart", part)
                .map_err(|error| error.in_phase("agent"))?;
            validate_public_artifact_references(part, &plan["task"], environment_host, artifacts)
                .map_err(|error| error.in_phase("agent"))?;
        }
        trajectory
            .record(
                "state",
                json!({"phase": "finalizing"}),
                self.clock.unix_time_ms(),
            )
            .map_err(|error| error.in_phase("persist"))?;
        // Final submission is now immutable in the artifact store. Release
        // task role writers before remounting their shared workspace read-only.
        // The separate scorer role retains its own capability and lifecycle.
        agent_host
            .close()
            .map_err(|error| error.in_phase("environment"))?;
        tool_host.close().map_err(|error| error.in_phase("tool"))?;
        environment_host
            .close()
            .map_err(|error| error.in_phase("environment"))?;
        let backend_freeze_timeout_ms = budget
            .remaining_finalize_ms(self.clock)
            .map_err(|error| error.in_phase("environment"))?;
        backend
            .freeze(backend_freeze_timeout_ms)
            .map_err(|error| error.in_phase("environment"))?;
        self.check_cancelled()?;
        budget.remaining_finalize_ms(self.clock)?;
        let Some(scorer_host) = scorer_host.as_deref_mut() else {
            return Ok(CompletedAttempt {
                final_answer,
                termination_reason,
                score: None,
            });
        };
        self.check_cancelled()?;
        trajectory
            .record(
                "state",
                json!({"phase": "scoring"}),
                self.clock.unix_time_ms(),
            )
            .map_err(|error| error.in_phase("persist"))?;
        let trajectory_ref = trajectory
            .checkpoint(self.clock.unix_time_ms(), artifacts)
            .map_err(|error| error.in_phase("persist"))?;
        // The episode deadline and finalization reserve are the only scoring-time
        // controls. A scorer package may define algorithm parameters in config,
        // but it cannot introduce a second execution timeout.
        budget.remaining_finalize_ms(self.clock)?;
        let mut score_input = json!({
            "task": plan["task"],
            "final_answer": final_answer,
            "trajectory_ref": trajectory_ref,
        });
        if let Some(private_data) = plan.get("private_data") {
            score_input
                .as_object_mut()
                .unwrap()
                .insert("private_data".to_owned(), private_data.clone());
        }
        self.phase("score");
        let score_deadline = budget.finalize_deadline_ms();
        let mut scoring_context = BackendScoringContext::new(
            backend,
            artifacts,
            self.clock,
            self.cancellation,
            score_deadline,
            &score_input,
        );
        let score = run_score(
            self.schema,
            scorer_host,
            &plan["dataset_package"],
            &score_input,
            &mut scoring_context,
        );
        // A valid ScoreResult is retained even if its trajectory append fails.
        // record() marks the final manifest partial in that case.
        let _ = trajectory.record("score", score.clone(), self.clock.unix_time_ms());
        Ok(CompletedAttempt {
            final_answer,
            termination_reason,
            score: Some(score),
        })
    }

    fn check_cancelled(&self) -> Result<()> {
        if self.cancellation.is_cancelled() {
            return Err(ControlError::new("EPISODE_CANCELLED"));
        }
        Ok(())
    }
}

fn error_record(error: &ControlError, phase: &str) -> Value {
    let mut record = json!({
        "code": error.code,
        "phase": phase,
        "message": error.code,
        "retryable": error.retryable,
    });
    if let Some(operation_id) = &error.operation_id {
        record.as_object_mut().unwrap().insert(
            "operation_id".to_owned(),
            Value::String(operation_id.clone()),
        );
    }
    if let Some(reference) = &error.diagnostic_ref {
        record["diagnostic_ref"] = reference.clone();
    }
    record
}

pub fn execution_status_for(code: &str) -> &'static str {
    if code.ends_with("TIMEOUT") || code == "FINALIZE_RESERVE_REACHED" {
        "timeout"
    } else if code.ends_with("CANCELLED") {
        "cancelled"
    } else {
        "failed"
    }
}

/// References in role output are not grants. Only task inputs admitted by Server
/// and bytes actually written by this attempt's Environment are eligible.
fn validate_public_artifact_references(
    value: &Value,
    task: &Value,
    environment: &dyn EnvironmentHost,
    files: &dyn FileStore,
) -> Result<()> {
    let mut admitted = std::collections::BTreeSet::new();
    uenv_common::references::collect_references(&task["input"], &mut admitted);
    let mut references = std::collections::BTreeSet::new();
    uenv_common::references::collect_references(value, &mut references);
    for encoded in references {
        let reference: Value = serde_json::from_slice(&encoded)
            .map_err(|_| ControlError::new("INVALID_ARTIFACT_REFERENCE"))?;
        if !admitted.contains(&encoded) && !environment.can_read_artifact(&reference)? {
            return Err(ControlError::new("OUTPUT_ARTIFACT_ACCESS_DENIED"));
        }
        files.open_reader(&reference)?;
    }
    Ok(())
}

fn phase_memory_observation(mode: &str, stages: Vec<Value>, lifetime_peak: Option<u64>) -> Value {
    let highest_sample = stages
        .iter()
        .filter_map(|stage| stage["observed_peak_bytes"].as_u64())
        .max();
    let mut observation = json!({"stages": stages, "mode": mode});
    if let Some((whole, sampled)) = lifetime_peak.zip(highest_sample)
        && whole > 0
        && let Some(gap) = whole.checked_sub(sampled)
    {
        observation["peak_gap_bytes"] = json!(gap);
        observation["peak_gap_basis_points"] =
            json!((u128::from(gap) * 10_000 / u128::from(whole)) as u64);
    }
    observation
}

#[cfg(test)]
mod phase_memory_tests {
    use super::*;

    #[test]
    fn peak_gap_uses_only_point_samples() {
        let observation = phase_memory_observation(
            "fresh",
            vec![
                json!({"observed_peak_bytes":90,"record_peak_bytes":157}),
                json!({"observed_peak_bytes":88}),
            ],
            Some(157),
        );
        assert_eq!(observation["peak_gap_bytes"], 67);
        assert_eq!(observation["peak_gap_basis_points"], 4267);
    }

    #[test]
    fn peak_gap_distinguishes_zero_from_missing_or_inconsistent_evidence() {
        let peak = json!({"observed_peak_bytes":1024});
        let equal = phase_memory_observation("fresh", vec![peak.clone()], Some(1024));
        assert_eq!(equal["peak_gap_bytes"], 0);
        assert_eq!(equal["peak_gap_basis_points"], 0);
        for (stages, whole) in [
            (vec![peak.clone()], None),
            (vec![peak], Some(512)),
            (vec![json!({"record_peak_bytes": 1024})], Some(1024)),
        ] {
            let observation = phase_memory_observation("resume", stages, whole);
            assert!(observation.get("peak_gap_bytes").is_none());
            assert!(observation.get("peak_gap_basis_points").is_none());
        }
    }
}

#[cfg(test)]
mod artifact_access_tests {
    use super::*;
    use uenv_common::test_support::MemoryFileStore;
    struct Environment {
        own: Option<Value>,
    }
    impl EnvironmentHost for Environment {
        fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
            Ok(self.own.as_ref() == Some(reference))
        }
        fn prepare(&mut self, _: &Value, _: &Value, _: u64) -> Result<()> {
            Ok(())
        }
        fn reset(&mut self, _: &Value, _: u64, _: u64) -> Result<Value> {
            unreachable!()
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    #[test]
    fn existing_foreign_or_private_file_is_not_a_public_output_grant() {
        let mut files = MemoryFileStore::default();
        let foreign = files
            .put_bytes(b"another episode private bytes", "application/octet-stream")
            .unwrap();
        let environment = Environment { own: None };
        let task = json!({"input":{"data":{"instruction":"task"}}});
        for value in [
            json!({"kind":"artifact","artifact":foreign}),
            json!({"data":{"nested":foreign}}),
        ] {
            assert_eq!(
                validate_public_artifact_references(&value, &task, &environment, &files)
                    .unwrap_err()
                    .code,
                "OUTPUT_ARTIFACT_ACCESS_DENIED"
            );
        }
        // Merely displaying a reference in an observation must not grant it.
        assert!(!environment.can_read_artifact(&foreign).unwrap());
    }
    #[test]
    fn admitted_input_and_actual_attempt_write_are_accepted_with_integrity_checks() {
        let mut files = MemoryFileStore::default();
        let input = files
            .put_bytes(b"input", "application/octet-stream")
            .unwrap();
        let written = files.put_bytes(b"exported patch", "text/plain").unwrap();
        let environment = Environment {
            own: Some(written.clone()),
        };
        let task = json!({"input":{"data":{"attachment":input}}});
        validate_public_artifact_references(&json!([input, written]), &task, &environment, &files)
            .unwrap();
        let mut changed = written.clone();
        changed["size_bytes"] = json!(0);
        assert_eq!(
            validate_public_artifact_references(&changed, &task, &environment, &files)
                .unwrap_err()
                .code,
            "OUTPUT_ARTIFACT_ACCESS_DENIED"
        );
    }
}
