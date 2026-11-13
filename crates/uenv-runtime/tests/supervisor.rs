use std::cell::Cell;
use std::cell::RefCell;
use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::rc::Rc;

use serde_json::Value;
use serde_json::json;
use uenv_common::ports::Cancellation;
use uenv_common::ports::Clock;
use uenv_common::ports::FileStore;
use uenv_common::test_support::MemoryFileStore;
use uenv_common::validation::seal_plan;
use uenv_common::validation::validate_result_for_plan;
use uenv_contracts::ContractSchema;
use uenv_runtime::ControlError;
use uenv_runtime::Result;
use uenv_runtime::ports::AgentHost;
use uenv_runtime::ports::Backend;
use uenv_runtime::ports::EnvironmentHost;
use uenv_runtime::ports::ModelProvider;
use uenv_runtime::ports::ScorerHost;
use uenv_runtime::ports::ScoringContext;
use uenv_runtime::ports::ToolHost;
use uenv_runtime::runtime::AgentRuntime;
use uenv_runtime::runtime::BudgetEnforcer;
use uenv_runtime::runtime::Usage;
use uenv_runtime::scoring::run_score;
use uenv_runtime::supervisor::EpisodeSupervisor;

struct FixedClock(Cell<u64>);

impl Clock for FixedClock {
    fn monotonic_ms(&self) -> u64 {
        self.0.get()
    }

    fn unix_time_ms(&self) -> u64 {
        self.0.get()
    }
}

type Lifecycle = Rc<RefCell<Vec<&'static str>>>;

fn mark(lifecycle: &Option<Lifecycle>, event: &'static str) {
    if let Some(lifecycle) = lifecycle {
        lifecycle.borrow_mut().push(event);
    }
}

fn hidden_tool() -> Value {
    json!({
        "name": "hidden",
        "implementation": {"id": "tools/hidden", "version": "1", "digest": format!("sha256:{}", "0".repeat(64))},
        "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}},
        "execution_scope": "agent_state",
        "required_capabilities": []
    })
}

#[derive(Default)]
struct BackendProbe {
    opened: bool,
    frozen: bool,
    closed: bool,
    open_timeout_ms: Option<u64>,
    freeze_timeout_ms: Option<u64>,
    lifecycle: Option<Lifecycle>,
}

impl Backend for BackendProbe {
    fn open(&mut self, _: &Value, _: Option<&Value>, _: bool, timeout_ms: u64) -> Result<Value> {
        mark(&self.lifecycle, "backend.open");
        self.opened = true;
        self.open_timeout_ms = Some(timeout_ms);
        Ok(json!({"session_id": "session-1", "backend": plan()["backend"]["implementation"]}))
    }

    fn freeze(&mut self, timeout_ms: u64) -> Result<()> {
        mark(&self.lifecycle, "backend.freeze");
        self.frozen = true;
        self.freeze_timeout_ms = Some(timeout_ms);
        Ok(())
    }

    fn scoring_sandbox(
        &mut self,
        _: &uenv_runtime::ports::ScoringSandboxRequest,
        _: u64,
    ) -> Result<Value> {
        Err(ControlError::new("TEST_EXECUTION_NOT_USED"))
    }

    fn close(&mut self) -> Result<()> {
        mark(&self.lifecycle, "backend.close");
        self.closed = true;
        Ok(())
    }
}

#[derive(Default)]
struct ToolHostProbe {
    actual_tools: Vec<Value>,
    frozen: bool,
    closed: bool,
    report_hidden_tool: bool,
    fail_call: bool,
    executions: usize,
    terminal_result: bool,
    prepare_timeout_ms: Option<u64>,
    freeze_timeout_ms: Option<u64>,
    lifecycle: Option<Lifecycle>,
}

impl ToolHost for ToolHostProbe {
    fn checkpoint_replay_safe(&mut self, _: u64) -> Result<bool> {
        Ok(true)
    }

    fn prepare(&mut self, tools: &[Value], _: &Value, timeout_ms: u64) -> Result<Vec<Value>> {
        mark(&self.lifecycle, "tools.prepare");
        self.prepare_timeout_ms = Some(timeout_ms);
        self.actual_tools = tools.to_vec();
        let mut tools = self.actual_tools.clone();
        if self.report_hidden_tool {
            tools.push(hidden_tool());
        }
        Ok(tools)
    }

    fn validate_call(&self, _: &Value, call: &Value) -> Result<()> {
        if !call["arguments"].is_object() || call["arguments"].get("invalid").is_some() {
            return Err(ControlError::new("INVALID_TOOL_ARGUMENTS"));
        }
        Ok(())
    }

    fn call_tool(&mut self, _: &Value, call: &Value) -> Result<Value> {
        self.executions += 1;
        if self.fail_call {
            return Err(ControlError::new("TOOL_PROCESS_FAILED"));
        }
        Ok(json!({
            "tool_call_id": call["tool_call_id"],
            "status": "ok",
            "observation": {"content": [{"kind": "text", "text": "ok"}], "terminated": self.terminal_result, "episode_truncated": false},
            "output_truncated": false
        }))
    }

    fn freeze(&mut self, timeout_ms: u64) -> Result<()> {
        mark(&self.lifecycle, "tools.freeze");
        self.frozen = true;
        self.freeze_timeout_ms = Some(timeout_ms);
        Ok(())
    }

    fn close(&mut self) -> Result<()> {
        if self.closed {
            return Ok(());
        }
        mark(&self.lifecycle, "tools.close");
        self.closed = true;
        Ok(())
    }
}

#[derive(Default)]
struct ModelProbe {
    requests: Vec<Value>,
    wrong_identity: bool,
    length_limited: bool,
}

impl ModelProvider for ModelProbe {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.requests.push(request.clone());
        Ok(json!({
            "generation_id": request["generation_id"],
            "model_id": if self.wrong_identity { json!("wrong-model") } else { request["model"]["model_id"].clone() },
            "source": request["model"]["source"],
            "tools_enabled": request["enable_tools"],
            "messages": request["messages"],
            "response": [{"kind": "text", "text": "5"}],
            "output_token_count": 1,
            "input_token_ids": [1, 2],
            "output_token_ids": [3],
            "finish_reason": if self.length_limited { "length" } else { "stop" },
            "duration_ms": 1
        }))
    }
}

#[derive(Default)]
struct AgentProbe {
    closed: bool,
    report_hidden_tool: bool,
    prepare_timeout_ms: Option<u64>,
    run_timeout_ms: Option<u64>,
    lifecycle: Option<Lifecycle>,
    finish_at: Option<(Rc<Cell<u64>>, u64)>,
    claim_environment_terminal: bool,
}

impl AgentHost for AgentProbe {
    fn prepare(
        &mut self,
        _: &Value,
        tools: &[Value],
        _: &str,
        timeout_ms: u64,
    ) -> Result<Vec<Value>> {
        mark(&self.lifecycle, "agent.prepare");
        self.prepare_timeout_ms = Some(timeout_ms);
        let mut visible_tools = tools.to_vec();
        if self.report_hidden_tool {
            visible_tools.push(hidden_tool());
        }
        Ok(visible_tools)
    }

    fn run_agent(
        &mut self,
        _: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        timeout_ms: u64,
    ) -> Result<Value> {
        mark(&self.lifecycle, "agent.run");
        self.run_timeout_ms = Some(timeout_ms);
        let generation = runtime.generate(&json!([{
            "role": "user",
            "content": observation["content"]
        }]))?;
        if let Some((clock, finish_at)) = &self.finish_at {
            clock.set(*finish_at);
        }
        if self.claim_environment_terminal {
            return Ok(
                json!({"final_answer": generation["response"], "termination_reason": "environment_terminal"}),
            );
        }
        Ok(generation["response"].clone())
    }

    fn close(&mut self) -> Result<()> {
        if self.closed {
            return Ok(());
        }
        mark(&self.lifecycle, "agent.close");
        self.closed = true;
        Ok(())
    }
}

#[derive(Default)]
struct EnvironmentProbe {
    collected_answer: Option<Value>,
    finalize_calls: usize,
    readable_artifacts: Vec<Value>,
    closed: bool,
    reset_terminal: bool,
    reset_truncated: bool,
    structured_observation: bool,
    prepare_timeout_ms: Option<u64>,
    reset_timeout_ms: Option<u64>,
    lifecycle: Option<Lifecycle>,
}

impl EnvironmentHost for EnvironmentProbe {
    fn finalize(&mut self, answer: &Value, ms: u64) -> Result<Value> {
        assert!(ms > 0);
        self.finalize_calls += 1;
        Ok(self
            .collected_answer
            .clone()
            .unwrap_or_else(|| answer.clone()))
    }
    fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
        Ok(self.readable_artifacts.contains(reference))
    }
    fn prepare(&mut self, _: &Value, _: &Value, timeout_ms: u64) -> Result<()> {
        mark(&self.lifecycle, "environment.prepare");
        self.prepare_timeout_ms = Some(timeout_ms);
        Ok(())
    }

    fn reset(&mut self, _: &Value, _: u64, timeout_ms: u64) -> Result<Value> {
        mark(&self.lifecycle, "environment.reset");
        self.reset_timeout_ms = Some(timeout_ms);
        let mut observation = json!({"content": [{"kind": "text", "text": "2+3?"}],
            "terminated": self.reset_terminal, "episode_truncated": self.reset_truncated});
        if self.structured_observation {
            observation["content"].as_array_mut().unwrap().push(json!({
                "kind": "structured", "structured": {
                    "schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}
                }
            }));
        }
        Ok(observation)
    }

    fn close(&mut self) -> Result<()> {
        if self.closed {
            return Ok(());
        }
        mark(&self.lifecycle, "environment.close");
        self.closed = true;
        Ok(())
    }
}

#[derive(Default)]
struct ScorerProbe {
    process_score_case: Option<&'static str>,
    calls: usize,
    saw_private_data: bool,
    final_answer: Value,
    trajectory_root_is_manifest: bool,
    closed: bool,
    lifecycle: Option<Lifecycle>,
}

impl ScorerHost for ScorerProbe {
    fn score(
        &mut self,
        _: &Value,
        request: &Value,
        context: &mut dyn ScoringContext,
    ) -> Result<Value> {
        mark(&self.lifecycle, "scorer.score");
        self.calls += 1;
        self.saw_private_data = request.get("private_data").is_some();
        self.final_answer = request["final_answer"].clone();
        assert!(request.get("final_answer").unwrap().is_array());
        assert!(request.get("artifacts").is_none());
        assert!(request.get("state").is_none());
        assert!(request.get("outcome").is_none());
        let bytes = context.read_artifact(&request["trajectory_ref"])?;
        let root: Value = serde_json::from_slice(&bytes).unwrap();
        self.trajectory_root_is_manifest = root.get("event_segments").is_some();
        let mut result = json!({
            "success": true,
            "metrics": [{"name": "accuracy", "value": 1.0, "unit": "ratio", "direction": "higher"}],
            "reward": 1.0,
            "evidence": []
        });
        if let Some(case) = self.process_score_case {
            let bytes = context.read_artifact(&root["event_segments"][0])?;
            let events: Vec<Value> = String::from_utf8(bytes)
                .unwrap()
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            let generation = events
                .iter()
                .find(|event| event["kind"] == "generation")
                .unwrap();
            let mut item =
                json!({"generation_id": generation["payload"]["generation_id"], "reward": -0.25});
            match case {
                "unknown" => item["generation_id"] = json!("other-attempt/generation-1"),
                "null" => item["reward"] = Value::Null,
                "extra" => item["step"] = json!(1),
                _ => (),
            }
            result["generation_rewards"] = if case == "duplicate" {
                json!([item.clone(), item])
            } else {
                json!([item])
            };
        }
        Ok(result)
    }

    fn close(&mut self) -> Result<()> {
        mark(&self.lifecycle, "scorer.close");
        self.closed = true;
        Ok(())
    }
}

fn plan() -> Value {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    serde_json::from_slice(
        &fs::read(root.join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"))
            .unwrap(),
    )
    .unwrap()
}

fn capabilities(plan: &Value) -> BTreeSet<String> {
    plan["required_capabilities"]
        .as_array()
        .unwrap()
        .iter()
        .map(|value| value.as_str().unwrap().to_owned())
        .collect()
}

fn dispatch(plan: &Value) -> Value {
    let deadline_at_ms = plan["deadline_at_ms"].as_u64().unwrap();
    let remaining_timeout_ms = deadline_at_ms - 1_800_000_000_100u64;
    json!({
        "plan": plan,
        "lease": {
            "lease_id": "lease-1",
            "epoch": 1,
            "expires_at_ms": deadline_at_ms,
            "token": "test-token"
        },
        "remaining_timeout_ms": remaining_timeout_ms,
        "consumed_usage": {
            "generation_count": 0,
            "tool_call_count": 0,

            "output_token_count": 0
        }
    })
}

#[test]
fn supervisor_runs_one_uniform_path_and_completes_system_fields() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let lifecycle = Rc::new(RefCell::new(Vec::new()));
    let mut agent = AgentProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut environment = EnvironmentProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut scorer = ScorerProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut backend = BackendProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut tools = ToolHostProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();

    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();

    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["score"]["status"], "ok");
    assert_eq!(result["score"]["reward"], 1.0);
    assert_eq!(result["score"]["scorer"], plan["dataset_package"]);
    assert_eq!(scorer.calls, 1);
    assert!(result.get("state").is_none());
    assert!(result.get("private_data").is_none());
    assert!(result.get("outcome").is_none());
    assert_eq!(
        result["final_answer"],
        json!([{"kind": "text", "text": "5"}])
    );
    assert_eq!(result["termination_reason"], "final_answer");
    assert!(scorer.saw_private_data);
    assert!(scorer.trajectory_root_is_manifest);
    assert!(scorer.closed);
    assert!(agent.closed && environment.closed && backend.closed && tools.closed);
    assert!(backend.frozen && tools.frozen);
    assert!(
        [
            backend.open_timeout_ms,
            backend.freeze_timeout_ms,
            tools.prepare_timeout_ms,
            tools.freeze_timeout_ms,
            agent.prepare_timeout_ms,
            agent.run_timeout_ms,
            environment.prepare_timeout_ms,
            environment.reset_timeout_ms,
        ]
        .into_iter()
        .all(|timeout| timeout.is_some_and(|value| value > 0))
    );
    assert_eq!(
        lifecycle.borrow().as_slice(),
        [
            "backend.open",
            "environment.prepare",
            "tools.prepare",
            "agent.prepare",
            "environment.reset",
            "agent.run",
            "tools.freeze",
            "agent.close",
            "tools.close",
            "environment.close",
            "backend.freeze",
            "scorer.score",
            "scorer.close",
            "backend.close",
        ]
    );
    assert_eq!(model.requests.len(), 1);
    assert_eq!(model.requests[0]["model"], plan["model"]);
    assert_eq!(model.requests[0]["remaining_timeout_ms"], 299_900);

    let manifest_bytes = artifacts.read(&result["trajectory_ref"]).unwrap();
    let manifest: Value = serde_json::from_slice(&manifest_bytes).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
    let events_bytes = artifacts.read(&manifest["event_segments"][0]).unwrap();
    assert_eq!(
        manifest["event_segments"][0]["media_type"],
        "application/x-ndjson"
    );
    let events: Vec<Value> = std::str::from_utf8(&events_bytes)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let text = serde_json::to_string(&events).unwrap();
    assert!(!text.contains("private_data"));
    let sequences: Vec<u64> = events
        .iter()
        .map(|event| event["sequence"].as_u64().unwrap())
        .collect();
    assert_eq!(sequences, (0..sequences.len() as u64).collect::<Vec<_>>());
}

struct SteppingAgent;

impl AgentHost for SteppingAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }

    fn run_agent(
        &mut self,
        _: &Value,
        _: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let generation = runtime.generate(&json!([{"role":"user","content":[]}]))?;
        Ok(generation["response"].clone())
    }

    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

struct ToolCallingAgent;

struct ToolGateAgent;

impl AgentHost for ToolGateAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }
    fn run_agent(
        &mut self,
        _: &Value,
        _: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let event = runtime.generate(&json!([{"role":"user","content":[]}]))?;
        let call = event["tool_calls"][0].clone();
        let mut invalid = call.clone();
        invalid["arguments"] = json!({"invalid":true});
        assert_eq!(
            runtime.step(&invalid).unwrap_err().code,
            "TOOL_CALL_CHANGED"
        );
        assert_eq!(runtime.usage().tool_call_count, 0);
        runtime.step(&call)?;
        assert_eq!(runtime.usage().tool_call_count, 1);
        if runtime.observation()["terminated"] == true {
            assert_eq!(
                runtime.step(&call).unwrap_err().code,
                "ENVIRONMENT_ALREADY_FINISHED"
            );
            assert_eq!(
                runtime.generate(&json!([])).unwrap_err().code,
                "ENVIRONMENT_ALREADY_FINISHED"
            );
        } else {
            assert_eq!(
                runtime.step(&call).unwrap_err().code,
                "DUPLICATE_TOOL_CALL_ID"
            );
            let mut another = call;
            another["tool_call_id"] = json!("second-call");
            assert_eq!(
                runtime.step(&another).unwrap_err().code,
                "TOOL_CALL_NOT_GENERATED"
            );
        }
        Ok(json!([]))
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn native_and_python_bindings_use_one_step_budget_and_event_pair() {
    for native in [false, true] {
        for terminal in [false, true] {
            let schema = ContractSchema::bundled();
            let mut plan = plan_with_test_tool();
            if native {
                let owner = plan["agent"]["implementation"].clone();
                plan["tools"][0]["native_agent"] = owner.clone();
                plan["tools"][0]["implementation"]["version"] = owner["version"].clone();
                plan["tools"][0]["implementation"]["digest"] = owner["digest"].clone();
            }
            let plan = seal_plan(&plan).unwrap();
            let clock = FixedClock(Cell::new(1_800_000_000_100));
            let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
            let mut agent = ToolGateAgent;
            let mut environment = EnvironmentProbe::default();
            let mut scorer = ScorerProbe::default();
            let mut backend = BackendProbe::default();
            let mut tools = ToolHostProbe {
                terminal_result: terminal,
                ..Default::default()
            };
            let mut model = ToolCallingModel::default();
            let mut artifacts = MemoryFileStore::default();
            let result = supervisor
                .execute(
                    &dispatch(&plan),
                    &mut agent,
                    &mut environment,
                    Some(&mut scorer),
                    &mut backend,
                    &mut tools,
                    &mut model,
                    &mut artifacts,
                )
                .unwrap();
            assert_eq!(result["execution_status"], "completed", "{result}");
            assert_eq!(result["usage"]["tool_call_count"], 1);
            assert_eq!(tools.executions, 1);
            let manifest: Value =
                serde_json::from_slice(&artifacts.read(&result["trajectory_ref"]).unwrap())
                    .unwrap();
            let events = artifacts.read(&manifest["event_segments"][0]).unwrap();
            let events: Vec<Value> = std::str::from_utf8(&events)
                .unwrap()
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            assert_eq!(
                events.iter().filter(|e| e["kind"] == "tool_call").count(),
                1
            );
            assert_eq!(
                events.iter().filter(|e| e["kind"] == "tool_result").count(),
                1
            );
        }
    }
}

impl AgentHost for ToolCallingAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }

    fn run_agent(
        &mut self,
        _: &Value,
        _: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let generation = runtime.generate(&json!([{
            "role": "user",
            "content": [{"kind": "text", "text": "use the selected tool"}]
        }]))?;
        runtime.step(&generation["tool_calls"][0])?;
        unreachable!()
    }

    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

fn plan_with_test_tool() -> Value {
    let mut changed = plan();
    changed["limits"]["max_tool_calls"] = json!(1);
    changed["tools"] = json!([{
        "name": "test_tool",
        "implementation": {
            "id": "tools/test",
            "version": "1",
            "digest": format!("sha256:{}", "2".repeat(64))
        },
        "config": {
            "schema_ref": "uenv://schemas/vnext/ToolConfig",
            "data": {"timeout_ms": 1_000, "max_preview_bytes": 1024}
        },
        "execution_scope": "sandbox",
        "required_capabilities": []
    }]);
    seal_plan(&changed).unwrap()
}

#[test]
fn local_step_is_admitted_once_and_incomplete_or_late_calls_cannot_succeed() {
    for late in [false, true] {
        let p = plan_with_test_tool();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let mut budget = BudgetEnforcer::from_dispatch(&dispatch(&p), &clock).unwrap();
        let mut trajectory =
            uenv_runtime::runtime::TrajectoryWriter::from_plan(&p, &schema).unwrap();
        let mut tools = ToolHostProbe::default();
        let mut model = ToolCallingModel::default();
        let observation = json!({"content":[],"terminated":false,"episode_truncated":false});
        let mut runtime = AgentRuntime::new(
            &p,
            &schema,
            &clock,
            &uenv_common::ports::NEVER_CANCELLED,
            &mut tools,
            &mut model,
            &mut budget,
            &mut trajectory,
            &observation,
        )
        .unwrap();
        let messages = json!([{"role":"user","content":[{"kind":"text","text":"test"}]}]);
        let generation = runtime.generate(&messages).unwrap();
        let call = &generation["tool_calls"][0];
        let admitted = runtime.begin_step(call).unwrap();
        assert_eq!(admitted["call"]["tool_call_id"], call["tool_call_id"]);
        assert_eq!(runtime.usage().tool_call_count, 1);
        assert_eq!(
            runtime.begin_step(call).unwrap_err().code,
            "TOOL_CALL_IN_PROGRESS"
        );
        assert_eq!(
            runtime.generate(&messages).unwrap_err().code,
            "TOOL_CALL_IN_PROGRESS"
        );
        assert!(runtime.require_no_pending_tool().is_err());
        let reply = json!({"tool_call_id":call["tool_call_id"],"status":"ok",
            "observation":observation,"output_truncated":false});
        if late {
            clock.0.set(clock.0.get() + 1001);
            assert_eq!(runtime.check_rpc_active().unwrap_err().code, "TOOL_TIMEOUT");
            assert_eq!(
                runtime.complete_step(&reply).unwrap_err().code,
                "TOOL_TIMEOUT"
            );
        } else {
            assert_eq!(runtime.complete_step(&reply).unwrap(), reply);
            assert_eq!(
                runtime.complete_step(&reply).unwrap_err().code,
                "TOOL_CALL_NOT_ADMITTED"
            );
        }
        assert_eq!(runtime.usage().tool_call_count, 1);
        drop(runtime);
        let mut files = MemoryFileStore::default();
        let reference = trajectory.seal(clock.unix_time_ms(), &mut files).unwrap();
        let manifest: Value = serde_json::from_slice(&files.read(&reference).unwrap()).unwrap();
        assert_eq!(
            manifest["trajectory_status"],
            if late {
                "final_partial"
            } else {
                "final_complete"
            }
        );
        assert_eq!(tools.executions, 0, "Worker must not execute a second copy");
    }
}

#[test]
fn finalization_and_scoring_use_the_reserve_without_extending_the_deadline() {
    struct SharedClock(Rc<Cell<u64>>);
    impl Clock for SharedClock {
        fn monotonic_ms(&self) -> u64 {
            self.0.get()
        }
        fn unix_time_ms(&self) -> u64 {
            self.0.get()
        }
    }
    let schema = ContractSchema::bundled();
    let plan = plan();
    let now = Rc::new(Cell::new(1_800_000_000_100));
    let clock = SharedClock(now.clone());
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    let reserve = plan["limits"]["finalize_reserve_ms"].as_u64().unwrap();
    let request = dispatch(&plan);
    let budget = BudgetEnforcer::from_dispatch(&request, &clock).unwrap();
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe {
        finish_at: Some((now.clone(), deadline - reserve)),
        ..Default::default()
    };
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &request,
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["termination_reason"], "budget_exhausted");
    assert_eq!(scorer.calls, 1);
    now.set(deadline);
    assert_eq!(budget.finalize_deadline_ms(), deadline);
    assert_eq!(
        budget.remaining_finalize_ms(&clock).unwrap_err().code,
        "EPISODE_TIMEOUT"
    );
}

#[test]
fn direct_answer_uses_generation_without_a_synthetic_action() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = SteppingAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();

    let retry_dispatch = dispatch(&plan);
    let result = supervisor
        .execute(
            &retry_dispatch,
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["usage"]["tool_call_count"], 0);
    assert_eq!(result["usage"]["generation_count"], 1);

    let manifest: Value =
        serde_json::from_slice(&artifacts.read(&result["trajectory_ref"]).unwrap()).unwrap();
    let events = artifacts.read(&manifest["event_segments"][0]).unwrap();
    let events = std::str::from_utf8(&events).unwrap();
    assert!(!events.contains("environment_transition"));
    assert!(events.contains("generation"));
}

#[test]
fn failed_tool_call_still_records_a_paired_result() {
    let schema = ContractSchema::bundled();
    let plan = plan_with_test_tool();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = ToolCallingAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe {
        fail_call: true,
        ..Default::default()
    };
    let mut model = ToolCallingModel::default();
    let mut artifacts = MemoryFileStore::default();

    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert_eq!(result["error"]["code"], "TOOL_PROCESS_FAILED");
    assert_eq!(result["error"]["phase"], "tool");
    assert_eq!(result["error"]["operation_id"], "model-call-1");

    let manifest: Value =
        serde_json::from_slice(&artifacts.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_partial");
    let events = artifacts.read(&manifest["event_segments"][0]).unwrap();
    let events: Vec<Value> = std::str::from_utf8(&events)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let tool_call = events
        .iter()
        .find(|event| event["kind"] == "tool_call")
        .unwrap();
    let tool_result = events
        .iter()
        .find(|event| event["kind"] == "tool_result")
        .unwrap();
    assert_eq!(
        tool_call["payload"]["tool_call_id"],
        tool_result["payload"]["tool_call_id"]
    );
    assert_eq!(tool_result["payload"]["status"], "error");
    assert_eq!(
        tool_result["payload"]["error"]["operation_id"],
        "model-call-1"
    );
}

struct FailingModel;

impl ModelProvider for FailingModel {
    fn generate(&mut self, _: &Value) -> Result<Value> {
        Err(ControlError::retryable("MODEL_TRANSPORT_UNAVAILABLE"))
    }
}

#[test]
fn accepted_model_failure_has_explicit_phase_operation_and_retryability() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(10_000));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = FailingModel;
    let mut artifacts = MemoryFileStore::default();

    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert_eq!(result["error"]["phase"], "model");
    assert_eq!(result["error"]["retryable"], true);
    assert_eq!(
        result["error"]["operation_id"],
        format!(
            "{}:{}:generation:0",
            plan["episode_id"].as_str().unwrap(),
            plan["attempt_id"].as_u64().unwrap()
        )
    );
    assert_eq!(result["usage"]["generation_count"], 1);
}

struct ForgingScorer;

impl ScorerHost for ForgingScorer {
    fn score(&mut self, _: &Value, _: &Value, _: &mut dyn ScoringContext) -> Result<Value> {
        Ok(json!({
            "status": "ok",
            "success": true,
            "metrics": [],
            "reward": 1.0,
            "evidence": [],
            "scorer": {"id": "forged", "version": "1", "digest": format!("sha256:{}", "0".repeat(64))}
        }))
    }

    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

struct NoServices;

impl ScoringContext for NoServices {
    fn scoring_sandbox(&mut self, _: &uenv_runtime::ports::ScoringSandboxRequest) -> Result<Value> {
        unreachable!()
    }
    fn read_artifact(&self, _: &Value) -> Result<Vec<u8>> {
        unreachable!()
    }
    fn remaining_timeout_ms(&self) -> Result<u64> {
        Ok(1000)
    }
}

struct TimedOutServices;

impl ScoringContext for TimedOutServices {
    fn scoring_sandbox(&mut self, _: &uenv_runtime::ports::ScoringSandboxRequest) -> Result<Value> {
        unreachable!()
    }
    fn read_artifact(&self, _: &Value) -> Result<Vec<u8>> {
        unreachable!()
    }
    fn remaining_timeout_ms(&self) -> Result<u64> {
        Err(ControlError::new("SCORER_TIMEOUT"))
    }
}

#[test]
fn scorer_timeout_is_not_relabelled_as_generic_failure() {
    let plan = plan();
    let request = json!({
        "task": plan["task"],
        "final_answer": [],
        "trajectory_ref": {"uri": "memory://x", "digest": format!("sha256:{}", "0".repeat(64)), "size_bytes": 0, "media_type": "application/json"},
        "private_data": plan["private_data"]
    });
    let score = run_score(
        &ContractSchema::bundled(),
        &mut ScorerProbe::default(),
        &plan["dataset_package"],
        &request,
        &mut TimedOutServices,
    );
    assert_eq!(score["status"], "error");
    assert_eq!(score["error"]["code"], "SCORER_TIMEOUT");
}

#[test]
fn scorer_cannot_set_system_owned_fields() {
    let plan = plan();
    let request = json!({
        "task": plan["task"],
        "final_answer": [],
        "trajectory_ref": {"uri": "memory://x", "digest": format!("sha256:{}", "0".repeat(64)), "size_bytes": 0, "media_type": "application/json"},
        "private_data": plan["private_data"]
    });
    let score = run_score(
        &ContractSchema::bundled(),
        &mut ForgingScorer,
        &plan["dataset_package"],
        &request,
        &mut NoServices,
    );
    assert_eq!(score["status"], "error");
    assert_eq!(score["reward"], Value::Null);
    assert_eq!(score["scorer"], plan["dataset_package"]);
}

#[test]
fn finalize_reserve_and_call_limits_are_enforced_in_rust() {
    let plan = plan();
    let clock = FixedClock(Cell::new(10_000));
    let mut reserve_dispatch = dispatch(&plan);
    reserve_dispatch["remaining_timeout_ms"] = plan["limits"]["finalize_reserve_ms"].clone();
    let mut budget = BudgetEnforcer::from_dispatch(&reserve_dispatch, &clock).unwrap();
    assert_eq!(
        budget.begin_model(&clock, 1).unwrap_err().code,
        "FINALIZE_RESERVE_REACHED"
    );

    let mut plan = plan;
    plan["limits"]["max_generations"] = json!(1);
    let initial_dispatch = dispatch(&plan);
    let mut budget = BudgetEnforcer::from_dispatch(&initial_dispatch, &clock).unwrap();
    budget.begin_model(&clock, 1).unwrap();
    budget.finish_model(1, 1).unwrap();
    assert_eq!(
        budget.begin_model(&clock, 1).unwrap_err().code,
        "GENERATION_LIMIT"
    );

    let mut retry_dispatch = dispatch(&plan);
    retry_dispatch["consumed_usage"] = Usage {
        generation_count: 1,
        ..Usage::default()
    }
    .to_value();
    let mut budget = BudgetEnforcer::from_dispatch(&retry_dispatch, &clock).unwrap();
    assert_eq!(
        budget.begin_model(&clock, 1).unwrap_err().code,
        "GENERATION_LIMIT"
    );
}

#[test]
fn checkpoint_usage_never_refunds_prior_reservations_or_cross_attempt_usage() {
    let mut plan = plan();
    plan["limits"]["max_generations"] = json!(2);
    plan["limits"]["max_total_output_tokens"] = json!(2048);
    let clock = FixedClock(Cell::new(10000));
    let mut prior = dispatch(&plan);
    prior["consumed_usage"] =
        json!({"generation_count":2,"tool_call_count":0,"output_token_count":1027});
    let mut budget = BudgetEnforcer::from_dispatch(&prior, &clock).unwrap();
    budget
        .restore_usage(&json!({"generation_count":1,"tool_call_count":0,"output_token_count":3}))
        .unwrap();
    assert_eq!(budget.usage().generation_count, 2);
    assert_eq!(budget.usage().output_token_count, 1027);
    assert_eq!(
        budget.begin_model(&clock, 1024).unwrap_err().code,
        "GENERATION_LIMIT"
    );
}

struct FailingScorer {
    closed: bool,
}

impl ScorerHost for FailingScorer {
    fn score(&mut self, _: &Value, _: &Value, _: &mut dyn ScoringContext) -> Result<Value> {
        Err(ControlError::new("SCORER_PROCESS_CRASH"))
    }

    fn close(&mut self) -> Result<()> {
        self.closed = true;
        Ok(())
    }
}

#[test]
fn scorer_failure_keeps_the_final_answer_and_error_score() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = FailingScorer { closed: false };
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();

    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert!(result.get("final_answer").is_some());
    assert_eq!(result["score"]["status"], "error");
    assert_eq!(result["score"]["error"]["code"], "SCORER_FAILED");
    assert!(scorer.closed);
}

struct FailingEnvironment {
    closed: bool,
}

impl EnvironmentHost for FailingEnvironment {
    fn prepare(&mut self, _: &Value, _: &Value, _: u64) -> Result<()> {
        Ok(())
    }
    fn reset(&mut self, _: &Value, _: u64, _: u64) -> Result<Value> {
        Err(ControlError::new("RESET_FAILED"))
    }

    fn close(&mut self) -> Result<()> {
        self.closed = true;
        Ok(())
    }
}

#[test]
fn environment_failure_still_closes_both_hosts_and_backend() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = FailingEnvironment { closed: false };
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert!(agent.closed && environment.closed && backend.closed && tools.closed);
    assert_eq!(scorer.calls, 0);
    let manifest_bytes = artifacts.read(&result["trajectory_ref"]).unwrap();
    let manifest: Value = serde_json::from_slice(&manifest_bytes).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
}

#[test]
fn tool_probe_failure_after_open_closes_all_started_resources() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe {
        report_hidden_tool: true,
        ..Default::default()
    };
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert!(backend.opened && backend.closed);
    assert!(agent.closed && environment.closed && tools.closed);
    assert_eq!(scorer.calls, 0);
}

#[test]
fn agent_visible_tool_mismatch_closes_all_started_resources() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe {
        report_hidden_tool: true,
        ..Default::default()
    };
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert!(backend.opened && backend.closed);
    assert!(agent.closed && environment.closed && tools.closed);
    assert_eq!(scorer.calls, 0);
}

struct ToggleCancellation(Rc<Cell<bool>>);

impl Cancellation for ToggleCancellation {
    fn is_cancelled(&self) -> bool {
        self.0.get()
    }
}

struct CancellingEnvironment {
    cancelled: Rc<Cell<bool>>,
    closed: bool,
}

impl EnvironmentHost for CancellingEnvironment {
    fn prepare(&mut self, _: &Value, _: &Value, _: u64) -> Result<()> {
        Ok(())
    }
    fn reset(&mut self, _: &Value, _: u64, _: u64) -> Result<Value> {
        self.cancelled.set(true);
        Ok(json!({"content": [], "terminated": false, "episode_truncated": false}))
    }

    fn close(&mut self) -> Result<()> {
        self.closed = true;
        Ok(())
    }
}

#[test]
fn cancellation_after_open_uses_the_same_cleanup_path() {
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let flag = Rc::new(Cell::new(false));
    let cancellation = ToggleCancellation(flag.clone());
    let supervisor =
        EpisodeSupervisor::with_cancellation(&schema, &clock, &cancellation, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = CancellingEnvironment {
        cancelled: flag,
        closed: false,
    };
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "cancelled");
    assert!(agent.closed && environment.closed && backend.closed && tools.closed);
    assert_eq!(scorer.calls, 0);
}

#[test]
fn collection_uses_the_same_lifecycle_with_optional_scoring() {
    let schema = ContractSchema::bundled();
    for scored in [false, true] {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let name = if scored {
            "gsm8k_collection_scored"
        } else {
            "gsm8k_collection"
        };
        let plan: Value = serde_json::from_slice(
            &fs::read(root.join(format!(
                "tests/fixtures/contracts/episodes/{name}/execution_plan.json"
            )))
            .unwrap(),
        )
        .unwrap();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut agent = AgentProbe::default();
        let mut environment = EnvironmentProbe::default();
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut model = ModelProbe::default();
        let mut artifacts = MemoryFileStore::default();
        let host = if scored {
            Some(&mut scorer as &mut dyn ScorerHost)
        } else {
            None
        };
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut agent,
                &mut environment,
                host,
                &mut backend,
                &mut tools,
                &mut model,
                &mut artifacts,
            )
            .unwrap();
        assert_eq!(result["execution_status"], "completed");
        assert_eq!(result.get("score").is_some(), scored);
        assert_eq!(scorer.calls, usize::from(scored));
        assert_eq!(scorer.closed, scored);
        assert!(result.get("final_answer").is_some());
        assert!(agent.closed && environment.closed && tools.closed && backend.closed);
        assert!(backend.frozen && tools.frozen);
        let manifest: Value =
            serde_json::from_slice(&artifacts.read(&result["trajectory_ref"]).unwrap()).unwrap();
        assert_eq!(manifest["trajectory_status"], "final_complete");
        let mut events = Vec::<Value>::new();
        for segment in manifest["event_segments"].as_array().unwrap() {
            let bytes = artifacts.read(segment).unwrap();
            for line in std::str::from_utf8(&bytes).unwrap().lines() {
                events.push(serde_json::from_str(line).unwrap());
            }
        }
        assert_eq!(
            events.iter().filter(|e| e["kind"] == "score").count(),
            usize::from(scored)
        );
        assert_eq!(
            events
                .iter()
                .filter(|e| e.pointer("/payload/phase") == Some(&json!("scoring")))
                .count(),
            usize::from(scored)
        );
        assert!(events.iter().any(|e| e["kind"] == "generation"));
        assert_eq!(events.last().unwrap()["kind"], "terminal");
        let mut invalid = result.clone();
        if scored {
            invalid.as_object_mut().unwrap().remove("score");
            assert_eq!(
                validate_result_for_plan(&invalid, &plan, &schema)
                    .unwrap_err()
                    .code,
                "MISSING_SUCCESSFUL_SCORE"
            );
        } else {
            invalid["score"] = json!({"reward": 0});
            assert_eq!(
                validate_result_for_plan(&invalid, &plan, &schema)
                    .unwrap_err()
                    .code,
                "UNEXPECTED_SCORE"
            );
        }
    }
}

#[test]
fn collection_scoring_failure_preserves_trace_and_is_not_success() {
    let schema = ContractSchema::bundled();
    let mut plan = plan();
    plan["purpose"] = json!("trajectory_collection");
    let plan = seal_plan(&plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = AgentProbe::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = FailingScorer { closed: false };
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert_eq!(result["score"]["status"], "error");
    assert!(result["score"]["reward"].is_null());
    assert!(result.get("final_answer").is_some());
    let manifest: Value =
        serde_json::from_slice(&artifacts.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
    assert!(scorer.closed && backend.closed);
}

#[derive(Default)]
struct ToolCallingModel {
    requests: Vec<Value>,
    unselected: bool,
}

impl ModelProvider for ToolCallingModel {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.requests.push(request.clone());
        let mut event = json!({
            "generation_id": request["generation_id"], "model_id": request["model"]["model_id"],
            "source": request["model"]["source"], "messages": request["messages"],
            "response": [], "output_token_count": 1, "finish_reason": "tool_calls", "duration_ms": 1,
        });
        if self.requests.len() == 1 {
            let tool = &request["tools"][0];
            event["tool_calls"] = json!([{
                "tool_call_id": "model-call-1", "generation_id": request["generation_id"],
                "name": if self.unselected { json!("unselected") } else { tool["name"].clone() },
                "implementation": tool["implementation"],
                "arguments": {},
                "timeout_ms": 1000,
            }]);
        } else {
            event["response"] = json!([{"kind": "text", "text": "done"}]);
            event["finish_reason"] = json!("stop");
        }
        Ok(event)
    }
}

#[derive(Default)]
struct RecoverableProposalModel {
    requests: Vec<Value>,
}
impl ModelProvider for RecoverableProposalModel {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.requests.push(request.clone());
        let mut event = json!({
            "generation_id": request["generation_id"], "model_id": request["model"]["model_id"],
            "source": request["model"]["source"], "messages": request["messages"],
            "response": [], "output_token_count": 1, "finish_reason": "tool_calls", "duration_ms": 1,
            "input_token_ids": [1, 2], "output_token_ids": [42], "output_logprobs": [-0.5],
            "loss_mask": [1], "parameter_version": 7,
        });
        let mut call = json!({"tool_call_id":format!("proposal-{}",self.requests.len()),
            "generation_id":request["generation_id"], "name":"unselected", "arguments":{}});
        if self.requests.len() == 2 {
            call["name"] = request["tools"][0]["name"].clone();
            call["implementation"] = request["tools"][0]["implementation"].clone();
            call["timeout_ms"] = json!(1000);
        }
        if self.requests.len() < 3 {
            event["tool_calls"] = json!([call]);
        } else {
            event["finish_reason"] = json!("stop");
            event["response"] = json!([{"kind":"text","text":"done"}]);
        }
        Ok(event)
    }
}
struct RecoverableProposalAgent;
impl AgentHost for RecoverableProposalAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }
    fn run_agent(
        &mut self,
        _: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let mut messages = json!([{"role":"user","content":observation["content"]}]);
        let first = runtime.generate(&messages)?;
        let call = &first["tool_calls"][0];
        assert!(call.get("implementation").is_none() && call.get("timeout_ms").is_none());
        assert_eq!(runtime.usage().generation_count, 1);
        assert_eq!(runtime.usage().output_token_count, 1);
        assert_eq!(runtime.usage().tool_call_count, 0);
        assert_eq!(runtime.step(call).unwrap_err().code, "TOOL_NOT_SELECTED");
        let mut forged = call.clone();
        forged["implementation"] = json!({"id":"forged/tool","version":"1.0.0","digest":format!("sha256:{}","a".repeat(64))});
        forged["timeout_ms"] = json!(1000);
        assert_eq!(runtime.step(&forged).unwrap_err().code, "TOOL_CALL_CHANGED");
        assert_eq!(runtime.usage().tool_call_count, 0);
        messages.as_array_mut().unwrap().extend([
            json!({"role":"assistant","content":first["response"],"tool_calls":first["tool_calls"]}),
            json!({"role":"tool","tool_call_id":call["tool_call_id"],"content":[{"kind":"text","text":"Tool not selected"}]}),
        ]);
        let second = runtime.generate(&messages)?;
        let result = runtime.step(&second["tool_calls"][0])?;
        messages.as_array_mut().unwrap().extend([
            json!({"role":"assistant","content":second["response"],"tool_calls":second["tool_calls"]}),
            json!({"role":"tool","tool_call_id":result["tool_call_id"],"content":result["observation"]["content"]}),
        ]);
        let third = runtime.generate(&messages)?;
        assert_eq!(runtime.usage().generation_count, 3);
        assert_eq!(runtime.usage().output_token_count, 3);
        assert_eq!(runtime.usage().tool_call_count, 1);
        Ok(third["response"].clone())
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}
#[test]
fn unknown_model_proposals_settle_tokens_but_cannot_authorize_tool_execution() {
    let schema = ContractSchema::bundled();
    let mut plan = plan_with_test_tool();
    plan["limits"]["max_generations"] = json!(3);
    let plan = seal_plan(&plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut agent = RecoverableProposalAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = RecoverableProposalModel::default();
    let mut files = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["usage"]["generation_count"], 3);
    assert_eq!(result["usage"]["output_token_count"], 3);
    assert_eq!(result["usage"]["tool_call_count"], 1);
    assert_eq!(scorer.calls, 1);
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
    let mut generations = Vec::new();
    for segment in manifest["event_segments"].as_array().unwrap() {
        let bytes = files.read(segment).unwrap();
        for line in std::str::from_utf8(&bytes).unwrap().lines() {
            let e: Value = serde_json::from_str(line).unwrap();
            if e["kind"] == "generation" {
                generations.push(e["payload"].clone());
            }
            if e["kind"] == "tool_call" {
                assert!(e["payload"]["implementation"].is_object());
            }
        }
    }
    assert_eq!(generations.len(), 3);
    for event in &generations {
        assert_eq!(event["output_token_ids"], json!([42]));
        assert_eq!(event["output_logprobs"], json!([-0.5]));
        assert_eq!(event["loss_mask"], json!([1]));
        assert_eq!(event["parameter_version"], 7);
    }
    assert!(
        generations[0]["tool_calls"][0]
            .get("implementation")
            .is_none()
    );
    assert_eq!(
        model.requests[1]["messages"][1]["tool_calls"],
        generations[0]["tool_calls"]
    );
    assert!(backend.closed && environment.closed && tools.closed);
}

struct ToolLoopAgent;
impl AgentHost for ToolLoopAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }
    fn run_agent(
        &mut self,
        _: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let mut messages = json!([{"role": "user", "content": observation["content"]}]);
        let first = runtime.generate(&messages)?;
        let result = runtime.step(&first["tool_calls"][0])?;
        messages.as_array_mut().unwrap().extend([
            json!({"role": "assistant", "content": first["response"], "tool_calls": first["tool_calls"]}),
            json!({"role": "tool", "content": result["observation"]["content"], "tool_call_id": result["tool_call_id"]}),
        ]);
        match runtime.generate(&messages) {
            Ok(second) => Ok(second["response"].clone()),
            Err(error) if error.code == "GENERATION_LIMIT" => Ok(json!([])),
            Err(error) => Err(error),
        }
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn multigeneration_tools_use_one_worker_budget_and_selected_bindings() {
    let schema = ContractSchema::bundled();
    for (cap, unselected) in [(1, false), (2, false), (2, true)] {
        let mut plan = plan_with_test_tool();
        plan["limits"]["max_generations"] = json!(cap);
        let plan = seal_plan(&plan).unwrap();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut agent = ToolLoopAgent;
        let mut environment = EnvironmentProbe {
            collected_answer: Some(json!([{ "kind":"text", "text":"workspace snapshot" }])),
            ..Default::default()
        };
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut model = ToolCallingModel {
            unselected,
            ..Default::default()
        };
        let mut artifacts = MemoryFileStore::default();
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut model,
                &mut artifacts,
            )
            .unwrap();
        assert_eq!(model.requests[0]["tools"], plan["tools"]);
        if unselected {
            assert_eq!(result["execution_status"], "failed");
            assert_eq!(result["error"]["code"], "TOOL_NOT_SELECTED");
            assert_eq!(result["usage"]["tool_call_count"], 0);
            assert_eq!(scorer.calls, 0);
            assert_eq!(environment.finalize_calls, 0);
        } else {
            assert_eq!(result["execution_status"], "completed");
            assert_eq!(model.requests.len(), cap as usize);
            assert_eq!(result["usage"]["generation_count"], cap);
            assert_eq!(result["usage"]["tool_call_count"], 1);
            assert_eq!(
                result["termination_reason"],
                if cap == 1 {
                    "budget_exhausted"
                } else {
                    "final_answer"
                }
            );
            assert_eq!(scorer.calls, 1);
            assert_eq!(environment.finalize_calls, 1);
            assert_eq!(
                scorer.final_answer,
                json!([{ "kind":"text", "text":"workspace snapshot" }])
            );
            if cap == 2 {
                assert_eq!(
                    model.requests[1]["messages"][2]["tool_call_id"],
                    "model-call-1"
                );
            }
        }
        assert!(backend.closed && environment.closed && tools.closed);
    }
}

#[test]
fn inconsistent_completion_and_model_identity_fail_before_scoring() {
    for (agent_lies, model_changes, code) in [
        (true, false, "INVALID_FINAL_ANSWER"),
        (false, true, "MODEL_IDENTITY_MISMATCH"),
    ] {
        let plan = plan();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut agent = AgentProbe {
            claim_environment_terminal: agent_lies,
            ..Default::default()
        };
        let mut environment = EnvironmentProbe::default();
        let mut model = ModelProbe {
            wrong_identity: model_changes,
            ..Default::default()
        };
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut files = MemoryFileStore::default();
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut model,
                &mut files,
            )
            .unwrap();
        assert_eq!(result["execution_status"], "failed");
        assert_eq!(result["error"]["code"], code);
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        assert_eq!(
            manifest["trajectory_status"],
            if model_changes {
                "final_partial"
            } else {
                "final_complete"
            }
        );
        assert_eq!(scorer.calls, 0);
        assert!(agent.closed && environment.closed && backend.closed && tools.closed);
    }
}

#[test]
fn worker_owns_stop_reason_and_never_substitutes_a_model_response() {
    struct ExplicitAnswerAgent;
    impl AgentHost for ExplicitAnswerAgent {
        fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
            Ok(tools.to_vec())
        }
        fn run_agent(
            &mut self,
            _: &Value,
            observation: &Value,
            runtime: &mut AgentRuntime<'_>,
            _: u64,
        ) -> Result<Value> {
            if observation["terminated"] != true && observation["episode_truncated"] != true {
                runtime.generate(&json!([{"role": "user", "content": observation["content"]}]))?;
            }
            // An explicit empty submission must stay empty even after a nonempty response.
            Ok(json!([]))
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    for (terminal, truncated, limited, expected) in [
        (true, false, false, "environment_terminal"),
        (false, true, false, "environment_truncated"),
        (false, false, true, "budget_exhausted"),
        (false, false, false, "final_answer"),
    ] {
        let plan = plan();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut environment = EnvironmentProbe {
            reset_terminal: terminal,
            reset_truncated: truncated,
            ..Default::default()
        };
        let mut scorer = ScorerProbe::default();
        let mut model = ModelProbe {
            length_limited: limited,
            ..Default::default()
        };
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut ExplicitAnswerAgent,
                &mut environment,
                Some(&mut scorer),
                &mut BackendProbe::default(),
                &mut ToolHostProbe::default(),
                &mut model,
                &mut MemoryFileStore::default(),
            )
            .unwrap();
        assert_eq!(result["execution_status"], "completed");
        assert_eq!(result["termination_reason"], expected);
        assert_eq!(result["final_answer"], json!([]));
        assert_eq!(model.requests.len(), usize::from(!terminal && !truncated));
        assert!(result.get("state").is_none());
        assert_eq!(scorer.calls, 1);
    }
}

#[test]
fn text_and_patch_files_share_final_answer_without_an_artifacts_output() {
    struct SubmissionAgent(Value);
    impl AgentHost for SubmissionAgent {
        fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
            Ok(tools.to_vec())
        }
        fn run_agent(
            &mut self,
            _: &Value,
            _: &Value,
            _: &mut AgentRuntime<'_>,
            _: u64,
        ) -> Result<Value> {
            Ok(self.0.clone())
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    for case in ["text", "file", "mixed", "invalid_file", "foreign_file"] {
        let plan = plan();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut files = MemoryFileStore::default();
        let mut reference = files
            .put_bytes(b"--- a/file.py\n+++ b/file.py\n", "text/plain")
            .unwrap();
        if case == "invalid_file" {
            reference["size_bytes"] = json!(9999);
        }
        let text = json!({"kind": "text", "text": "--- a/file.py\n+++ b/file.py\n"});
        let file = json!({"kind": "artifact", "artifact": reference});
        let final_answer = match case {
            "text" => json!([text]),
            "mixed" => json!([text, file]),
            _ => json!([file]),
        };
        let mut agent = SubmissionAgent(final_answer.clone());
        let mut scorer = ScorerProbe::default();
        let mut environment = EnvironmentProbe {
            readable_artifacts: if case == "foreign_file" {
                vec![]
            } else {
                vec![reference.clone()]
            },
            ..Default::default()
        };
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut ModelProbe::default(),
                &mut files,
            )
            .unwrap();
        if case == "invalid_file" || case == "foreign_file" {
            assert_eq!(result["execution_status"], "failed");
            assert_eq!(
                result["error"]["code"],
                if case == "foreign_file" {
                    "OUTPUT_ARTIFACT_ACCESS_DENIED"
                } else {
                    "ARTIFACT_INTEGRITY_MISMATCH"
                }
            );
            assert!(result.get("final_answer").is_none());
            assert_eq!(scorer.calls, 0);
        } else {
            assert_eq!(result["execution_status"], "completed");
            assert_eq!(result["final_answer"], final_answer);
            assert_eq!(scorer.final_answer, final_answer);
            let mut old_result = result.clone();
            old_result["artifacts"] = json!([]);
            assert!(validate_result_for_plan(&old_result, &plan, &schema).is_err());
        }
        assert!(result.get("artifacts").is_none());
        assert!(backend.closed && tools.closed && environment.closed);
    }
}

#[test]
fn structured_observation_is_preserved_while_model_trace_records_json_text() {
    let plan = plan();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
    let mut environment = EnvironmentProbe {
        structured_observation: true,
        ..Default::default()
    };
    let mut model = ModelProbe::default();
    let mut files = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&plan),
            &mut AgentProbe::default(),
            &mut environment,
            Some(&mut ScorerProbe::default()),
            &mut BackendProbe::default(),
            &mut ToolHostProbe::default(),
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(
        model.requests[0]["messages"][0]["content"],
        json!([
            {"kind": "text", "text": "2+3?"}, {"kind": "text", "text": "{}"}
        ])
    );
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    let mut events = Vec::<Value>::new();
    for segment in manifest["event_segments"].as_array().unwrap() {
        let bytes = files.read(segment).unwrap();
        for line in std::str::from_utf8(&bytes).unwrap().lines() {
            events.push(serde_json::from_str(line).unwrap());
        }
    }
    let observation = &events
        .iter()
        .find(|event| event["kind"] == "observation")
        .unwrap()["payload"];
    assert_eq!(observation["content"][1]["kind"], "structured");
    assert!(observation.get("data").is_none());
    let generation = &events
        .iter()
        .find(|event| event["kind"] == "generation")
        .unwrap()["payload"];
    assert_eq!(generation["messages"], model.requests[0]["messages"]);
    let mut invalid = observation.clone();
    invalid["data"] = json!({});
    assert!(schema.validate_shape("Observation", &invalid).is_err());
    let mut mixed = observation["content"][1].clone();
    mixed["text"] = json!("duplicate");
    assert!(schema.validate_shape("ContentPart", &mixed).is_err());
}

#[test]
fn malformed_or_overlong_model_results_fail_before_scoring() {
    struct InvalidModel {
        mode: u8,
    }
    impl ModelProvider for InvalidModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            let mut event = ModelProbe::default().generate(request)?;
            match self.mode {
                0 => {
                    event["output_token_count"] = json!(2);
                    event["output_token_ids"] = json!([3, 4]);
                }
                1 => event["response"] = json!([{"kind":"text", "text":42}]),
                2 => event["finish_reason"] = json!("invented"),
                3 => event["output_token_ids"] = json!([true]),
                4 => event["output_logprobs"] = json!(["wrong"]),
                _ => event["loss_mask"] = json!([2]),
            }
            Ok(event)
        }
    }
    for mode in 0..6 {
        let mut plan = plan();
        plan["model"]["generation"]["max_output_tokens"] = json!(1);
        let plan = seal_plan(&plan).unwrap();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut scorer = ScorerProbe::default();
        let mut files = MemoryFileStore::default();
        let mut backend = BackendProbe::default();
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut AgentProbe::default(),
                &mut EnvironmentProbe::default(),
                Some(&mut scorer),
                &mut backend,
                &mut ToolHostProbe::default(),
                &mut InvalidModel { mode },
                &mut files,
            )
            .unwrap();
        assert_eq!(result["execution_status"], "failed");
        assert_eq!(scorer.calls, 0);
        assert!(backend.closed);
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        assert_eq!(manifest["trajectory_status"], "final_partial");
        if mode == 0 {
            assert_eq!(result["error"]["code"], "MODEL_OUTPUT_LIMIT_EXCEEDED");
            assert_eq!(result["usage"]["output_token_count"], 2);
        }
    }
}

#[test]
fn invalid_metric_values_never_become_successful_scores() {
    struct MetricScorer(Value);
    impl ScorerHost for MetricScorer {
        fn score(&mut self, _: &Value, _: &Value, _: &mut dyn ScoringContext) -> Result<Value> {
            Ok(json!({"success":true,"reward":1,"metrics":[self.0],"evidence":[]}))
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    let plan = plan();
    let request = json!({"task":plan["task"], "final_answer":[],
        "trajectory_ref":{"uri":"memory://x","digest":format!("sha256:{}","0".repeat(64)),"size_bytes":0,"media_type":"application/json"}});
    let good = json!({"name":"accuracy","value":1,"unit":"ratio","direction":"higher"});
    for (field, value) in [
        ("value", json!("1")),
        ("direction", json!("up")),
        ("unit", Value::Null),
        ("extra", json!(1)),
    ] {
        let mut metric = good.clone();
        metric[field] = value;
        let score = run_score(
            &ContractSchema::bundled(),
            &mut MetricScorer(metric),
            &plan["dataset_package"],
            &request,
            &mut NoServices,
        );
        assert_eq!(score["status"], "error");
        assert_eq!(score["reward"], Value::Null);
        assert_eq!(score["metrics"], json!([]));
    }
    let score = run_score(
        &ContractSchema::bundled(),
        &mut MetricScorer(good),
        &plan["dataset_package"],
        &request,
        &mut NoServices,
    );
    assert_eq!(score["status"], "ok");
}

#[test]
fn sandbox_operations_use_current_scoring_budget() {
    use uenv_common::ports::NEVER_CANCELLED;
    use uenv_runtime::ports::ScoringSandboxRequest;
    use uenv_runtime::scoring::BackendScoringContext;
    struct TestBackend {
        budgets: Vec<u64>,
    }
    impl Backend for TestBackend {
        fn open(&mut self, _: &Value, _: Option<&Value>, _: bool, _: u64) -> Result<Value> {
            unreachable!()
        }
        fn freeze(&mut self, _: u64) -> Result<()> {
            Ok(())
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
        fn scoring_sandbox(&mut self, _: &ScoringSandboxRequest, ms: u64) -> Result<Value> {
            self.budgets.push(ms);
            Ok(json!({"session_id":1}))
        }
    }
    let mut backend = TestBackend { budgets: vec![] };
    let clock = FixedClock(Cell::new(100));
    let files = MemoryFileStore::default();
    let input = json!({});
    {
        let mut context = BackendScoringContext::new(
            &mut backend,
            &files,
            &clock,
            &NEVER_CANCELLED,
            1000,
            &input,
        );
        let request = ScoringSandboxRequest::Open {};
        context.scoring_sandbox(&request).unwrap();
        clock.0.set(900);
        context.scoring_sandbox(&request).unwrap();
        clock.0.set(1000);
        assert_eq!(
            context.scoring_sandbox(&request).unwrap_err().code,
            "SCORER_TIMEOUT"
        );
    }
    assert_eq!(backend.budgets, vec![900, 100]);
}

#[test]
fn only_exported_sandbox_files_gain_scoring_publication_grants() {
    use uenv_common::ports::NEVER_CANCELLED;
    use uenv_runtime::ports::ScoringSandboxRequest;
    use uenv_runtime::scoring::BackendScoringContext;
    struct ExportBackend(Value);
    impl Backend for ExportBackend {
        fn open(&mut self, _: &Value, _: Option<&Value>, _: bool, _: u64) -> Result<Value> {
            unreachable!()
        }
        fn freeze(&mut self, _: u64) -> Result<()> {
            Ok(())
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
        fn scoring_sandbox(&mut self, _: &ScoringSandboxRequest, _: u64) -> Result<Value> {
            Ok(self.0.clone())
        }
    }
    let mut files = MemoryFileStore::default();
    let private = files.put_bytes(b"reference answer", "text/plain").unwrap();
    let report = files.put_bytes(b"test report", "text/plain").unwrap();
    let mut backend = ExportBackend(report.clone());
    let clock = FixedClock(Cell::new(100));
    let input = json!({"private_data":{"answer":private}});
    let mut context =
        BackendScoringContext::new(&mut backend, &files, &clock, &NEVER_CANCELLED, 1000, &input);
    assert_eq!(
        context.read_artifact(&private).unwrap(),
        b"reference answer"
    );
    assert!(!context.can_publish_artifact(&private).unwrap());
    assert!(!context.can_publish_artifact(&report).unwrap());
    assert!(context.read_artifact(&report).is_err());
    context
        .scoring_sandbox(&ScoringSandboxRequest::Export {
            session_id: 1,
            path: "report.txt".into(),
            media_type: "text/plain".into(),
        })
        .unwrap();
    assert!(context.can_publish_artifact(&report).unwrap());
    assert_eq!(context.read_artifact(&report).unwrap(), b"test report");
    assert!(!context.can_publish_artifact(&private).unwrap());
}

#[test]
fn failed_trajectory_append_does_not_reuse_its_sequence() {
    use uenv_runtime::runtime::TrajectoryWriter;
    let mut writer = TrajectoryWriter::from_plan(&plan(), &ContractSchema::bundled()).unwrap();
    writer
        .record("state", json!({"phase":"preparing"}), 1)
        .unwrap();
    assert!(
        writer
            .record(
                "observation",
                json!({"content":[],"terminated":false,"episode_truncated":false,"data":{}}),
                2
            )
            .is_err()
    );
    writer
        .record("state", json!({"phase":"cleaning"}), 3)
        .unwrap();
    assert_eq!(writer.events()[0]["sequence"], 0);
    assert_eq!(writer.events()[1]["sequence"], 2);
    let mut files = MemoryFileStore::default();
    let reference = writer.seal(4, &mut files).unwrap();
    let manifest: Value = serde_json::from_slice(&files.read(&reference).unwrap()).unwrap();
    assert_eq!(manifest["event_count"], 2);
    assert_eq!(manifest["trajectory_status"], "final_partial");
}

#[test]
fn process_scores_are_validated_once_and_preserved_in_result_and_trace() {
    for case in ["valid", "unknown", "duplicate", "null", "extra"] {
        let schema = ContractSchema::bundled();
        let plan = plan();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan));
        let mut scorer = ScorerProbe {
            process_score_case: Some(case),
            ..Default::default()
        };
        let mut files = MemoryFileStore::default();
        let result = supervisor
            .execute(
                &dispatch(&plan),
                &mut AgentProbe::default(),
                &mut EnvironmentProbe::default(),
                Some(&mut scorer),
                &mut BackendProbe::default(),
                &mut ToolHostProbe::default(),
                &mut ModelProbe::default(),
                &mut files,
            )
            .unwrap();
        assert_eq!(scorer.calls, 1);
        if case == "valid" {
            assert_eq!(result["score"]["status"], "ok");
            assert_eq!(result["score"]["reward"], 1.0);
            assert_eq!(result["score"]["generation_rewards"][0]["reward"], -0.25);
        } else {
            assert_eq!(result["score"]["status"], "error", "{case}");
            assert!(result["score"]["reward"].is_null());
            assert!(result["score"].get("generation_rewards").is_none());
        }
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        let mut scores = vec![];
        for segment in manifest["event_segments"].as_array().unwrap() {
            for line in String::from_utf8(files.read(segment).unwrap())
                .unwrap()
                .lines()
            {
                let event: Value = serde_json::from_str(line).unwrap();
                if event["kind"] == "score" {
                    scores.push(event["payload"].clone());
                }
            }
        }
        assert!(uenv_contracts::same_json(&json!(scores), &json!([result["score"]])).unwrap());
    }
}

#[test]
fn training_model_must_return_valid_actual_version_range() {
    struct VersionModel {
        wrong: bool,
    }
    impl ModelProvider for VersionModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            assert_eq!(request["training"]["require_token_trace"], false);
            let mut event = ModelProbe::default().generate(request)?;
            event["parameter_version_range"] =
                json!({"min": if self.wrong { 13 } else { 11 }, "max":12});
            event["finish_reason"] = json!("completed");
            Ok(event)
        }
    }
    for wrong in [false, true] {
        let mut plan = plan();
        plan["purpose"] = json!("training");
        plan["training"] = json!({"require_token_trace":false});
        let plan = seal_plan(&plan).unwrap();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let mut scorer = ScorerProbe::default();
        let mut files = MemoryFileStore::default();
        let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan))
            .execute(
                &dispatch(&plan),
                &mut AgentProbe::default(),
                &mut EnvironmentProbe::default(),
                Some(&mut scorer),
                &mut BackendProbe::default(),
                &mut ToolHostProbe::default(),
                &mut VersionModel { wrong },
                &mut files,
            )
            .unwrap();
        assert_eq!(
            result["execution_status"],
            if wrong { "failed" } else { "completed" },
            "{result}"
        );
        assert_eq!(scorer.calls, if wrong { 0 } else { 1 });
    }
}

#[test]
fn scorer_can_read_only_bound_artifacts_and_verified_child_references() {
    use uenv_runtime::scoring::BackendScoringContext;
    let mut files = MemoryFileStore::default();
    let child = files
        .put_bytes(b"allowed segment", "application/x-ndjson")
        .unwrap();
    let root = files
        .put_json(&json!({
            "schema_version":"vnext.3","run_id":"run","episode_id":"episode","attempt_id":1,
            "sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""},"event_segments":[child],"event_count":0,
            "trajectory_status":"scoring_checkpoint","created_at_ms":0
        }))
        .unwrap();
    let other = files
        .put_bytes(b"another episode secret", "text/plain")
        .unwrap();
    let malicious = files.put_json(&json!({"nested":other})).unwrap();
    let input = json!({"task":{"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""}},"trajectory_ref":root,"private_data":{"data":{"file":malicious}}});
    let clock = FixedClock(Cell::new(100));
    let mut backend = BackendProbe::default();
    let context = BackendScoringContext::new(
        &mut backend,
        &files,
        &clock,
        &uenv_common::ports::NEVER_CANCELLED,
        1000,
        &input,
    );
    assert_eq!(
        context.read_artifact(&other).unwrap_err().code,
        "SCORING_ARTIFACT_ACCESS_DENIED"
    );
    context.read_artifact(&malicious).unwrap();
    assert!(
        context.read_artifact(&other).is_err(),
        "Reading a JSON file cannot grant access to its references"
    );
    assert!(context.read_artifact(&child).is_err());
    context.read_artifact(&root).unwrap();
    assert_eq!(context.read_artifact(&child).unwrap(), b"allowed segment");
}

#[test]
fn scoring_evidence_must_be_readable_in_this_attempt() {
    use uenv_common::ports::NeverCancelled;
    use uenv_runtime::scoring::BackendScoringContext;
    struct EvidenceScorer(Value);
    impl ScorerHost for EvidenceScorer {
        fn score(&mut self, _: &Value, _: &Value, _: &mut dyn ScoringContext) -> Result<Value> {
            Ok(json!({"success":true,"reward":1.0,"metrics":[],"evidence":[self.0]}))
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    let schema = ContractSchema::bundled();
    let plan = plan();
    let clock = FixedClock(Cell::new(100));
    let mut files = MemoryFileStore::default();
    let own = files
        .put_bytes(b"this episode answer", "text/plain")
        .unwrap();
    let foreign = files
        .put_bytes(b"another episode secret", "text/plain")
        .unwrap();
    let request = json!({"task":plan["task"],"final_answer":[{"kind":"artifact","artifact":own}],
        "trajectory_ref":own});
    // Use a distinct checkpoint reference so ordinary evidence does not acquire
    // checkpoint expansion privileges.
    let mut request = request;
    request["trajectory_ref"] = files
        .put_bytes(b"unused checkpoint", "application/json")
        .unwrap();
    let private = files
        .put_bytes(b"this attempt ground truth", "text/plain")
        .unwrap();
    request["private_data"] = plan["private_data"].clone();
    request["private_data"]["data"]["material"] = private.clone();
    for (reference, accepted) in [(own, true), (foreign, false), (private, false)] {
        let mut backend = BackendProbe::default();
        let mut context = BackendScoringContext::new(
            &mut backend,
            &files,
            &clock,
            &NeverCancelled,
            1000,
            &request,
        );
        let score = run_score(
            &schema,
            &mut EvidenceScorer(reference),
            &plan["dataset_package"],
            &request,
            &mut context,
        );
        assert_eq!(score["status"], if accepted { "ok" } else { "error" });
        if !accepted {
            assert_eq!(score["error"]["message"], "SCORING_ARTIFACT_ACCESS_DENIED");
            assert_eq!(score["evidence"], json!([]));
        }
    }
}

#[test]
fn invalid_tool_arguments_return_recorded_feedback_and_allow_next_generation() {
    struct InvalidArgumentModel(ToolCallingModel);
    impl ModelProvider for InvalidArgumentModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            let mut event = self.0.generate(request)?;
            if event.get("tool_calls").is_some() {
                event["tool_calls"][0]["arguments"] = json!({"invalid":true});
            }
            Ok(event)
        }
    }
    let schema = ContractSchema::bundled();
    let mut plan = plan_with_test_tool();
    plan["limits"]["max_generations"] = json!(2);
    let plan = seal_plan(&plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut agent = ToolLoopAgent;
    let mut environment = EnvironmentProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = InvalidArgumentModel(ToolCallingModel::default());
    let mut files = MemoryFileStore::default();
    let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&plan))
        .execute(
            &dispatch(&plan),
            &mut agent,
            &mut environment,
            Some(&mut ScorerProbe::default()),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["usage"]["generation_count"], 2);
    assert_eq!(result["usage"]["tool_call_count"], 1);
    assert_eq!(tools.executions, 0);
    assert!(
        model.0.requests[1]["messages"][2]["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("Invalid tool arguments")
    );
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
}

#[test]
fn raw_model_evidence_does_not_grant_file_access() {
    let schema = ContractSchema::bundled();
    let mut p = plan();
    p["scoring"] = json!({"enabled":false});
    p["purpose"] = json!("trajectory_collection");
    p.as_object_mut().unwrap().remove("private_data");
    p = seal_plan(&p).unwrap();
    let mut files = MemoryFileStore::default();
    let foreign = files
        .put_bytes(b"private material from another episode", "text/plain")
        .unwrap();
    struct Model(Value);
    impl ModelProvider for Model {
        fn generate(&mut self, r: &Value) -> Result<Value> {
            Ok(
                json!({"generation_id":r["generation_id"],"model_id":r["model"]["model_id"],"source":r["model"]["source"],"messages":r["messages"],"response":[{"kind":"text","text":"5"}],"output_token_count":1,"finish_reason":"length","duration_ms":1,"raw_response":{"untrusted":self.0}}),
            )
        }
    }
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut AgentProbe::default(),
            &mut EnvironmentProbe::default(),
            None,
            &mut BackendProbe::default(),
            &mut ToolHostProbe::default(),
            &mut Model(foreign.clone()),
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    let refs = uenv_common::trajectory::result_references(&result, &files, &schema).unwrap();
    assert!(!refs.contains(&foreign));
}

#[test]
fn confirmed_generation_settlement_survives_event_persistence_failure() {
    let schema = ContractSchema::bundled();
    let mut p = plan();
    p["limits"]["max_total_output_tokens"] = json!(10);
    p["model"]["generation"]["max_output_tokens"] = json!(10);
    p = seal_plan(&p).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut budget = BudgetEnforcer::from_dispatch(&dispatch(&p), &clock).unwrap();
    let temp = tempfile::tempdir().unwrap();
    let mut trace =
        uenv_runtime::runtime::TrajectoryWriter::with_spool(&p, &schema, temp.path()).unwrap();
    let mut spool = uenv_runtime::event_spool::EventSpool::open(temp.path(), &p).unwrap();
    // Inject a durable conflict at the first generation event's reservation.
    // The valid model response must still settle its earlier token reserve.
    spool.reserve(0).unwrap();
    let mut model = ModelProbe::default();
    let mut tools = ToolHostProbe::default();
    let initial = json!({"content":[],"terminated":false,"episode_truncated":false});
    {
        let mut runtime = AgentRuntime::new(
            &p,
            &schema,
            &clock,
            &uenv_common::ports::NEVER_CANCELLED,
            &mut tools,
            &mut model,
            &mut budget,
            &mut trace,
            &initial,
        )
        .unwrap();
        let messages = json!([{"role":"user","content":[{"kind":"text","text":"generate"}]}]);
        assert_eq!(
            runtime.generate(&messages).unwrap_err().code,
            "STORAGE_IO_FAILED"
        );
    }
    assert_eq!(model.requests.len(), 1);
    assert_eq!(budget.usage().generation_count, 1);
    assert_eq!(budget.usage().output_token_count, 1);
    assert_eq!(
        spool
            .recovered_usage(&dispatch(&p)["consumed_usage"])
            .unwrap(),
        budget.usage().to_value()
    );
    assert!(spool.recover().unwrap().0.is_empty());
}

#[test]
fn failed_generation_keeps_reserved_token_budget() {
    let schema = ContractSchema::bundled();
    let mut p = plan();
    p["limits"]["max_generations"] = json!(2);
    p["limits"]["max_total_output_tokens"] = json!(10);
    p["model"]["generation"]["max_output_tokens"] = json!(10);
    p = seal_plan(&p).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut budget = BudgetEnforcer::from_dispatch(&dispatch(&p), &clock).unwrap();
    let temp = tempfile::tempdir().unwrap();
    let mut trace =
        uenv_runtime::runtime::TrajectoryWriter::with_spool(&p, &schema, temp.path()).unwrap();
    struct Lost(Vec<Value>);
    impl ModelProvider for Lost {
        fn generate(&mut self, r: &Value) -> Result<Value> {
            self.0.push(r.clone());
            Err(ControlError::new("MODEL_RESPONSE_INVALID"))
        }
    }
    let mut model = Lost(vec![]);
    let mut tools = ToolHostProbe::default();
    let initial = json!({"content":[],"terminated":false,"episode_truncated":false});
    {
        let mut runtime = AgentRuntime::new(
            &p,
            &schema,
            &clock,
            &uenv_common::ports::NEVER_CANCELLED,
            &mut tools,
            &mut model,
            &mut budget,
            &mut trace,
            &initial,
        )
        .unwrap();
        let messages = json!([{"role":"user","content":[{"kind":"text","text":"generate"}]}]);
        assert!(runtime.generate(&messages).is_err());
        assert!(runtime.generate(&messages).is_err());
    }
    assert_eq!(model.0.len(), 1);
    assert_eq!(model.0[0]["model"]["generation"]["max_output_tokens"], 10);
    assert_eq!(budget.usage().output_token_count, 10);
    let spool = uenv_runtime::event_spool::EventSpool::open(temp.path(), &p).unwrap();
    assert_eq!(
        spool
            .recovered_usage(&dispatch(&p)["consumed_usage"])
            .unwrap(),
        budget.usage().to_value()
    );
}

#[test]
fn public_files_need_attempt_grants_before_entering_the_trajectory() {
    struct FileEnvironment(Value, bool, bool);
    impl EnvironmentHost for FileEnvironment {
        fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
            Ok(self.1 && reference == &self.0)
        }
        fn prepare(&mut self, _: &Value, _: &Value, _: u64) -> Result<()> {
            Ok(())
        }
        fn reset(&mut self, _: &Value, _: u64, _: u64) -> Result<Value> {
            Ok(
                json!({"content": if self.2 {json!([{"kind":"artifact","artifact":self.0}])} else {json!([])}, "terminated":false,"episode_truncated":false}),
            )
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    struct FileModel(Value, bool);
    impl ModelProvider for FileModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            if self.1 {
                let mut event = ModelProbe::default().generate(request)?;
                event["response"] = json!([{"kind":"artifact","artifact":self.0}]);
                Ok(event)
            } else {
                ToolCallingModel::default().generate(request)
            }
        }
    }
    struct FileTools(ToolHostProbe, Value, bool, bool);
    impl ToolHost for FileTools {
        fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
            Ok(self.2 && reference == &self.1)
        }
        fn prepare(&mut self, t: &[Value], s: &Value, ms: u64) -> Result<Vec<Value>> {
            self.0.prepare(t, s, ms)
        }
        fn validate_call(&self, b: &Value, c: &Value) -> Result<()> {
            self.0.validate_call(b, c)
        }
        fn call_tool(&mut self, b: &Value, c: &Value) -> Result<Value> {
            let mut result = self.0.call_tool(b, c)?;
            if self.3 {
                result["raw_output_ref"] = self.1.clone();
            } else {
                result["observation"]["content"] = json!([{"kind":"artifact","artifact":self.1}]);
            }
            Ok(result)
        }
        fn freeze(&mut self, ms: u64) -> Result<()> {
            self.0.freeze(ms)
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    struct FileAgent;
    impl AgentHost for FileAgent {
        fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
            Ok(tools.to_vec())
        }
        fn run_agent(
            &mut self,
            _: &Value,
            observation: &Value,
            runtime: &mut AgentRuntime<'_>,
            _: u64,
        ) -> Result<Value> {
            let event =
                runtime.generate(&json!([{"role":"user","content":observation["content"]}]))?;
            if let Some(calls) = event["tool_calls"].as_array() {
                runtime.step(&calls[0])?;
            }
            Ok(event["response"].clone())
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    for source in ["reset", "generation", "tool_result", "raw_output"] {
        for granted in [false, true] {
            let schema = ContractSchema::bundled();
            let mut p = plan_with_test_tool();
            p["purpose"] = json!("trajectory_collection");
            p["scoring"] = json!({"enabled":false});
            p.as_object_mut().unwrap().remove("private_data");
            let p = seal_plan(&p).unwrap();
            let mut files = MemoryFileStore::default();
            let reference = files
                .put_bytes(b"requires an attempt grant", "text/plain")
                .unwrap();
            let clock = FixedClock(Cell::new(1_800_000_000_100));
            let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
                .execute(
                    &dispatch(&p),
                    &mut FileAgent,
                    &mut FileEnvironment(reference.clone(), granted, source == "reset"),
                    None,
                    &mut BackendProbe::default(),
                    &mut FileTools(
                        ToolHostProbe::default(),
                        reference.clone(),
                        granted,
                        source == "raw_output",
                    ),
                    &mut FileModel(reference.clone(), source == "generation"),
                    &mut files,
                )
                .unwrap();
            assert_eq!(
                result["execution_status"],
                if granted { "completed" } else { "failed" },
                "{source}: {result}"
            );
            if !granted {
                assert_eq!(result["error"]["code"], "OUTPUT_ARTIFACT_ACCESS_DENIED");
            }
            let references =
                uenv_common::trajectory::result_references(&result, &files, &schema).unwrap();
            assert_eq!(references.contains(&reference), granted, "{source}");
        }
    }
}

#[test]
fn unstarted_continuation_denial_releases_only_its_reservation_and_finalizes() {
    struct AdmissionModel {
        requests: usize,
        code: &'static str,
    }
    impl ModelProvider for AdmissionModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            self.requests += 1;
            if self.requests == 2 {
                return Err(ControlError::new(self.code));
            }
            let mut event = ModelProbe::default().generate(request)?;
            event["tokenizer"] = json!({"id":"tokenizers/test","version":"1","digest":format!("sha256:{}","1".repeat(64))});
            event["output_logprobs"] = json!([-0.1]);
            event["loss_mask"] = json!([1]);
            event["parameter_version"] = json!(0);
            Ok(event)
        }
    }
    struct AdmissionAgent;
    impl AgentHost for AdmissionAgent {
        fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
            Ok(tools.to_vec())
        }
        fn run_agent(
            &mut self,
            _: &Value,
            o: &Value,
            r: &mut AgentRuntime<'_>,
            _: u64,
        ) -> Result<Value> {
            let messages = json!([{"role":"user","content":o["content"]}]);
            let first = r.generate(&messages)?;
            match r.generate(&messages) {
                Err(e) if e.code == "OUTPUT_TOKEN_LIMIT" => Ok(first["response"].clone()),
                Err(e) => Err(e),
                Ok(_) => Err(ControlError::new("EXPECTED_ADMISSION_DENIAL")),
            }
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    for code in [
        "MODEL_CONTINUATION_BUDGET_EXHAUSTED",
        "MODEL_HTTP_ERROR_502",
        "RPC_TIMEOUT",
    ] {
        let mut p = plan();
        p["purpose"] = json!("training");
        p["training"] = json!({"require_token_trace":true});
        p["limits"]["max_generations"] = json!(3);
        let p = seal_plan(&p).unwrap();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let mut env = EnvironmentProbe::default();
        let mut scorer = ScorerProbe::default();
        let mut files = MemoryFileStore::default();
        let mut model = AdmissionModel { requests: 0, code };
        let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
            .execute(
                &dispatch(&p),
                &mut AdmissionAgent,
                &mut env,
                Some(&mut scorer),
                &mut BackendProbe::default(),
                &mut ToolHostProbe::default(),
                &mut model,
                &mut files,
            )
            .unwrap();
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        if code == "MODEL_CONTINUATION_BUDGET_EXHAUSTED" {
            assert_eq!(result["execution_status"], "completed");
            assert_eq!(result["termination_reason"], "budget_exhausted");
            assert_eq!(result["score"]["status"], "ok");
            assert_eq!(result["usage"]["generation_count"], 1);
            assert_eq!(result["usage"]["output_token_count"], 1);
            assert_eq!(env.finalize_calls, 1);
            assert_eq!(manifest["trajectory_status"], "final_complete");
        } else {
            assert_eq!(
                result["execution_status"],
                if code == "RPC_TIMEOUT" {
                    "timeout"
                } else {
                    "failed"
                }
            );
            assert_eq!(env.finalize_calls, 0);
            assert_eq!(manifest["trajectory_status"], "final_partial");
            assert_eq!(result["usage"]["generation_count"], 2);
        }
        assert_eq!(model.requests, 2);
    }
}

#[test]
fn initial_generation_cannot_claim_continuation_budget_completion() {
    struct InitialDenial;
    impl ModelProvider for InitialDenial {
        fn generate(&mut self, _: &Value) -> Result<Value> {
            Err(ControlError::new("MODEL_CONTINUATION_BUDGET_EXHAUSTED"))
        }
    }
    let mut p = plan();
    p["purpose"] = json!("training");
    p["training"] = json!({"require_token_trace":true});
    let p = seal_plan(&p).unwrap();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut env = EnvironmentProbe::default();
    let mut files = MemoryFileStore::default();
    let r = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut AgentProbe::default(),
            &mut env,
            Some(&mut ScorerProbe::default()),
            &mut BackendProbe::default(),
            &mut ToolHostProbe::default(),
            &mut InitialDenial,
            &mut files,
        )
        .unwrap();
    let m: Value = serde_json::from_slice(&files.read(&r["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(r["execution_status"], "failed");
    assert_eq!(r["error"]["code"], "MODEL_CONTINUATION_BUDGET_EXHAUSTED");
    assert_eq!(r["usage"]["generation_count"], 1);
    assert_eq!(m["trajectory_status"], "final_partial");
    assert_eq!(env.finalize_calls, 0);
}

#[test]
fn unstarted_denial_never_restores_a_previously_incomplete_trace() {
    struct PriorFailureModel(usize);
    impl ModelProvider for PriorFailureModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            self.0 += 1;
            if self.0 == 2 {
                return Err(ControlError::new("MODEL_HTTP_ERROR_502"));
            }
            if self.0 == 3 {
                return Err(ControlError::new("MODEL_CONTINUATION_BUDGET_EXHAUSTED"));
            }
            let mut e = ModelProbe::default().generate(request)?;
            e["tokenizer"] = json!({"id":"tokenizers/test","version":"1","digest":format!("sha256:{}","1".repeat(64))});
            e["output_logprobs"] = json!([-0.1]);
            e["loss_mask"] = json!([1]);
            e["parameter_version"] = json!(0);
            Ok(e)
        }
    }
    struct IgnoringAgent;
    impl AgentHost for IgnoringAgent {
        fn prepare(&mut self, _: &Value, t: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
            Ok(t.to_vec())
        }
        fn run_agent(
            &mut self,
            _: &Value,
            o: &Value,
            r: &mut AgentRuntime<'_>,
            _: u64,
        ) -> Result<Value> {
            let m = json!([{"role":"user","content":o["content"]}]);
            let first = r.generate(&m)?;
            assert_eq!(r.generate(&m).unwrap_err().code, "MODEL_HTTP_ERROR_502");
            assert_eq!(r.generate(&m).unwrap_err().code, "OUTPUT_TOKEN_LIMIT");
            Ok(first["response"].clone())
        }
        fn close(&mut self) -> Result<()> {
            Ok(())
        }
    }
    let mut p = plan();
    p["purpose"] = json!("training");
    p["training"] = json!({"require_token_trace":true});
    p["limits"]["max_generations"] = json!(4);
    let p = seal_plan(&p).unwrap();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut files = MemoryFileStore::default();
    let r = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut IgnoringAgent,
            &mut EnvironmentProbe::default(),
            Some(&mut ScorerProbe::default()),
            &mut BackendProbe::default(),
            &mut ToolHostProbe::default(),
            &mut PriorFailureModel(0),
            &mut files,
        )
        .unwrap();
    let m: Value = serde_json::from_slice(&files.read(&r["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(m["trajectory_status"], "final_partial");
    assert_eq!(r["usage"]["generation_count"], 2);
    // A later pure denial releases only request3; uncertain request2 stays reserved.
    assert!(r["usage"]["output_token_count"].as_u64().unwrap() > 1);
}

#[test]
fn admitted_generation_may_complete_after_interaction_cutoff_but_unknown_reply_stays_partial() {
    for failure in [None, Some("MODEL_HTTP_ERROR_502"), Some("RPC_TIMEOUT")] {
        let p = plan();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let deadline = p["deadline_at_ms"].as_u64().unwrap();
        let cutoff = deadline - p["limits"]["finalize_reserve_ms"].as_u64().unwrap();
        struct CompletingModel<'a> {
            clock: &'a FixedClock,
            finish: u64,
            failure: Option<&'static str>,
            probe: ModelProbe,
        }
        impl ModelProvider for CompletingModel<'_> {
            fn generate(&mut self, request: &Value) -> Result<Value> {
                assert_eq!(request["remaining_timeout_ms"], 299_900);
                self.clock.0.set(self.finish);
                if let Some(code) = self.failure {
                    return Err(ControlError::new(code));
                }
                self.probe.generate(request)
            }
        }
        let mut model = CompletingModel {
            clock: &clock,
            finish: cutoff + 10,
            failure,
            probe: ModelProbe::default(),
        };
        let mut agent = AgentProbe::default();
        let mut environment = EnvironmentProbe::default();
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut files = MemoryFileStore::default();
        let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
            .execute(
                &dispatch(&p),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut model,
                &mut files,
            )
            .unwrap();
        assert_eq!(agent.run_timeout_ms, Some(299_900));
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        if failure.is_none() {
            assert_eq!(result["execution_status"], "completed");
            assert_eq!(result["termination_reason"], "budget_exhausted");
            assert_eq!(manifest["trajectory_status"], "final_complete");
            assert_eq!(result["usage"]["generation_count"], 1);
            assert_eq!(result["usage"]["output_token_count"], 1);
            assert_eq!(environment.finalize_calls, 1);
            assert_eq!(tools.freeze_timeout_ms, Some(deadline - cutoff - 10));
            assert_eq!(scorer.calls, 1);
        } else {
            assert_eq!(manifest["trajectory_status"], "final_partial");
            assert_eq!(result["error"]["code"], failure.unwrap());
            assert_eq!(environment.finalize_calls, 0);
            assert_eq!(scorer.calls, 0);
            assert!(!tools.frozen && !backend.frozen);
        }
    }
}

#[test]
fn admitted_tool_reply_after_cutoff_is_confirmed_before_finalize_and_late_reply_stays_partial() {
    for late in [false, true] {
        let p = plan_with_test_tool();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let cutoff = p["deadline_at_ms"].as_u64().unwrap()
            - p["limits"]["finalize_reserve_ms"].as_u64().unwrap();
        struct CompletingToolAgent<'a> {
            clock: &'a FixedClock,
            cutoff: u64,
            late: bool,
        }
        impl AgentHost for CompletingToolAgent<'_> {
            fn prepare(
                &mut self,
                _: &Value,
                tools: &[Value],
                _: &str,
                _: u64,
            ) -> Result<Vec<Value>> {
                Ok(tools.to_vec())
            }
            fn run_agent(
                &mut self,
                _: &Value,
                _: &Value,
                runtime: &mut AgentRuntime<'_>,
                _: u64,
            ) -> Result<Value> {
                let generated = runtime.generate(&json!([{"role":"user","content":[]}]))?;
                self.clock.0.set(self.cutoff - 10);
                let admitted = runtime.begin_step(&generated["tool_calls"][0])?;
                let call = &admitted["call"];
                assert!(call["timeout_ms"].as_u64().unwrap() > 10);
                self.clock.0.set(self.cutoff + 1);
                runtime.check_rpc_active()?;
                assert_eq!(
                    runtime.require_no_pending_tool().unwrap_err().code,
                    "TOOL_CALL_IN_PROGRESS"
                );
                if self.late {
                    self.clock.0.set(self.cutoff + 1_001);
                }
                runtime.complete_step(&json!({"tool_call_id":call["tool_call_id"],"status":"ok","observation":{"content":[],"terminated":false,"episode_truncated":false},"output_truncated":false}))?;
                panic!("completion must return a budget stop or an actual timeout")
            }
            fn close(&mut self) -> Result<()> {
                Ok(())
            }
        }
        let mut agent = CompletingToolAgent {
            clock: &clock,
            cutoff,
            late,
        };
        let mut environment = EnvironmentProbe::default();
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut model = ToolCallingModel::default();
        let mut files = MemoryFileStore::default();
        let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
            .execute(
                &dispatch(&p),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut model,
                &mut files,
            )
            .unwrap();
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        if late {
            assert_eq!(result["error"]["code"], "TOOL_TIMEOUT");
            assert_eq!(manifest["trajectory_status"], "final_partial");
            assert_eq!(environment.finalize_calls, 0);
            assert!(!tools.frozen);
        } else {
            assert_eq!(result["execution_status"], "completed");
            assert_eq!(result["termination_reason"], "budget_exhausted");
            assert_eq!(manifest["trajectory_status"], "final_complete");
            assert_eq!(environment.finalize_calls, 1);
            assert_eq!(scorer.calls, 1);
        }
    }
}

#[test]
fn interaction_cutoff_denies_new_model_and_tool_without_reservations() {
    let p = plan_with_test_tool();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let deadline = p["deadline_at_ms"].as_u64().unwrap();
    let cutoff = deadline - p["limits"]["finalize_reserve_ms"].as_u64().unwrap();
    let mut budget = BudgetEnforcer::from_dispatch(&dispatch(&p), &clock).unwrap();
    let mut trace = uenv_runtime::runtime::TrajectoryWriter::from_plan(&p, &schema).unwrap();
    let mut model = ToolCallingModel::default();
    let mut tools = ToolHostProbe::default();
    let observation = json!({"content":[],"terminated":false,"episode_truncated":false});
    let mut runtime = AgentRuntime::new(
        &p,
        &schema,
        &clock,
        &uenv_common::ports::NEVER_CANCELLED,
        &mut tools,
        &mut model,
        &mut budget,
        &mut trace,
        &observation,
    )
    .unwrap();
    let messages = json!([{"role":"user","content":[]}]);
    let generation = runtime.generate(&messages).unwrap();
    let usage = runtime.usage().to_value();
    clock.0.set(cutoff);
    assert_eq!(
        runtime.generate(&messages).unwrap_err().code,
        "FINALIZE_RESERVE_REACHED"
    );
    assert_eq!(
        runtime
            .begin_step(&generation["tool_calls"][0])
            .unwrap_err()
            .code,
        "FINALIZE_RESERVE_REACHED"
    );
    assert_eq!(runtime.usage().to_value(), usage);
    assert_eq!(
        runtime.check_rpc_active().unwrap_err().code,
        "FINALIZE_RESERVE_REACHED"
    );
    runtime.require_no_pending_tool().unwrap();
    clock.0.set(deadline);
    assert_eq!(
        runtime.generate(&messages).unwrap_err().code,
        "EPISODE_TIMEOUT"
    );
    assert_eq!(runtime.usage().to_value(), usage);
}

#[test]
fn admitted_valid_model_reply_cannot_extend_original_total_deadline() {
    let p = plan();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    struct AtDeadline<'a>(&'a FixedClock, u64, ModelProbe);
    impl ModelProvider for AtDeadline<'_> {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            self.0.0.set(self.1);
            self.2.generate(request)
        }
    }
    let mut model = AtDeadline(
        &clock,
        p["deadline_at_ms"].as_u64().unwrap(),
        ModelProbe::default(),
    );
    let mut agent = AgentProbe::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut files = MemoryFileStore::default();
    let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "timeout");
    assert_eq!(result["error"]["code"], "EPISODE_TIMEOUT");
    assert_eq!(environment.finalize_calls, 0);
    assert_eq!(scorer.calls, 0);
    assert!(!tools.frozen && !backend.frozen);
    assert_eq!(result["usage"]["generation_count"], 1);
    assert_eq!(result["usage"]["output_token_count"], 1);
}

#[test]
fn real_python_agent_rpc_preserves_admitted_completion_and_failure_boundaries() {
    use std::process::Command;
    use std::time::Instant;
    use uenv_runtime::rpc::{RpcAgentHost, RpcProcess};
    struct WallClock(Instant);
    impl Clock for WallClock {
        fn monotonic_ms(&self) -> u64 {
            1_800_000_000_100 + self.0.elapsed().as_millis() as u64
        }
        fn unix_time_ms(&self) -> u64 {
            self.monotonic_ms()
        }
    }
    struct RpcModel {
        mode: &'static str,
        probe: ToolCallingModel,
    }
    impl ModelProvider for RpcModel {
        fn generate(&mut self, request: &Value) -> Result<Value> {
            if self.mode == "model502" {
                return Err(ControlError::new("MODEL_HTTP_ERROR_502"));
            }
            if self.mode == "modelrpc" {
                return Err(ControlError::new("RPC_TIMEOUT"));
            }
            let mut event = self.probe.generate(request)?;
            event["tool_calls"][0]["timeout_ms"] = json!(3_000);
            Ok(event)
        }
    }
    for mode in ["complete", "model502", "modelrpc", "unconfirmed", "total"] {
        let mut p = plan_with_test_tool();
        p["deadline_at_ms"] = json!(1_800_000_002_100u64);
        p["limits"]["finalize_reserve_ms"] = json!(1_550);
        p["tools"][0]["config"]["data"]["timeout_ms"] = json!(3_000);
        p = seal_plan(&p).unwrap();
        let schema = ContractSchema::bundled();
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let python = std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into());
        let mut command = Command::new(python);
        if std::env::var("UENV_TEST_INSTALLED_PACKAGES").as_deref() != Ok("1") {
            command.env(
                "PYTHONPATH",
                format!(
                    "{}:{}",
                    root.join("python/uenv_sdk/src").display(),
                    root.join("python/uenv_worker/src").display()
                ),
            );
        }
        command.args(["-c",r#"
import asyncio,sys,subprocess
from uenv.sdk import SchemaRegistry
from uenv.sdk.errors import RpcError
from uenv.worker.rpc import RpcPeer
from uenv.worker.agent_context import WorkerAgentContext
peer=None
mode=sys.argv[1]
def prepare(p):return p['tools']
async def execute(call,native):
    subprocess.run([sys.executable,'-c','import time;time.sleep('+('2.1' if mode=='total' else '0.65')+')'],check=True)
    if mode=='unconfirmed':raise RpcError('RPC_TIMEOUT')
    return {'tool_call_id':call['tool_call_id'],'status':'ok','observation':{'content':[],'terminated':False,'episode_truncated':False},'output_truncated':False}
def run(p):
    async def go():
        ctx=WorkerAgentContext(peer,SchemaRegistry.bundled(),[],execute_tool=execute)
        event=await ctx.generate([{'role':'user','content':[]}])
        await ctx.call_tool(event['tool_calls'][0])
        return []
    return asyncio.run(go())
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'ready':lambda p:{'ready':True},'agent.prepare':prepare,'agent.run':run,'host.close':lambda p:{}},start=False)
peer.start();peer.wait()
"#,mode]);
        let process = RpcProcess::spawn(&mut command).unwrap();
        // Import and RPC initialization are outside the episode budget. Begin
        // the real-time cutoff only after the actual Python peer acknowledges.
        assert_eq!(
            process.call("ready", json!({}), 10_000).unwrap()["ready"],
            true
        );
        let clock = WallClock(Instant::now());
        let mut agent = RpcAgentHost {
            process,
            files: Rc::new(RefCell::new(MemoryFileStore::default())),
            readable_artifacts: Rc::new(RefCell::new(BTreeSet::new())),
        };
        let mut model = RpcModel {
            mode,
            probe: ToolCallingModel::default(),
        };
        let mut environment = EnvironmentProbe::default();
        let mut scorer = ScorerProbe::default();
        let mut backend = BackendProbe::default();
        let mut tools = ToolHostProbe::default();
        let mut files = MemoryFileStore::default();
        let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
            .execute(
                &dispatch(&p),
                &mut agent,
                &mut environment,
                Some(&mut scorer),
                &mut backend,
                &mut tools,
                &mut model,
                &mut files,
            )
            .unwrap();
        let manifest: Value =
            serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
        if mode == "complete" {
            assert_eq!(result["execution_status"], "completed", "{result}");
            assert_eq!(result["termination_reason"], "budget_exhausted");
            assert_eq!(manifest["trajectory_status"], "final_complete");
            assert_eq!(result["usage"]["tool_call_count"], 1);
            assert_eq!(environment.finalize_calls, 1);
            assert_eq!(scorer.calls, 1);
            let events = files.read(&manifest["event_segments"][0]).unwrap();
            let events: Vec<Value> = std::str::from_utf8(&events)
                .unwrap()
                .lines()
                .map(|s| serde_json::from_str(s).unwrap())
                .collect();
            let reply = events.iter().find(|e| e["kind"] == "tool_result").unwrap();
            assert!(reply["occurred_at_ms"].as_u64().unwrap() >= 1_800_000_000_550);
        } else {
            assert_eq!(
                manifest["trajectory_status"], "final_partial",
                "{mode}: {result}"
            );
            assert_eq!(
                result["error"]["code"],
                match mode {
                    "model502" => "MODEL_HTTP_ERROR_502",
                    "modelrpc" | "unconfirmed" => "RPC_TIMEOUT",
                    // The effective tool deadline equals the original total;
                    // existing polling reports its tool timeout first.
                    _ => "TOOL_TIMEOUT",
                }
            );
            assert_eq!(environment.finalize_calls, 0);
            assert_eq!(scorer.calls, 0);
            assert!(!tools.frozen && !backend.frozen);
        }
        if mode == "total" {
            assert!(clock.0.elapsed().as_millis() < 3_000);
        }
    }
}

#[test]
fn real_python_rpc_validation_crossing_cutoff_never_admits_tool_execution() {
    use std::process::Command;
    use uenv_runtime::rpc::{RpcAgentHost, RpcProcess};
    let p = plan_with_test_tool();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let cutoff = p["deadline_at_ms"].as_u64().unwrap()
        - p["limits"]["finalize_reserve_ms"].as_u64().unwrap();
    struct ValidationCrosses<'a>(&'a FixedClock, u64, ToolHostProbe);
    impl ToolHost for ValidationCrosses<'_> {
        fn prepare(&mut self, t: &[Value], s: &Value, ms: u64) -> Result<Vec<Value>> {
            self.2.prepare(t, s, ms)
        }
        fn validate_call(&self, b: &Value, c: &Value) -> Result<()> {
            self.2.validate_call(b, c)?;
            self.0.0.set(self.1);
            Ok(())
        }
        fn call_tool(&mut self, b: &Value, c: &Value) -> Result<Value> {
            self.2.call_tool(b, c)
        }
        fn freeze(&mut self, ms: u64) -> Result<()> {
            self.2.freeze(ms)
        }
        fn close(&mut self) -> Result<()> {
            self.2.close()
        }
    }
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut command = Command::new(std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into()));
    if std::env::var("UENV_TEST_INSTALLED_PACKAGES").as_deref() != Ok("1") {
        command.env(
            "PYTHONPATH",
            format!(
                "{}:{}",
                root.join("python/uenv_sdk/src").display(),
                root.join("python/uenv_worker/src").display()
            ),
        );
    }
    command.args(["-c",r#"
import asyncio,sys
from uenv.sdk import SchemaRegistry
from uenv.worker.rpc import RpcPeer
from uenv.worker.agent_context import WorkerAgentContext
peer=None
async def execute(c,n):raise AssertionError('execution must never be admitted')
def run(p):
    async def go():
        ctx=WorkerAgentContext(peer,SchemaRegistry.bundled(),[],execute_tool=execute)
        event=await ctx.generate([{'role':'user','content':[]}]);await ctx.call_tool(event['tool_calls'][0]);return []
    return asyncio.run(go())
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'agent.prepare':lambda p:p['tools'],'agent.run':run,'host.close':lambda p:{}},start=False);peer.start();peer.wait()
"#]);
    let mut agent = RpcAgentHost {
        process: RpcProcess::spawn(&mut command).unwrap(),
        files: Rc::new(RefCell::new(MemoryFileStore::default())),
        readable_artifacts: Rc::new(RefCell::new(BTreeSet::new())),
    };
    let mut tools = ValidationCrosses(&clock, cutoff, ToolHostProbe::default());
    let mut model = ToolCallingModel::default();
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut files = MemoryFileStore::default();
    let result = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed", "{result}");
    assert_eq!(result["termination_reason"], "budget_exhausted");
    assert_eq!(result["usage"]["tool_call_count"], 0);
    assert_eq!(tools.2.executions, 0);
    assert_eq!(environment.finalize_calls, 1);
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
}

struct CountedSummaryAgent;
impl AgentHost for CountedSummaryAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }
    fn run_agent(
        &mut self,
        _: &Value,
        _: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let summary = runtime
            .generate(&json!({"messages":[{"role":"user","content":[]}],"enable_tools":false}))?;
        assert_eq!(runtime.usage().generation_count, 1);
        assert_eq!(runtime.usage().tool_call_count, 0);
        assert_eq!(summary["tools_enabled"], false);
        let response = runtime.generate(&json!([{"role":"user","content":[]}]))?;
        assert_eq!(runtime.usage().generation_count, 2);
        Ok(response["response"].clone())
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn summary_generation_keeps_original_budget_selected_tools_and_trace() {
    let schema = ContractSchema::bundled();
    let mut p = plan_with_test_tool();
    p["limits"]["max_generations"] = json!(2);
    let p = seal_plan(&p).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&p));
    let mut agent = CountedSummaryAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut files = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&p),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed");
    assert_eq!(result["usage"]["generation_count"], 2);
    assert_eq!(model.requests.len(), 2);
    assert_eq!(model.requests[0]["tools"], json!([]));
    assert_eq!(model.requests[1]["tools"], p["tools"]);
    assert_eq!(tools.executions, 0);
    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    let events = files.read(&manifest["event_segments"][0]).unwrap();
    let generations: Vec<Value> = std::str::from_utf8(&events)
        .unwrap()
        .lines()
        .map(|l| serde_json::from_str::<Value>(l).unwrap())
        .filter(|e| e["kind"] == "generation")
        .collect();
    assert_eq!(generations.len(), 2);
    assert_eq!(generations[0]["payload"]["tools_enabled"], false);
    assert_eq!(generations[1]["payload"]["tools_enabled"], true);
}

struct IllegalSummaryModel(ModelProbe);
impl ModelProvider for IllegalSummaryModel {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        let mut event = self.0.generate(request)?;
        event["finish_reason"] = json!("tool_calls");
        event["tool_calls"] = json!([{"generation_id":request["generation_id"],"tool_call_id":"illegal-summary-call",
            "name":"test_tool","arguments":{},"implementation":plan_with_test_tool()["tools"][0]["implementation"]}]);
        Ok(event)
    }
}

#[test]
fn summary_response_cannot_authorize_tools_or_release_started_reservations() {
    let schema = ContractSchema::bundled();
    let p = plan_with_test_tool();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&p));
    let mut agent = CountedSummaryAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = IllegalSummaryModel(ModelProbe::default());
    let mut files = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&p),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "failed");
    assert_eq!(result["error"]["code"], "MODEL_TOOLS_DISABLED");
    assert_eq!(model.0.requests.len(), 1);
    assert_eq!(tools.executions, 0);
    assert_eq!(result["usage"]["generation_count"], 1);
    assert!(result["usage"]["output_token_count"].as_u64().unwrap() > 0);
}

#[test]
fn summary_consumes_the_original_generation_cap() {
    let schema = ContractSchema::bundled();
    let mut p = plan_with_test_tool();
    p["limits"]["max_generations"] = json!(1);
    let p = seal_plan(&p).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&p));
    let mut agent = CountedSummaryAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut files = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&p),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut files,
        )
        .unwrap();
    assert_eq!(model.requests.len(), 1);
    assert_eq!(model.requests[0]["tools"], json!([]));
    assert_eq!(result["usage"]["generation_count"], 1);
    assert_eq!(tools.executions, 0);
}

struct ContextRefusalModel {
    requests: Vec<Value>,
    refused: usize,
    code: &'static str,
    prior_uncertain: bool,
}
impl ModelProvider for ContextRefusalModel {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.requests.push(request.clone());
        if self.prior_uncertain && self.requests.len() == 1 {
            return Err(ControlError::new("MODEL_HTTP_ERROR_400"));
        }
        if self.refused > 0 {
            self.refused -= 1;
            return Err(ControlError::new(self.code));
        }
        ModelProbe::default().generate(request)
    }
}
struct ContextRefusalAgent {
    code: &'static str,
    prior_uncertain: bool,
}
impl AgentHost for ContextRefusalAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }
    fn run_agent(
        &mut self,
        _: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let messages = json!([{"role":"user","content":observation["content"]}]);
        if self.prior_uncertain {
            assert_eq!(
                runtime.generate(&messages).unwrap_err().code,
                "MODEL_HTTP_ERROR_400"
            );
        }
        assert_eq!(runtime.generate(&messages).unwrap_err().code, self.code);
        let summary = runtime.generate(&json!({"messages": messages, "enable_tools": false}))?;
        assert_eq!(summary["tools_enabled"], false);
        let answer = runtime.generate(&messages)?;
        Ok(answer["response"].clone())
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}
fn run_context_refusal_case(
    code: &'static str,
    configured: bool,
    prior_uncertain: bool,
) -> (Value, Value, Vec<Value>) {
    let mut p = plan();
    p["limits"]["max_generations"] = json!(2);
    if prior_uncertain {
        p["limits"]["max_generations"] = json!(3);
    }
    if configured {
        p["model"]["tokenization"] =
            json!({"provider":"vllm","endpoint":"http://model.example/tokenize"});
    }
    let p = seal_plan(&p).unwrap();
    let schema = ContractSchema::bundled();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let mut files = MemoryFileStore::default();
    let mut model = ContextRefusalModel {
        requests: vec![],
        refused: 1,
        code,
        prior_uncertain,
    };
    let r = EpisodeSupervisor::new(&schema, &clock, capabilities(&p))
        .execute(
            &dispatch(&p),
            &mut ContextRefusalAgent {
                code,
                prior_uncertain,
            },
            &mut EnvironmentProbe::default(),
            Some(&mut ScorerProbe::default()),
            &mut BackendProbe::default(),
            &mut ToolHostProbe::default(),
            &mut model,
            &mut files,
        )
        .unwrap();
    let manifest: Value =
        serde_json::from_slice(&files.read(&r["trajectory_ref"]).unwrap()).unwrap();
    let mut events = vec![];
    for reference in manifest["event_segments"].as_array().unwrap() {
        let bytes = files.read(reference).unwrap();
        for line in bytes.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
            events.push(serde_json::from_slice::<Value>(line).unwrap());
        }
    }
    assert_eq!(
        model.requests[1 + usize::from(prior_uncertain)]["enable_tools"],
        false
    );
    if configured && code == "MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED" {
        let refusals: Vec<_> = events
            .iter()
            .filter(|e| e["kind"] == "error" && e["payload"]["code"] == code)
            .collect();
        assert_eq!(refusals.len(), 1);
        assert_eq!(
            refusals[0]["payload"]["operation_id"],
            model.requests[usize::from(prior_uncertain)]["generation_id"]
        );
        assert_eq!(
            events.iter().filter(|e| e["kind"] == "generation").count(),
            2
        );
    }
    (r, manifest, model.requests)
}
#[test]
fn typed_context_refusal_preserves_budget_for_counted_summary_and_resume() {
    let (r, m, requests) =
        run_context_refusal_case("MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED", true, false);
    assert_eq!(r["execution_status"], "completed");
    assert_eq!(r["score"]["status"], "ok");
    assert_eq!(r["usage"]["generation_count"], 2);
    assert_eq!(r["usage"]["output_token_count"], 2);
    assert_eq!(m["trajectory_status"], "final_complete");
    assert_eq!(requests.len(), 3);
    assert_ne!(requests[0]["generation_id"], requests[1]["generation_id"]);
    assert_ne!(requests[1]["generation_id"], requests[2]["generation_id"]);
}
#[test]
fn context_refusal_without_declared_tokenizer_cannot_release_reservation() {
    let (r, m, _) =
        run_context_refusal_case("MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED", false, false);
    assert_eq!(r["execution_status"], "failed");
    assert_eq!(r["error"]["code"], "GENERATION_LIMIT");
    assert_eq!(r["usage"]["generation_count"], 2);
    assert_eq!(m["trajectory_status"], "final_partial");
}
#[test]
fn generic_context_http_error_cannot_release_reservation() {
    let (r, m, _) = run_context_refusal_case("MODEL_HTTP_ERROR_400", true, false);
    assert_eq!(r["execution_status"], "failed");
    assert_eq!(r["error"]["code"], "GENERATION_LIMIT");
    assert_eq!(m["trajectory_status"], "final_partial");
}
#[test]
fn typed_context_refusal_does_not_repair_prior_uncertain_trace() {
    let (r, m, requests) =
        run_context_refusal_case("MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED", true, true);
    // Execution status and trace completeness are independent contracts.
    assert_eq!(r["execution_status"], "completed");
    assert!(r["usage"]["output_token_count"].as_u64().unwrap() > 2);
    assert_eq!(r["usage"]["generation_count"], 3);
    assert_eq!(m["trajectory_status"], "final_partial");
    assert_eq!(requests.len(), 4);
}

#[test]
fn real_python_shared_rpc_consumes_agent_reply_before_finalization() {
    use std::process::Command;
    use uenv_runtime::rpc::{RpcAgentHost, RpcEnvironmentHost, RpcProcess, RpcToolHost};
    for mode in ["reserve", "total", "timeout", "wrong_id"] {
        let p = plan();
        let schema = ContractSchema::bundled();
        let clock = FixedClock(Cell::new(1_800_000_000_100));
        let mut budget = BudgetEnforcer::from_dispatch(&dispatch(&p), &clock).unwrap();
        let mut trace = uenv_runtime::runtime::TrajectoryWriter::from_plan(&p, &schema).unwrap();
        let mut model = ModelProbe::default();
        let mut local_tools = ToolHostProbe::default();
        let observation = json!({"content":[],"terminated":false,"episode_truncated":false});
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let mut command =
            Command::new(std::env::var("UENV_TEST_PYTHON").unwrap_or("python3".into()));
        if std::env::var("UENV_TEST_INSTALLED_PACKAGES").as_deref() != Ok("1") {
            command.env(
                "PYTHONPATH",
                format!(
                    "{}:{}",
                    root.join("python/uenv_sdk/src").display(),
                    root.join("python/uenv_worker/src").display()
                ),
            );
        }
        command.args(["-c", r#"
import sys,time
from uenv.worker.rpc import RpcPeer
peer=None
mode=sys.argv[1]
def run(p):
    if mode=='wrong_id':
        peer._send({'jsonrpc':'2.0','id':'unexpected-response','result':[]})
    time.sleep(0.15 if mode=='reserve' else 0.5)
    return peer.request('generate',[{'role':'user','content':[]}],timeout=2)
def finalize(p):
    time.sleep(0.3)
    return []
peer=RpcPeer(sys.stdin.buffer,sys.stdout.buffer,{'ready':lambda p:True,'agent.run':run,'tools.freeze':lambda p:None,'environment.finalize':finalize,'host.close':lambda p:None},start=False)
peer.start();peer.wait()
"#, mode]);
        let process = RpcProcess::spawn(&mut command).unwrap();
        assert_eq!(process.call("ready", json!({}), 10_000).unwrap(), true);
        let files: Rc<RefCell<dyn FileStore>> = Rc::new(RefCell::new(MemoryFileStore::default()));
        let readable = Rc::new(RefCell::new(BTreeSet::new()));
        let mut agent = RpcAgentHost {
            process: process.clone(),
            files: files.clone(),
            readable_artifacts: readable.clone(),
        };
        let mut environment = RpcEnvironmentHost {
            process: process.clone(),
            files,
            readable_artifacts: readable,
        };
        let mut shared_tools = RpcToolHost::new(process.clone());
        let mut runtime = AgentRuntime::new(
            &p,
            &schema,
            &clock,
            &uenv_common::ports::NEVER_CANCELLED,
            &mut local_tools,
            &mut model,
            &mut budget,
            &mut trace,
            &observation,
        )
        .unwrap();
        let deadline = p["deadline_at_ms"].as_u64().unwrap();
        if mode == "reserve" {
            clock
                .0
                .set(deadline - p["limits"]["finalize_reserve_ms"].as_u64().unwrap());
        } else if mode == "total" {
            clock.0.set(deadline);
        }
        let usage_before = runtime.usage().to_value();
        let error = agent
            .run_agent(
                &p["task"],
                &observation,
                &mut runtime,
                if mode == "timeout" { 80 } else { 2_000 },
            )
            .unwrap_err();
        let expected = match mode {
            "reserve" => "FINALIZE_RESERVE_REACHED",
            "total" => "EPISODE_TIMEOUT",
            "timeout" => "RPC_TIMEOUT",
            _ => "RPC_RESPONSE_ID_MISMATCH",
        };
        assert_eq!(error.code, expected, "{mode}");
        assert_eq!(runtime.usage().to_value(), usage_before, "{mode}");
        runtime.require_no_pending_tool().unwrap();
        if mode == "reserve" {
            // Production uses this same peer for Agent, tools and Environment.
            // Its matching outer response must be consumed before handoff.
            shared_tools.freeze(2_000).unwrap();
            assert_eq!(environment.finalize(&json!([]), 2_000).unwrap(), json!([]));
            process.shutdown().unwrap();
        } else {
            process.close();
        }
        assert!(model.requests.is_empty(), "{mode}");
        assert_eq!(local_tools.executions, 0, "{mode}");
        eprintln!("SHARED_RPC_BOUNDARY_VALIDATED={mode}");
    }
}

#[test]
fn scorer_failure_keeps_only_authorized_exported_diagnostics() {
    struct Diagnostics {
        references: Vec<Value>,
        allowed: Value,
    }
    impl ScoringContext for Diagnostics {
        fn exported_artifacts(&self) -> Vec<Value> {
            self.references.clone()
        }
        fn can_publish_artifact(&self, r: &Value) -> Result<bool> {
            Ok(*r == self.allowed)
        }
        fn scoring_sandbox(
            &mut self,
            _: &uenv_runtime::ports::ScoringSandboxRequest,
        ) -> Result<Value> {
            unreachable!()
        }
        fn read_artifact(&self, r: &Value) -> Result<Vec<u8>> {
            if *r != self.allowed {
                return Err(ControlError::new("SCORING_ARTIFACT_ACCESS_DENIED"));
            }
            Ok(b"diagnostic".to_vec())
        }
        fn remaining_timeout_ms(&self) -> Result<u64> {
            Ok(1000)
        }
    }
    let plan = plan();
    let own = json!({"uri":"memory://report","digest":format!("sha256:{}", "0".repeat(64)),
        "size_bytes":10,"media_type":"application/json"});
    let foreign = json!({"uri":"memory://private","digest":format!("sha256:{}", "1".repeat(64)),
        "size_bytes":10,"media_type":"application/json"});
    let request = json!({"task":plan["task"],"final_answer":[],
        "trajectory_ref":own,"private_data":plan["private_data"]});
    let mut context = Diagnostics {
        references: vec![own.clone(), foreign, json!({})],
        allowed: own.clone(),
    };
    let score = run_score(
        &ContractSchema::bundled(),
        &mut FailingScorer { closed: false },
        &plan["dataset_package"],
        &request,
        &mut context,
    );
    assert_eq!(score["status"], "error");
    assert_eq!(score["reward"], Value::Null);
    assert_eq!(score["error"]["message"], "SCORER_PROCESS_CRASH");
    assert_eq!(score["evidence"], json!([own]));
}

// ---------- R2 durable checkpoint: pause at a safe boundary, then resume ----------

#[derive(Default)]
struct MemoryCheckpointInner {
    operations: std::collections::BTreeMap<String, (String, String, Option<Value>)>,
    states: std::collections::BTreeMap<String, Value>,
    generation: u64,
    last_manifest: Option<Value>,
    pause: bool,
    pause_after_generation: u64,
}

struct MemoryLedger(Rc<RefCell<MemoryCheckpointInner>>);

impl uenv_runtime::ports::OperationLedger for MemoryLedger {
    fn admit(
        &mut self,
        operation_id: &str,
        _kind: &str,
        request_digest: &str,
    ) -> Result<uenv_runtime::ports::OperationAdmission> {
        let mut inner = self.0.borrow_mut();
        match inner.operations.get(operation_id) {
            None => {
                inner.operations.insert(
                    operation_id.to_owned(),
                    (request_digest.to_owned(), "accepted".to_owned(), None),
                );
                Ok(uenv_runtime::ports::OperationAdmission::Execute)
            }
            Some((digest, state, result)) => {
                if digest != request_digest {
                    return Err(ControlError::new(
                        uenv_runtime::checkpoint::CHECKPOINT_DIVERGED,
                    ));
                }
                match state.as_str() {
                    "completed" => Ok(uenv_runtime::ports::OperationAdmission::Replay(
                        result.clone().unwrap(),
                    )),
                    _ => Err(ControlError::new(
                        uenv_runtime::checkpoint::CHECKPOINT_OPERATION_UNKNOWN,
                    )),
                }
            }
        }
    }
}

struct MemorySink(Rc<RefCell<MemoryCheckpointInner>>);

impl uenv_runtime::ports::CheckpointSink for MemorySink {
    fn commit_checkpoint(
        &mut self,
        state: &Value,
        completed: Option<(&str, &Value)>,
    ) -> Result<Value> {
        let mut inner = self.0.borrow_mut();
        if let Some((id, result)) = completed {
            let entry = inner
                .operations
                .get_mut(id)
                .ok_or_else(|| ControlError::new("CHECKPOINT_STATE_INVALID"))?;
            entry.1 = "completed".to_owned();
            entry.2 = Some(result.clone());
        }
        let mut state = state.clone();
        let count = state["next_operation_seq"].as_u64().unwrap();
        state["operations"] = json!((0..count).map(|seq| {
            let id = format!("{}:op:{seq}", state["episode_id"].as_str().unwrap());
            let (digest,_,result) = &inner.operations[&id];
            let result = result.as_ref().unwrap();
            json!({"operation_id":id,"request_digest":digest,"kind":if result.get("generation_id").is_some(){"model"}else{"tool"},"result":result})
        }).collect::<Vec<_>>());
        state["replay_artifacts"] = json!(uenv_runtime::checkpoint::operation_artifact_references(
            &state
        )?);
        let operations = state.as_object_mut().unwrap().remove("operations").unwrap();
        state["operation_log_ref"] = json!({"digest":uenv_runtime::checkpoint::sha256_hex(&uenv_contracts::canonical_bytes(&operations)?)});
        let bytes = uenv_contracts::canonical_bytes(&state)?;
        let digest = uenv_runtime::checkpoint::sha256_hex(&bytes);
        inner.states.insert(digest.clone(), state.clone());
        inner.generation += 1;
        let manifest = json!({
            "checkpoint_id": format!("test:g{}", inner.generation),
            "episode_id": state["episode_id"],
            "epoch": state["epoch"],
            "generation": inner.generation,
            "attempt_id": state["attempt_id"],
            "state_ref": {"digest": digest},
            "plan_digest": state["plan_digest"],
            "next_operation_seq": state["next_operation_seq"],
            "created_at_ms": 0,
        });
        inner.last_manifest = Some(manifest.clone());
        Ok(manifest)
    }

    fn pause_requested(&mut self) -> bool {
        let inner = self.0.borrow();
        inner.pause && inner.generation >= inner.pause_after_generation.max(1)
    }

    fn last_manifest(&self) -> Option<Value> {
        self.0.borrow().last_manifest.clone()
    }
}

/// Two generations with fixed prompts; the agent re-drives the same script
/// after a resume, so the first generation must be replayed from the ledger.
struct TwoStepAgent;

impl AgentHost for TwoStepAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }

    fn run_agent(
        &mut self,
        _: &Value,
        _: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let first = runtime.generate(
            &json!([{"role": "user", "content": [{"kind": "text", "text": "step one"}]}]),
        )?;
        let second = runtime.generate(&json!([
            {"role": "user", "content": [{"kind": "text", "text": "step two"}]},
            {"role": "assistant", "content": first["response"]},
        ]))?;
        Ok(second["response"].clone())
    }

    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn paused_episode_resumes_without_repeating_completed_operations() {
    let schema = ContractSchema::bundled();
    let mut base_plan = plan();
    base_plan["limits"]["max_generations"] = json!(2);
    let base_plan = seal_plan(&base_plan).unwrap();
    let episode_id = base_plan["episode_id"].as_str().unwrap().to_owned();
    let epoch = format!("{episode_id}:a1");
    let inner = Rc::new(RefCell::new(MemoryCheckpointInner::default()));
    inner.borrow_mut().pause = true;

    // Attempt 1: the pause takes effect after the first committed checkpoint.
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&base_plan))
        .with_checkpointing(
            Box::new(MemoryLedger(inner.clone())),
            Box::new(MemorySink(inner.clone())),
            epoch.clone(),
        );
    let mut agent = TwoStepAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let paused = supervisor
        .execute(
            &dispatch(&base_plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(paused["execution_status"], "paused", "{paused}");
    assert_eq!(
        model.requests.len(),
        1,
        "only the first generation executed"
    );
    // Every recorded trajectory event, including the paused terminal event,
    // must satisfy the bundled contract.
    let manifest: Value =
        serde_json::from_slice(&artifacts.read(&paused["trajectory_ref"]).unwrap()).unwrap();
    let events_bytes = artifacts.read(&manifest["event_segments"][0]).unwrap();
    for line in std::str::from_utf8(&events_bytes).unwrap().lines() {
        let event: Value = serde_json::from_str(line).unwrap();
        schema.validate("TrajectoryEvent", &event).unwrap();
    }
    let manifest = paused["checkpoint"].clone();
    assert_eq!(manifest["generation"], 1);
    let state = inner.borrow().states[manifest["state_ref"]["digest"].as_str().unwrap()].clone();
    assert_eq!(state["next_operation_seq"], 1);

    // Attempt 2: resume. The completed generation replays from the ledger,
    // the environment is not reset, and usage continues from the checkpoint.
    inner.borrow_mut().pause = false;
    let mut resumed_plan = base_plan.clone();
    resumed_plan["attempt_id"] = json!(base_plan["attempt_id"].as_u64().unwrap() + 1);
    resumed_plan["checkpoint_resume"] = json!({"manifest": manifest, "state": state});
    let resumed_plan = seal_plan(&resumed_plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&resumed_plan))
        .with_checkpointing(
            Box::new(MemoryLedger(inner.clone())),
            Box::new(MemorySink(inner.clone())),
            epoch,
        );
    let lifecycle = Rc::new(RefCell::new(Vec::new()));
    let mut agent = TwoStepAgent;
    let mut environment = EnvironmentProbe {
        lifecycle: Some(lifecycle.clone()),
        ..Default::default()
    };
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&resumed_plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed", "{result}");
    assert_eq!(
        model.requests.len(),
        1,
        "the completed generation must replay, not re-execute"
    );
    assert_eq!(result["usage"]["generation_count"], 2);
    assert_eq!(
        lifecycle
            .borrow()
            .iter()
            .filter(|event| **event == "environment.reset")
            .count(),
        1,
        "resume re-initializes environment state via reset exactly once"
    );
}

/// Model that asks for one tool call until the conversation contains a
/// tool result, then answers. Deciding from the messages (not a call
/// counter) keeps its behavior identical across an original attempt and
/// a re-driven resume.
#[derive(Default)]
struct ToolThenAnswerModel {
    requests: Vec<Value>,
}

impl ModelProvider for ToolThenAnswerModel {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.requests.push(request.clone());
        let mut event = json!({
            "generation_id": request["generation_id"], "model_id": request["model"]["model_id"],
            "source": request["model"]["source"], "messages": request["messages"],
            "response": [], "output_token_count": 1, "finish_reason": "tool_calls", "duration_ms": 1,
        });
        let saw_tool_result = request["messages"]
            .as_array()
            .is_some_and(|messages| messages.iter().any(|m| m["role"] == "tool"));
        if saw_tool_result {
            event["response"] = json!([{"kind": "text", "text": "done"}]);
            event["finish_reason"] = json!("stop");
        } else {
            let tool = &request["tools"][0];
            event["tool_calls"] = json!([{
                "tool_call_id": "model-call-1", "generation_id": request["generation_id"],
                "name": tool["name"].clone(),
                "implementation": tool["implementation"],
                "arguments": {},
                "timeout_ms": 1000,
            }]);
        }
        Ok(event)
    }
}

/// PlainAgent-shaped driver: builds every request from the observation it
/// was handed, so a resume that hands it anything but the initial
/// observation re-drives a different script and must diverge.
struct ObservationToolAgent;

impl AgentHost for ObservationToolAgent {
    fn prepare(&mut self, _: &Value, tools: &[Value], _: &str, _: u64) -> Result<Vec<Value>> {
        Ok(tools.to_vec())
    }

    fn run_agent(
        &mut self,
        _: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        _: u64,
    ) -> Result<Value> {
        let mut messages = json!([{"role": "user", "content": observation["content"]}]);
        let first = runtime.generate(&messages)?;
        if first["finish_reason"] != "tool_calls" {
            return Ok(first["response"].clone());
        }
        let call = first["tool_calls"][0].clone();
        let result = runtime.step(&call)?;
        messages.as_array_mut().unwrap().extend([
            json!({"role": "assistant", "content": first["response"], "tool_calls": first["tool_calls"]}),
            json!({"role": "tool", "tool_call_id": result["tool_call_id"], "content": result["observation"]["content"]}),
        ]);
        let second = runtime.generate(&messages)?;
        Ok(second["response"].clone())
    }

    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn resume_after_tool_checkpoint_replays_prefix_and_continues() {
    let schema = ContractSchema::bundled();
    let mut base_plan = plan_with_test_tool();
    base_plan["limits"]["max_generations"] = json!(2);
    let base_plan = seal_plan(&base_plan).unwrap();
    let episode_id = base_plan["episode_id"].as_str().unwrap().to_owned();
    let epoch = format!("{episode_id}:a1");
    let inner = Rc::new(RefCell::new(MemoryCheckpointInner::default()));
    inner.borrow_mut().pause = true;
    // Pause only once the tool call has also committed, so the checkpoint
    // observation has advanced past the initial one.
    inner.borrow_mut().pause_after_generation = 2;

    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&base_plan))
        .with_checkpointing(
            Box::new(MemoryLedger(inner.clone())),
            Box::new(MemorySink(inner.clone())),
            epoch.clone(),
        );
    let mut agent = ObservationToolAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ToolThenAnswerModel::default();
    let mut artifacts = MemoryFileStore::default();
    let paused = supervisor
        .execute(
            &dispatch(&base_plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(paused["execution_status"], "paused", "{paused}");
    assert_eq!(model.requests.len(), 1);
    assert_eq!(tools.executions, 1);
    let manifest = paused["checkpoint"].clone();
    assert_eq!(manifest["generation"], 2);
    let state = inner.borrow().states[manifest["state_ref"]["digest"].as_str().unwrap()].clone();
    assert_eq!(state["next_operation_seq"], 2);
    // The checkpoint's latest observation is the tool result, not the
    // initial observation the agent must re-drive from.
    assert_ne!(
        state["current_observation"]["content"],
        json!([{"kind": "text", "text": "2+3?"}])
    );

    inner.borrow_mut().pause = false;
    let mut resumed_plan = base_plan.clone();
    resumed_plan["attempt_id"] = json!(base_plan["attempt_id"].as_u64().unwrap() + 1);
    resumed_plan["checkpoint_resume"] = json!({"manifest": manifest, "state": state});
    let resumed_plan = seal_plan(&resumed_plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&resumed_plan))
        .with_checkpointing(
            Box::new(MemoryLedger(inner.clone())),
            Box::new(MemorySink(inner)),
            epoch,
        );
    let mut agent = ObservationToolAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ToolThenAnswerModel::default();
    let mut artifacts = MemoryFileStore::default();
    let result = supervisor
        .execute(
            &dispatch(&resumed_plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .unwrap();
    assert_eq!(result["execution_status"], "completed", "{result}");
    assert_eq!(
        model.requests.len(),
        1,
        "the first generation must replay, not re-execute"
    );
    assert_eq!(tools.executions, 0, "the completed tool call must replay");
    assert_eq!(result["usage"]["generation_count"], 2);
    assert_eq!(result["usage"]["tool_call_count"], 1);
}

#[test]
fn resume_with_tampered_checkpoint_state_is_rejected() {
    let schema = ContractSchema::bundled();
    let base_plan = plan();
    let mut resumed_plan = base_plan.clone();
    resumed_plan["attempt_id"] = json!(base_plan["attempt_id"].as_u64().unwrap() + 1);
    resumed_plan["checkpoint_resume"] = json!({
        "manifest": {
            "episode_id": base_plan["episode_id"],
            "epoch": "e:a1",
            "generation": 1,
            "attempt_id": 1,
            "state_ref": {"digest": format!("sha256:{}", "0".repeat(64))},
            "plan_digest": "sha256:deadbeef",
            "next_operation_seq": 1,
        },
        "state": {
            "version": uenv_runtime::checkpoint::CHECKPOINT_STATE_VERSION,
            "episode_id": base_plan["episode_id"],
            "epoch": "e:a1",
            "plan_digest": "sha256:deadbeef",
            "next_operation_seq": 1,
        },
    });
    let resumed_plan = seal_plan(&resumed_plan).unwrap();
    let clock = FixedClock(Cell::new(1_800_000_000_100));
    let supervisor = EpisodeSupervisor::new(&schema, &clock, capabilities(&resumed_plan));
    let mut agent = TwoStepAgent;
    let mut environment = EnvironmentProbe::default();
    let mut scorer = ScorerProbe::default();
    let mut backend = BackendProbe::default();
    let mut tools = ToolHostProbe::default();
    let mut model = ModelProbe::default();
    let mut artifacts = MemoryFileStore::default();
    let error = supervisor
        .execute(
            &dispatch(&resumed_plan),
            &mut agent,
            &mut environment,
            Some(&mut scorer),
            &mut backend,
            &mut tools,
            &mut model,
            &mut artifacts,
        )
        .err()
        .unwrap();
    assert_eq!(error.code, "CHECKPOINT_PLAN_MISMATCH");
}
