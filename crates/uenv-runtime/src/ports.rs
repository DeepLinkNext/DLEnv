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
    fn open_observed(
        &mut self,
        backend: &Value,
        runtime: Option<&Value>,
        internet_access: bool,
        timeout_ms: u64,
        _observer: Option<&dyn AttemptObserver>,
    ) -> Result<Value> {
        self.open(backend, runtime, internet_access, timeout_ms)
    }
    /// Makes the attempt filesystem/session immutable for final scoring.
    fn freeze(&mut self, remaining_timeout_ms: u64) -> Result<()>;
    fn scoring_sandbox(
        &mut self,
        request: &ScoringSandboxRequest,
        timeout_ms: u64,
    ) -> Result<Value>;
    /// Optional per-attempt telemetry, retained after close when supported.
    /// Missing or unreadable telemetry must not be treated as zero usage.
    fn resource_sample(&self) -> Option<Value> {
        None
    }
    /// Directory whose contents form the attempt workspace snapshot, when the
    /// backend keeps the workspace on the Worker filesystem. `None` means the
    /// backend cannot snapshot (for example a remote instance); a checkpoint
    /// then records no workspace snapshot and resume must re-attach or fail
    /// explicitly rather than pretend the workspace survived.
    fn workspace_dir(&self) -> Option<std::path::PathBuf> {
        None
    }
    /// Replace the reset tree with the verified, bounded content-block snapshot.
    fn restore_workspace(
        &mut self,
        _snapshot: &Value,
        _files: &dyn uenv_common::ports::FileStore,
        _timeout_ms: u64,
    ) -> Result<()> {
        Err(crate::ControlError::new("WORKSPACE_RESTORE_UNSUPPORTED"))
    }
    /// Capture a consistent workspace while task processes cannot write it.
    /// Backends with no workspace return None; stateful remote backends must
    /// reject checkpointing until they implement their own snapshot contract.
    fn snapshot_workspace(
        &mut self,
        _files: &mut dyn uenv_common::ports::FileStore,
        _timeout_ms: u64,
    ) -> Result<Option<Value>> {
        match self.workspace_dir() {
            Some(_) => Err(crate::ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED")),
            None => Ok(None),
        }
    }
    fn close(&mut self) -> Result<()>;
    /// Call the observer after stopping task processes, before releasing the counters.
    fn close_with_resource_boundary(
        &mut self,
        _ending: &mut dyn FnMut(Option<&Value>),
    ) -> Result<()> {
        self.close()
    }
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
    /// Whether Agent, Environment and selected tools can reconstruct all
    /// non-workspace state by replaying the committed operation prefix.
    fn checkpoint_replay_safe(&mut self, _timeout_ms: u64) -> Result<bool> {
        Ok(false)
    }
    /// Revokes admission and settles or cancels in-flight calls before backend freeze and scoring.
    /// Stops tool-owned background writers; success means no later writes.
    fn freeze(&mut self, remaining_timeout_ms: u64) -> Result<()>;
    fn close(&mut self) -> Result<()>;
}

/// Outcome of admitting one side-effecting operation against the durable
/// operation ledger used for checkpoint resume.
pub enum OperationAdmission {
    /// The operation has not run in this ledger epoch; execute it now.
    Execute,
    /// The operation already completed in this ledger epoch with a verified
    /// identical request; replay the recorded result instead of re-executing.
    Replay(Value),
}

/// Durable record of model/tool operations for one rollout ledger epoch.
/// Implementations must persist `accepted` before the caller executes, and
/// `completed` (with the exact result) before the result is delivered onward.
/// An operation left `accepted` after a crash is *unknown*: admission of the
/// same operation id must fail rather than blindly re-executing it.
pub trait OperationLedger {
    fn admit(
        &mut self,
        operation_id: &str,
        kind: &str,
        request_digest: &str,
    ) -> Result<OperationAdmission>;
}

/// Sink for durable checkpoint commits at safe boundaries (no operation in
/// flight). `commit_checkpoint` returns the committed manifest; the caller
/// treats a checkpoint as resumable only after this returns successfully.
pub trait AttemptObserver {
    fn phase(&self, phase: &'static str);
    fn task_scope_ready(&self, _group: &std::path::Path) {}
    fn restored_workspace_payload(&self, _bytes: u64) {}
    fn task_scope_ending(&self, _memory_peak_bytes: Option<u64>) {}
    fn phase_activity(&self) -> Vec<Value> {
        Vec::new()
    }
    fn phase_memory(&self) -> Vec<Value> {
        Vec::new()
    }
}
pub trait CheckpointSink {
    /// Starts the whole snapshot + durable commit interval, not just SQL time.
    fn checkpoint_started(&mut self) {}
    /// Commit the completed operation and this safe boundary atomically.
    /// The state object includes the complete verified replay prefix; no
    /// completed row may become durable without its corresponding usage.
    fn commit_checkpoint(
        &mut self,
        state: &Value,
        completed: Option<(&str, &Value)>,
    ) -> Result<Value>;
    /// Drop recoverable boundaries when component state becomes unsupported.
    fn invalidate(&mut self) -> Result<()> {
        Ok(())
    }
    /// Whether a pause was requested for this episode; polled only at safe
    /// boundaries, never interrupts an in-flight operation.
    fn pause_requested(&mut self) -> bool {
        false
    }
    fn last_manifest(&self) -> Option<Value> {
        None
    }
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
    /// Dataset-owned submission collection; default environments preserve the answer.
    fn finalize(&mut self, answer: &Value, _remaining_timeout_ms: u64) -> Result<Value> {
        Ok(answer.clone())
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
    /// Only artifacts explicitly exported by this scoring invocation.
    fn exported_artifacts(&self) -> Vec<Value> {
        Vec::new()
    }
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
    Open {},
    ConfigureBindings {
        session_id: u64,
        bindings: Vec<ScoringBinding>,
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
        #[serde(with = "workspace_bytes")]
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
            | Self::ConfigureBindings { session_id, .. }
            | Self::Read { session_id, .. }
            | Self::Write { session_id, .. }
            | Self::Export { session_id, .. }
            | Self::Close { session_id } => Some(*session_id),
        }
    }
}

/// Sources resolve only within the active grading workspace; destinations are image-local.
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct ScoringBinding {
    pub source: String,
    pub destination: String,
}

/// File bytes remain typed internally; only the private JSON boundary uses base64.
pub const WORKSPACE_CHUNK_SIZE: usize = 256 * 1024;

#[derive(Debug, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct ScoringFileChunk {
    #[serde(with = "workspace_bytes")]
    pub content: Vec<u8>,
}

mod workspace_bytes {
    use super::WORKSPACE_CHUNK_SIZE;
    use base64::Engine;
    use base64::engine::general_purpose::STANDARD;
    use serde::{Deserialize, Deserializer, Serializer};

    pub fn serialize<S: Serializer>(bytes: &[u8], serializer: S) -> Result<S::Ok, S::Error> {
        if bytes.len() > WORKSPACE_CHUNK_SIZE {
            return Err(serde::ser::Error::custom("WORKSPACE_FILE_LIMIT"));
        }
        serializer.serialize_str(&STANDARD.encode(bytes))
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<u8>, D::Error> {
        let encoded = String::deserialize(deserializer)?;
        if encoded.len() > WORKSPACE_CHUNK_SIZE.div_ceil(3) * 4 {
            return Err(serde::de::Error::custom("WORKSPACE_FILE_LIMIT"));
        }
        let bytes = STANDARD.decode(encoded).map_err(serde::de::Error::custom)?;
        if bytes.len() > WORKSPACE_CHUNK_SIZE {
            return Err(serde::de::Error::custom("WORKSPACE_FILE_LIMIT"));
        }
        Ok(bytes)
    }
}

#[cfg(test)]
mod workspace_transport_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn bounded_binary_chunks() {
        for bytes in [vec![], vec![0, 255, 128], vec![255; WORKSPACE_CHUNK_SIZE]] {
            let value = serde_json::to_value(ScoringFileChunk {
                content: bytes.clone(),
            })
            .unwrap();
            assert!(value["content"].is_string());
            let decoded: ScoringFileChunk = serde_json::from_value(value.clone()).unwrap();
            assert_eq!(decoded.content, bytes);
            let request:ScoringSandboxRequest=serde_json::from_value(json!({"operation":"write","session_id":1,"path":"x","offset":0,"content":value["content"]})).unwrap();
            match request {
                ScoringSandboxRequest::Write { content, .. } => assert_eq!(content, bytes),
                _ => panic!(),
            }
        }
        assert!(
            serde_json::to_value(ScoringFileChunk {
                content: vec![0; WORKSPACE_CHUNK_SIZE + 1]
            })
            .is_err()
        );
    }

    #[test]
    fn rejects_invalid_and_oversized_encoding() {
        for content in [
            json!([0, 255]),
            json!(null),
            json!("%%%="),
            json!("/x=="),
            json!("AAAA\n"),
            json!("A".repeat(WORKSPACE_CHUNK_SIZE.div_ceil(3) * 4 + 4)),
            json!("A".repeat(WORKSPACE_CHUNK_SIZE.div_ceil(3) * 4)),
        ] {
            assert!(
                serde_json::from_value::<ScoringFileChunk>(json!({"content":content})).is_err()
            );
        }
    }
}
