use crate::Result;
use crate::runtime::AgentRuntime;
use serde_json::Value;
/// A backend instance owns one attempt. Dataset names are never passed here.
pub trait Backend {
    fn open(
        &mut self,
        backend: &Value,
        runtime: Option<&Value>,
        internet_access: bool,
        remaining_timeout_ms: u64,
    ) -> Result<Value>;
    /// Makes the attempt filesystem/session immutable for final scoring.
    fn freeze(&mut self, remaining_timeout_ms: u64) -> Result<()>;
    fn scoring_sandbox(
        &mut self,
        request: &ScoringSandboxRequest,
        timeout_ms: u64,
    ) -> Result<Value>;
    fn close(&mut self) -> Result<()>;
}

/// Attempt-scoped tool router. Its implementation dispatches agent_state,
/// sandbox, and external_service bindings without changing the selected set.
pub trait ToolHost {
    /// Only admitted public inputs and actual file writes in this attempt.
    fn can_read_artifact(&self, _reference: &Value) -> Result<bool> {
        Ok(false)
    }
    /// Binds every selected tool to the attempt and returns the actual routable
    /// table. The Supervisor compares this table with ExecutionPlan.tools.
    fn prepare(
        &mut self,
        tools: &[Value],
        session: &Value,
        remaining_timeout_ms: u64,
    ) -> Result<Vec<Value>>;
    /// Validate selected tool argument schema before Worker counts or executes it.
    fn validate_call(&self, binding: &Value, call: &Value) -> Result<()>;
    fn call_tool(&mut self, binding: &Value, call: &Value) -> Result<Value>;
    /// Revokes admission and settles or cancels in-flight calls before backend freeze and scoring.
    /// Stops tool-owned background writers; success means no later writes.
    fn freeze(&mut self, remaining_timeout_ms: u64) -> Result<()>;
    fn close(&mut self) -> Result<()>;
}

/// Converts the selected model API using command.tools as the only tool table.
/// Descriptions/input schemas come from these registered component versions.
/// Native tool requests become ToolCall values; control fields come from the
/// command and bindings, never from model-authored configuration.
pub trait ModelProvider {
    fn generate(&mut self, request: &Value) -> Result<Value>;
}

/// Role-limited view of the managed Python host that runs the selected Environment.
pub trait EnvironmentHost {
    /// Worker-authorized task files and actual writes, never references merely returned by Python.
    fn can_read_artifact(&self, _reference: &Value) -> Result<bool> {
        Ok(false)
    }

    fn prepare(
        &mut self,
        dataset_package: &Value,
        session: &Value,
        remaining_timeout_ms: u64,
    ) -> Result<()>;
    fn reset(&mut self, task: &Value, seed: u64, remaining_timeout_ms: u64) -> Result<Value>;
    /// Private scoring state; the host validates the package's registered state model.
    fn state_snapshot(&mut self, _remaining_timeout_ms: u64) -> Result<Option<Value>> {
        Ok(None)
    }
    fn close(&mut self) -> Result<()>;
}

/// Role-limited view of the same host protocol for the selected AgentRunner.
pub trait AgentHost {
    /// Starts the selected Agent and returns the tools actually visible to its
    /// model. This catches hidden native tools as well as missing adapters.
    fn prepare(
        &mut self,
        agent: &Value,
        tools: &[Value],
        model_id: &str,
        remaining_timeout_ms: u64,
    ) -> Result<Vec<Value>>;
    /// Returns ContentPart[]: explicit final_answer, including an intentional empty list.
    fn run_agent(
        &mut self,
        task: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        remaining_timeout_ms: u64,
    ) -> Result<Value>;
    fn close(&mut self) -> Result<()>;
}

pub trait ScoringContext {
    /// Reading private scoring inputs does not authorize publishing them as evidence.
    fn can_publish_artifact(&self, _reference: &Value) -> Result<bool> {
        Ok(false)
    }
    fn scoring_sandbox(&mut self, request: &ScoringSandboxRequest) -> Result<Value>;
    fn read_artifact(&self, reference: &Value) -> Result<Vec<u8>>;
    fn open_artifact(&self, reference: &Value) -> Result<Box<dyn std::io::Read>> {
        Ok(Box::new(std::io::Cursor::new(
            self.read_artifact(reference)?,
        )))
    }
    fn remaining_timeout_ms(&self) -> Result<u64>;
}

/// Managed Python scoring host. One attempt invokes the selected Scorer at most once.
pub trait ScorerHost {
    fn score(
        &mut self,
        dataset_package: &Value,
        request: &Value,
        context: &mut dyn ScoringContext,
    ) -> Result<Value>;
    fn close(&mut self) -> Result<()>;
}

/// Operations available only during one active Scorer invocation.
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize)]
#[serde(tag = "operation", rename_all = "snake_case", deny_unknown_fields)]
pub enum ScoringSandboxRequest {
    Open {
        copy_task_workspace: bool,
    },
    Run {
        session_id: u64,
        argv: Vec<String>,
        cwd: String,
        timeout_ms: Option<u64>,
    },
    Read {
        session_id: u64,
        path: String,
        offset: u64,
    },
    Write {
        session_id: u64,
        path: String,
        offset: u64,
        content: Vec<u8>,
    },
    Export {
        session_id: u64,
        path: String,
        media_type: String,
    },
    Close {
        session_id: u64,
    },
}
impl ScoringSandboxRequest {
    pub fn session_id(&self) -> Option<u64> {
        match self {
            Self::Open { .. } => None,
            Self::Run { session_id, .. }
            | Self::Read { session_id, .. }
            | Self::Write { session_id, .. }
            | Self::Export { session_id, .. }
            | Self::Close { session_id } => Some(*session_id),
        }
    }
}
