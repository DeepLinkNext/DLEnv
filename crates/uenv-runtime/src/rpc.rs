//! Attempt-local duplex RPC. The Worker owns child lifetime and deadlines.
//! No public listener, credentials, Python executors or shell commands are
//! exposed to the Agent. Nested callbacks use the same inherited pipes.
use std::cell::Cell;
use std::cell::RefCell;
use std::io::BufRead;
use std::io::BufReader;
use std::io::Read;
use std::io::Write;
use std::process::Child;
use std::process::Command;
use std::process::Stdio;
use std::rc::Rc;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::sync::atomic::Ordering;
use std::sync::mpsc;
use std::sync::mpsc::Receiver;
use std::sync::mpsc::RecvTimeoutError;
use std::sync::mpsc::SyncSender;
use std::time::Duration;
use std::time::Instant;

use crate::ControlError;
use crate::Result;
use crate::ports::AgentHost;
use crate::ports::EnvironmentHost;
use crate::ports::ModelProvider;
use crate::ports::ScorerHost;
use crate::ports::ScoringContext;
use crate::ports::ToolHost;
use crate::runtime::AgentRuntime;
use serde_json::Value;
use serde_json::json;
use uenv_common::ports::Cancellation;
use uenv_common::ports::FileStore;

const MAX_FRAME: usize = 8 * 1024 * 1024;

pub struct RpcProcess {
    child: RefCell<Child>,
    outgoing: SyncSender<Vec<u8>>,
    incoming: Receiver<Result<Value>>,
    next_id: Cell<u64>,
    closed: Cell<bool>,
    cancellation: RpcCancellation,
}

#[derive(Clone, Default)]
pub struct RpcCancellation(Arc<AtomicBool>);
impl RpcCancellation {
    pub fn cancel(&self) {
        self.0.store(true, Ordering::SeqCst);
    }
}
impl Cancellation for RpcCancellation {
    fn is_cancelled(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

impl RpcProcess {
    pub fn spawn(command: &mut Command) -> Result<Rc<Self>> {
        Self::spawn_with_cancellation(command, RpcCancellation::default())
    }
    pub fn spawn_with_cancellation(
        command: &mut Command,
        cancellation: RpcCancellation,
    ) -> Result<Rc<Self>> {
        // Inherit only launch prerequisites. Worker credentials, cloud tokens
        // and database settings must not leak into extension processes.
        // Role-specific variables must be supplied explicitly by the launcher.
        let explicit: Vec<_> = command
            .get_envs()
            .map(|(k, v)| (k.to_os_string(), v.map(std::ffi::OsStr::to_os_string)))
            .collect();
        command.env_clear();
        for name in [
            "PATH",
            "SystemRoot",
            "WINDIR",
            "TEMP",
            "TMP",
            "LANG",
            "LC_ALL",
        ] {
            if let Some(value) = std::env::var_os(name) {
                command.env(name, value);
            }
        }
        for (name, value) in explicit {
            if let Some(value) = value {
                command.env(name, value);
            } else {
                command.env_remove(name);
            }
        }
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        let mut child = command
            .spawn()
            .map_err(|_| ControlError::new("RPC_PROCESS_START_FAILED"))?;
        let mut input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let (tx, incoming) = mpsc::sync_channel(64);
        let write_errors = tx.clone();
        let (outgoing, writes) = mpsc::sync_channel::<Vec<u8>>(8);
        std::thread::spawn(move || {
            while let Ok(bytes) = writes.recv() {
                if input.write_all(&bytes).and_then(|_| input.flush()).is_err() {
                    let _ = write_errors.send(Err(ControlError::new("RPC_WRITE_FAILED")));
                    break;
                }
            }
        });
        std::thread::spawn(move || {
            let mut reader = BufReader::new(output);
            loop {
                let mut bytes = Vec::new();
                let read = reader
                    .by_ref()
                    .take((MAX_FRAME + 1) as u64)
                    .read_until(b'\n', &mut bytes);
                let value = match read {
                    Ok(0) => Err(ControlError::new("RPC_CLOSED")),
                    Ok(_) if bytes.len() > MAX_FRAME || !bytes.ends_with(b"\n") => {
                        Err(ControlError::new("RPC_FRAME_LIMIT"))
                    }
                    Ok(_) => serde_json::from_slice::<Value>(&bytes)
                        .map_err(|_| ControlError::new("RPC_INVALID_FRAME")),
                    Err(_) => Err(ControlError::new("RPC_READ_FAILED")),
                };
                let failed = value.is_err();
                if tx.send(value).is_err() || failed {
                    break;
                }
            }
        });
        Ok(Rc::new(Self {
            child: RefCell::new(child),
            outgoing,
            incoming,
            next_id: Cell::new(0),
            closed: Cell::new(false),
            cancellation,
        }))
    }

    pub fn cancellation(&self) -> RpcCancellation {
        self.cancellation.clone()
    }

    fn send(&self, value: Value) -> Result<()> {
        if self.closed.get() {
            return Err(ControlError::new("RPC_CLOSED"));
        }
        let mut bytes =
            serde_json::to_vec(&value).map_err(|_| ControlError::new("RPC_INVALID_FRAME"))?;
        bytes.push(b'\n');
        if bytes.len() > MAX_FRAME {
            return Err(ControlError::new("RPC_FRAME_LIMIT"));
        }
        self.outgoing
            .try_send(bytes)
            .map_err(|_| ControlError::new("RPC_WRITE_QUEUE_FULL"))
    }

    pub fn call(&self, method: &str, params: Value, timeout_ms: u64) -> Result<Value> {
        self.call_with(method, params, timeout_ms, &mut |method, _| {
            if method == "__poll" {
                Ok(Value::Null)
            } else {
                Err(ControlError::new("RPC_METHOD_NOT_ALLOWED"))
            }
        })
    }

    pub fn call_with(
        &self,
        method: &str,
        params: Value,
        timeout_ms: u64,
        callback: &mut dyn FnMut(&str, &Value) -> Result<Value>,
    ) -> Result<Value> {
        self.call_inner(method, params, timeout_ms, true, callback)
    }

    /// Cancellation stops task work, but must not cancel resource cleanup.
    pub fn shutdown(&self) -> Result<()> {
        if self.closed.get() {
            return Ok(());
        }
        let result = self.call_inner("host.close", json!({}), 5000, false, &mut |method, _| {
            if method == "__poll" {
                Ok(Value::Null)
            } else {
                Err(ControlError::new("RPC_METHOD_NOT_ALLOWED"))
            }
        });
        self.close();
        result.map(|_| ())
    }

    fn call_inner(
        &self,
        method: &str,
        params: Value,
        timeout_ms: u64,
        cancellable: bool,
        callback: &mut dyn FnMut(&str, &Value) -> Result<Value>,
    ) -> Result<Value> {
        if timeout_ms == 0 {
            return Err(ControlError::new("RPC_TIMEOUT"));
        }
        if cancellable && self.cancellation.is_cancelled() {
            self.close();
            return Err(ControlError::new("EPISODE_CANCELLED"));
        }
        let deadline = Instant::now()
            .checked_add(Duration::from_millis(timeout_ms))
            .ok_or_else(|| ControlError::new("RPC_INVALID_TIMEOUT"))?;
        let id = self.next_id.get() + 1;
        self.next_id.set(id);
        let id = format!("rust:{id}");
        self.send(json!({"jsonrpc":"2.0","id":id,"method":method,"params":params}))?;
        let result = (|| {
            loop {
                if cancellable && self.cancellation.is_cancelled() {
                    return Err(ControlError::new("EPISODE_CANCELLED"));
                }
                if Instant::now() >= deadline {
                    return Err(ControlError::new("RPC_TIMEOUT"));
                }
                let frame = match self.incoming.recv_timeout(Duration::from_millis(20)) {
                    Ok(frame) => frame?,
                    Err(RecvTimeoutError::Timeout) => {
                        callback("__poll", &Value::Null)?;
                        continue;
                    }
                    Err(_) => return Err(ControlError::new("RPC_CLOSED")),
                };
                if frame["jsonrpc"] != "2.0" || !frame["id"].is_string() {
                    return Err(ControlError::new("RPC_INVALID_FRAME"));
                }
                if let Some(method) = frame["method"].as_str() {
                    let response = match callback(method, &frame["params"]) {
                        Ok(value) => json!({"jsonrpc":"2.0","id":frame["id"],"result":value}),
                        Err(error) => {
                            let mut data = json!({"code":error.code});
                            if let Some(reference) = error.diagnostic_ref {
                                data["diagnostic_ref"] = reference;
                            }
                            json!({"jsonrpc":"2.0","id":frame["id"],"error":{"code":-32000,"message":"Worker rejected operation","data":data}})
                        }
                    };
                    self.send(response)?;
                } else {
                    if frame["id"] != id {
                        return Err(ControlError::new("RPC_RESPONSE_ID_MISMATCH"));
                    }
                    if let Some(code) = frame.pointer("/error/data/code").and_then(Value::as_str) {
                        let mut error = ControlError::new(code);
                        if let Some(reference) = frame.pointer("/error/data/diagnostic_ref") {
                            uenv_contracts::ContractSchema::bundled()
                                .validate_shape("ArtifactRef", reference)?;
                            error.diagnostic_ref = Some(reference.clone());
                        }
                        return Err(error);
                    }
                    return frame
                        .get("result")
                        .cloned()
                        .ok_or_else(|| ControlError::new("RPC_INVALID_FRAME"));
                }
            }
        })();
        if let Err(error) = &result
            && (error.code.starts_with("RPC_") || error.code == "EPISODE_CANCELLED")
        {
            self.close();
        }
        result
    }

    pub fn close(&self) {
        if self.closed.replace(true) {
            return;
        }
        let mut child = self.child.borrow_mut();
        #[cfg(unix)]
        {
            unsafe extern "C" {
                fn kill(pid: i32, signal: i32) -> i32;
            }
            unsafe {
                kill(-(child.id() as i32), 9);
            }
        }
        let _ = child.kill();
        let _ = child.wait();
    }
}
impl Drop for RpcProcess {
    fn drop(&mut self) {
        self.close();
    }
}

pub struct RpcToolHost {
    process: Rc<RpcProcess>,
    readable: Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
}
impl RpcToolHost {
    pub fn new(process: Rc<RpcProcess>) -> Self {
        Self {
            process,
            readable: Default::default(),
        }
    }
    pub fn with_artifact_access(
        process: Rc<RpcProcess>,
        readable: Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
    ) -> Self {
        Self { process, readable }
    }
}
impl ToolHost for RpcToolHost {
    fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
        Ok(self
            .readable
            .borrow()
            .contains(&uenv_contracts::canonical_bytes(reference)?))
    }
    fn prepare(&mut self, tools: &[Value], session: &Value, ms: u64) -> Result<Vec<Value>> {
        let value = self.process.call(
            "tools.prepare",
            json!({"tools":tools,"session":session}),
            ms,
        )?;
        value
            .as_array()
            .cloned()
            .ok_or_else(|| ControlError::new("INVALID_TOOL_TABLE"))
    }
    fn validate_call(&self, binding: &Value, call: &Value) -> Result<()> {
        self.process.call(
            "tools.validate",
            json!({"binding":binding,"call":call}),
            call["timeout_ms"].as_u64().unwrap_or(1),
        )?;
        Ok(())
    }
    fn call_tool(&mut self, _binding: &Value, _call: &Value) -> Result<Value> {
        // Production execution stays local to the Agent process, between
        // step.begin and step.complete. There is no remote execute endpoint.
        Err(ControlError::new("LOCAL_TOOL_EXECUTION_REQUIRED"))
    }
    fn checkpoint_replay_safe(&mut self, ms: u64) -> Result<bool> {
        let value = self.process.call("tools.checkpoint", json!({}), ms)?;
        value
            .get("replay_safe")
            .and_then(Value::as_bool)
            .ok_or_else(|| ControlError::new("INVALID_CHECKPOINT_CAPABILITY"))
    }
    fn freeze(&mut self, ms: u64) -> Result<()> {
        self.process.call("tools.freeze", json!({}), ms)?;
        Ok(())
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    } // shared process closed by its owner
}

pub struct RpcModelProvider(pub Rc<RpcProcess>);
impl RpcModelProvider {
    pub fn generate_with_files(
        &mut self,
        request: &Value,
        files: Rc<RefCell<dyn FileStore>>,
        admission: &mut dyn FnMut(&str, &Value) -> Result<Value>,
    ) -> Result<Value> {
        let mut allowed = std::collections::BTreeSet::new();
        uenv_common::references::collect_references(&request["messages"], &mut allowed);
        let mut readers = uenv_common::storage::ArtifactReaders::default();
        self.0.call_with(
            "model.generate",
            request.clone(),
            uenv_contracts::u64_field(request, "remaining_timeout_ms")?,
            &mut |method, params| match method {
                "__poll" => Ok(Value::Null),
                "model.read_artifact" => readers.read_chunk(params, |reference| {
                    if !allowed.contains(&uenv_contracts::canonical_bytes(reference)?) {
                        return Err(ControlError::new("MODEL_ARTIFACT_ACCESS_DENIED"));
                    }
                    files.borrow().open_reader(reference)
                }),
                "model.acquire_permit" | "model.release_permit" => admission(method, params),
                _ => Err(ControlError::new("RPC_METHOD_NOT_ALLOWED")),
            },
        )
    }
}

impl ModelProvider for RpcModelProvider {
    fn generate(&mut self, request: &Value) -> Result<Value> {
        self.0.call(
            "model.generate",
            request.clone(),
            request["remaining_timeout_ms"].as_u64().unwrap_or(1),
        )
    }
}

pub struct RpcAgentHost {
    pub process: Rc<RpcProcess>,
    pub files: Rc<RefCell<dyn FileStore>>,
    pub readable_artifacts: Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
}
impl AgentHost for RpcAgentHost {
    fn prepare(
        &mut self,
        agent: &Value,
        tools: &[Value],
        model_id: &str,
        ms: u64,
    ) -> Result<Vec<Value>> {
        let value = self.process.call(
            "agent.prepare",
            json!({"agent":agent,"tools":tools,"model_id":model_id}),
            ms,
        )?;
        value
            .as_array()
            .cloned()
            .ok_or_else(|| ControlError::new("INVALID_TOOL_TABLE"))
    }
    fn run_agent(
        &mut self,
        task: &Value,
        observation: &Value,
        runtime: &mut AgentRuntime<'_>,
        ms: u64,
    ) -> Result<Value> {
        let mut readers = uenv_common::storage::ArtifactReaders::default();
        let mut writes = PublicArtifactWrites::default();
        let result = self.process.call_with(
            "agent.run",
            json!({"task":task,"observation":observation,"seed":runtime.seed()}),
            ms,
            &mut |method, params| match method {
                "generate" => runtime.generate(params),
                "step.begin" => runtime.begin_step(params),
                "step.complete" => runtime.complete_step(params),
                "file.read_artifact" | "file.write_artifact" => {
                    runtime.check_rpc_active()?;
                    public_file_request(
                        method,
                        params,
                        &self.files,
                        &self.readable_artifacts,
                        &mut readers,
                        &mut writes,
                    )
                }
                "__poll" => {
                    // Agent, tools and Environment share this peer. At the
                    // interaction cutoff, consume the matching agent.run reply
                    // before handing the pipe to finalization. New operations
                    // remain blocked by Runtime; total timeout and cancellation
                    // still interrupt this wait.
                    match runtime.check_rpc_active() {
                        Ok(()) => Ok(Value::Null),
                        Err(error) if error.code == "FINALIZE_RESERVE_REACHED" => Ok(Value::Null),
                        Err(error) => Err(error),
                    }
                }
                _ => Err(ControlError::new("RPC_METHOD_NOT_ALLOWED")),
            },
        )?;
        runtime.require_no_pending_tool()?;
        Ok(result)
    }
    fn close(&mut self) -> Result<()> {
        self.process.shutdown()
    }
}

pub struct RpcEnvironmentHost {
    pub readable_artifacts: Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
    pub process: Rc<RpcProcess>,
    pub files: Rc<RefCell<dyn FileStore>>,
}
impl EnvironmentHost for RpcEnvironmentHost {
    fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
        Ok(self
            .readable_artifacts
            .borrow()
            .contains(&uenv_contracts::canonical_bytes(reference)?))
    }
    fn prepare(&mut self, dataset_package: &Value, session: &Value, ms: u64) -> Result<()> {
        self.process.call(
            "environment.prepare",
            json!({"dataset_package":dataset_package,
            "session":session,"remaining_timeout_ms":ms}),
            ms,
        )?;
        Ok(())
    }
    fn reset(&mut self, task: &Value, seed: u64, ms: u64) -> Result<Value> {
        uenv_common::references::collect_references(
            &task["input"],
            &mut self.readable_artifacts.borrow_mut(),
        );
        call_with_files(
            &self.process,
            "environment.reset",
            json!({"task":task,"seed":seed,"remaining_timeout_ms":ms}),
            ms,
            &self.files,
            &self.readable_artifacts,
        )
    }
    fn finalize(&mut self, answer: &Value, ms: u64) -> Result<Value> {
        call_with_files(
            &self.process,
            "environment.finalize",
            json!({"final_answer":answer,"remaining_timeout_ms":ms}),
            ms,
            &self.files,
            &self.readable_artifacts,
        )
    }
    fn close(&mut self) -> Result<()> {
        self.process.shutdown()
    }
}

pub struct RpcScorerHost(pub Rc<RpcProcess>);
impl ScorerHost for RpcScorerHost {
    fn score(
        &mut self,
        dataset_package: &Value,
        request: &Value,
        context: &mut dyn ScoringContext,
    ) -> Result<Value> {
        let ms = context.remaining_timeout_ms()?;
        let mut readers = uenv_common::storage::ArtifactReaders::default();
        self.0
            .call_with(
                "scorer.score",
                json!({"dataset_package":dataset_package,
            "request":request,"remaining_timeout_ms":ms}),
                ms,
                &mut |method, params| {
                    context.remaining_timeout_ms()?;
                    match method {
                        "__poll" => Ok(Value::Null),
                        "scoring.sandbox" => {
                            let request = serde_json::from_value(params.clone()).map_err(|_| {
                                ControlError::new("INVALID_SCORING_SANDBOX_REQUEST")
                            })?;
                            context.scoring_sandbox(&request)
                        }
                        "scoring.read_artifact" => {
                            readers.read_chunk(params, |reference| context.open_artifact(reference))
                        }
                        _ => Err(ControlError::new("RPC_METHOD_NOT_ALLOWED")),
                    }
                },
            )
            .map_err(|error| {
                if let Some(reference) = &error.diagnostic_ref {
                    if !context.can_publish_artifact(reference).unwrap_or(false)
                        || context.open_artifact(reference).is_err()
                    {
                        return ControlError::new("SCORING_ARTIFACT_ACCESS_DENIED");
                    }
                }
                error
            })
    }
    fn close(&mut self) -> Result<()> {
        self.0.shutdown()
    }
}

/// The same task-bound file operations serve environment initialization and tools.
fn call_with_files(
    process: &RpcProcess,
    method: &str,
    params: Value,
    ms: u64,
    files: &Rc<RefCell<dyn FileStore>>,
    readable: &Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
) -> Result<Value> {
    let mut readers = uenv_common::storage::ArtifactReaders::default();
    let mut writes = PublicArtifactWrites::default();
    process
        .call_with(method, params, ms, &mut |method, params| {
            public_file_request(method, params, files, readable, &mut readers, &mut writes)
        })
        .map_err(|error| {
            if let Some(reference) = &error.diagnostic_ref {
                // A component may only publish task-granted or explicitly exported bytes.
                let allowed = uenv_contracts::canonical_bytes(reference)
                    .map(|key| readable.borrow().contains(&key))
                    .unwrap_or(false);
                if !allowed || files.borrow().open_reader(reference).is_err() {
                    return ControlError::new("ENVIRONMENT_ARTIFACT_ACCESS_DENIED");
                }
            }
            error
        })
}

fn public_file_request(
    method: &str,
    params: &Value,
    files: &Rc<RefCell<dyn FileStore>>,
    readable: &Rc<RefCell<std::collections::BTreeSet<Vec<u8>>>>,
    readers: &mut uenv_common::storage::ArtifactReaders,
    writes: &mut PublicArtifactWrites,
) -> Result<Value> {
    match method {
        "__poll" => Ok(Value::Null),
        "file.read_artifact" => readers.read_chunk(params, |reference| {
            if !readable
                .borrow()
                .contains(&uenv_contracts::canonical_bytes(reference)?)
            {
                return Err(ControlError::new("ENVIRONMENT_ARTIFACT_ACCESS_DENIED"));
            }
            files.borrow().open_reader(reference)
        }),
        "file.write_artifact" => {
            let Some((bytes, media_type)) = writes.accept(params)? else {
                return Ok(Value::Null);
            };
            let reference = files.borrow_mut().put_bytes(&bytes, &media_type)?;
            readable
                .borrow_mut()
                .insert(uenv_contracts::canonical_bytes(&reference)?);
            Ok(reference)
        }
        _ => Err(ControlError::new("RPC_METHOD_NOT_ALLOWED")),
    }
}

#[derive(Default)]
struct PublicArtifactWrites {
    pending: std::collections::BTreeMap<String, (Vec<u8>, String, usize)>,
}
impl PublicArtifactWrites {
    fn accept(&mut self, params: &Value) -> Result<Option<(Vec<u8>, String)>> {
        use uenv_contracts::{string, u64_field};
        const LIMIT: usize = 64 * 1024 * 1024;
        let id = string(params, "upload_id")?;
        let media = string(params, "media_type")?;
        let size = usize::try_from(u64_field(params, "size_bytes")?)
            .map_err(|_| ControlError::new("WORKSPACE_FILE_LIMIT"))?;
        let offset = usize::try_from(u64_field(params, "offset")?)
            .map_err(|_| ControlError::new("INVALID_ARTIFACT_OFFSET"))?;
        let bytes: Vec<u8> = serde_json::from_value(params["content"].clone())
            .map_err(|_| ControlError::new("INVALID_ARTIFACT_BYTES"))?;
        if id.is_empty()
            || id.len() > 64
            || media.is_empty()
            || media.len() > 256
            || size > LIMIT
            || bytes.len() > 256 * 1024
            || (bytes.is_empty() && size != 0)
            || offset.checked_add(bytes.len()).is_none_or(|n| n > size)
        {
            return Err(ControlError::new("INVALID_ARTIFACT_CHUNK"));
        }
        if offset == 0 {
            let reserved: usize = self.pending.values().map(|(_, _, size)| size).sum();
            if self.pending.contains_key(id) || self.pending.len() >= 16 || reserved + size > LIMIT
            {
                return Err(ControlError::new("ARTIFACT_UPLOAD_LIMIT"));
            }
            self.pending
                .insert(id.to_owned(), (Vec::new(), media.to_owned(), size));
        }
        let (buffer, expected_media, expected_size) = self
            .pending
            .get_mut(id)
            .ok_or_else(|| ControlError::new("INVALID_ARTIFACT_OFFSET"))?;
        if buffer.len() != offset || expected_media != media || *expected_size != size {
            return Err(ControlError::new("INVALID_ARTIFACT_OFFSET"));
        }
        buffer.extend(bytes);
        if buffer.len() == size {
            let (bytes, media, _) = self.pending.remove(id).unwrap();
            return Ok(Some((bytes, media)));
        }
        Ok(None)
    }
}
