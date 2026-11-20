//! Assembly of installed role processes around the single EpisodeSupervisor.
use super::package_installation::InstalledPackage;
use super::package_installation::verified_packages;
use crate::application::ports::AttemptExecutor;
use serde::Deserialize;
use serde_json::Value;
use serde_json::json;
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::path::Path;
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::Arc;
use uenv_common::ports::*;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;
use uenv_contracts::u64_field;
use uenv_runtime::backends::LinuxBackend;
use uenv_runtime::ports::*;
use uenv_runtime::rpc::*;
use uenv_runtime::runtime::AgentRuntime;
use uenv_runtime::supervisor::EpisodeSupervisor;

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProcessProfile {
    pub rootfs: PathBuf,
    pub bubblewrap: PathBuf,
    pub cgroup_parent: PathBuf,
}
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DockerSettings {
    pub executable: PathBuf,
    pub socket: PathBuf,
    pub bubblewrap: PathBuf,
    pub cgroup_parent: PathBuf,
    /// Docker network for local_instance sessions with `network_policy=internet`.
    /// Required on engines that disable the default bridge (`bridge: none`).
    #[serde(default)]
    pub internet_network: Option<String>,
}
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PodmanSettings {
    pub executable: PathBuf,
    pub bubblewrap: PathBuf,
    pub cgroup_parent: PathBuf,
}
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RuntimeSettings {
    pub python: PathBuf,
    pub role_python: String,
    pub platform_rootfs: PathBuf,
    pub session_directory: PathBuf,
    pub process_profiles: BTreeMap<String, ProcessProfile>,
    pub default_process_profile: Option<String>,
    pub docker: Option<DockerSettings>,
    pub podman: Option<PodmanSettings>,
    /// Derived from verified package manifests for this immutable preparation.
    #[serde(skip)]
    pub component_packages: Vec<InstalledPackage>,
    /// Exact deployment or prepared data bindings, not package-wide profile unions.
    #[serde(skip)]
    pub dataset_selections: Vec<uenv_common::catalog_loader::DatasetSelection>,
    pub model_credentials_file: Option<PathBuf>,
    #[serde(default)]
    pub prepared_images: Vec<uenv_runtime::images::PreparedImage>,
    #[serde(default)]
    pub preparation: super::prewarm::PreparationSettings,
}
pub struct ManagedExecutor {
    pub settings: RuntimeSettings,
    pub schema: Arc<ContractSchema>,
    pub capabilities: BTreeSet<String>,
    pub files: PathBuf,
    pub model_admission: Arc<std::sync::RwLock<Option<Arc<dyn super::ports::WorkerServer>>>>,
    pub checkpoints: Option<Arc<super::checkpoint::CheckpointStore>>,
}

fn merge_companion(selected: &mut Option<Value>, service: &Value) -> Result<()> {
    if selected
        .as_ref()
        .is_some_and(|existing| existing != service)
    {
        return Err(ControlError::new("COMPANION_REQUIREMENTS_CONFLICT"));
    }
    *selected = Some(service.clone());
    Ok(())
}

type Slot = Rc<RefCell<Option<Rc<RpcProcess>>>>;
#[derive(Clone)]
struct RoleProcess {
    readable_artifacts: Rc<RefCell<BTreeSet<Vec<u8>>>>,
    slot: Slot,
    files: Rc<RefCell<dyn FileStore>>,
    model_admission: Arc<std::sync::RwLock<Option<Arc<dyn super::ports::WorkerServer>>>>,
    admission_context: Value,
}
impl RoleProcess {
    fn get(&self) -> Result<Rc<RpcProcess>> {
        self.slot
            .borrow()
            .clone()
            .ok_or_else(|| ControlError::new("ROLE_NOT_STARTED"))
    }
}
impl AgentHost for RoleProcess {
    fn prepare(&mut self, a: &Value, t: &[Value], m: &str, ms: u64) -> Result<Vec<Value>> {
        RpcAgentHost {
            process: self.get()?,
            files: self.files.clone(),
            readable_artifacts: self.readable_artifacts.clone(),
        }
        .prepare(a, t, m, ms)
    }
    fn run_agent(
        &mut self,
        t: &Value,
        o: &Value,
        r: &mut AgentRuntime<'_>,
        ms: u64,
    ) -> Result<Value> {
        RpcAgentHost {
            process: self.get()?,
            files: self.files.clone(),
            readable_artifacts: self.readable_artifacts.clone(),
        }
        .run_agent(t, o, r, ms)
    }
    fn close(&mut self) -> Result<()> {
        if let Some(p) = self.slot.borrow().clone() {
            RpcAgentHost {
                process: p,
                files: self.files.clone(),
                readable_artifacts: self.readable_artifacts.clone(),
            }
            .close()
        } else {
            Ok(())
        }
    }
}
impl EnvironmentHost for RoleProcess {
    fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
        Ok(self
            .readable_artifacts
            .borrow()
            .contains(&uenv_contracts::canonical_bytes(reference)?))
    }
    fn prepare(&mut self, d: &Value, s: &Value, ms: u64) -> Result<()> {
        RpcEnvironmentHost {
            readable_artifacts: self.readable_artifacts.clone(),
            process: self.get()?,
            files: self.files.clone(),
        }
        .prepare(d, s, ms)
    }
    fn reset(&mut self, t: &Value, seed: u64, ms: u64) -> Result<Value> {
        RpcEnvironmentHost {
            readable_artifacts: self.readable_artifacts.clone(),
            process: self.get()?,
            files: self.files.clone(),
        }
        .reset(t, seed, ms)
    }
    fn finalize(&mut self, answer: &Value, ms: u64) -> Result<Value> {
        RpcEnvironmentHost {
            readable_artifacts: self.readable_artifacts.clone(),
            process: self.get()?,
            files: self.files.clone(),
        }
        .finalize(answer, ms)
    }
    fn close(&mut self) -> Result<()> {
        if let Some(p) = self.slot.borrow().clone() {
            RpcEnvironmentHost {
                readable_artifacts: self.readable_artifacts.clone(),
                process: p,
                files: self.files.clone(),
            }
            .close()
        } else {
            Ok(())
        }
    }
}
impl ScorerHost for RoleProcess {
    fn score(&mut self, d: &Value, r: &Value, s: &mut dyn ScoringContext) -> Result<Value> {
        RpcScorerHost(self.get()?).score(d, r, s)
    }
    fn close(&mut self) -> Result<()> {
        if let Some(p) = self.slot.borrow().clone() {
            RpcScorerHost(p).close()
        } else {
            Ok(())
        }
    }
}
impl ModelProvider for RoleProcess {
    fn generate(&mut self, r: &Value) -> Result<Value> {
        let admission_context = self.admission_context.clone();
        let admission = self.model_admission.clone();
        let mut callback = move |method: &str, params: &Value| {
            let server = admission
                .read()
                .map_err(|_| ControlError::new("MODEL_ADMISSION_UNAVAILABLE"))?
                .clone()
                .ok_or_else(|| ControlError::new("MODEL_ADMISSION_UNAVAILABLE"))?;
            let mut request = admission_context.clone();
            for (key, value) in params
                .as_object()
                .ok_or_else(|| ControlError::new("INVALID_MODEL_PERMIT_REQUEST"))?
            {
                request[key] = value.clone();
            }
            let handle = tokio::runtime::Handle::current();
            if method == "model.acquire_permit" {
                handle.block_on(server.acquire_model_permit(&request))
            } else {
                handle.block_on(server.release_model_permit(&request))?;
                Ok(serde_json::Value::Null)
            }
        };
        RpcModelProvider(self.get()?).generate_with_files(r, self.files.clone(), &mut callback)
    }
}
impl ToolHost for RoleProcess {
    fn can_read_artifact(&self, reference: &Value) -> Result<bool> {
        Ok(self
            .readable_artifacts
            .borrow()
            .contains(&uenv_contracts::canonical_bytes(reference)?))
    }
    fn prepare(&mut self, t: &[Value], s: &Value, ms: u64) -> Result<Vec<Value>> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone())
            .prepare(t, s, ms)
    }
    fn validate_call(&self, b: &Value, c: &Value) -> Result<()> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone())
            .validate_call(b, c)
    }
    fn call_tool(&mut self, b: &Value, c: &Value) -> Result<Value> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone())
            .call_tool(b, c)
    }
    fn checkpoint_replay_safe(&mut self, ms: u64) -> Result<bool> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone())
            .checkpoint_replay_safe(ms)
    }
    fn freeze(&mut self, ms: u64) -> Result<()> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone()).freeze(ms)
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}
struct RoleBackend {
    backend: LinuxBackend,
    files_root: PathBuf,
    settings: RuntimeSettings,
    bootstrap: Value,
    slots: BTreeMap<String, Slot>,
    cancel: RpcCancellation,
    files: Rc<RefCell<dyn FileStore>>,
    scoring_process: Option<Rc<RpcProcess>>,
    scoring_session_id: u64,
    runtime: Option<Value>,
    companion: Option<Value>,
    companion_tools: Vec<String>,
}
impl RoleBackend {
    fn launch_scoring_process(&self, timeout_ms: u64) -> Result<Rc<RpcProcess>> {
        let started = std::time::Instant::now();
        let bootstrap = &self.bootstrap;
        let mut command = self.backend.role_command(
            "sandbox",
            &self.settings.platform_rootfs,
            Path::new(string(bootstrap, "package_directory")?),
            &self
                .settings
                .role_arguments("uenv.worker.sandbox_host:create")?,
            &bootstrap.to_string(),
            timeout_ms,
        )?;
        let process = RpcProcess::spawn_with_cancellation(&mut command, self.cancel.clone())?;
        let remaining = timeout_ms
            .checked_sub(started.elapsed().as_millis() as u64)
            .filter(|n| *n > 0)
            .ok_or_else(|| ControlError::new("SCORER_TIMEOUT"))?;
        process.call("sandbox.ready", json!({}), remaining)?;
        Ok(process)
    }
}

impl Backend for RoleBackend {
    fn open(&mut self, b: &Value, _r: Option<&Value>, internet: bool, ms: u64) -> Result<Value> {
        let started = std::time::Instant::now();
        let mut task_bootstrap = self.bootstrap.clone();
        let agent_slot = self
            .slots
            .get("agent")
            .cloned()
            .ok_or_else(|| ControlError::new("ROLE_NOT_STARTED"))?;
        let settings = &self.settings;
        let companion = &self.companion;
        let companion_tools = &self.companion_tools;
        let cancel = &self.cancel;
        let session = self.backend.open_with_workspace_probe(
            b,
            self.runtime.as_ref(),
            internet,
            ms,
            |backend, session_id, remaining| {
                if cancel.is_cancelled() {
                    return Err(ControlError::new("EPISODE_CANCELLED"));
                }
                task_bootstrap["workspace_session_id"] = json!(session_id);
                if let Some(spec) = companion {
                    let endpoint = backend.start_companion(spec, remaining)?;
                    task_bootstrap["tool_services"] = json!(
                        companion_tools
                            .iter()
                            .map(|name| (name.clone(), endpoint.clone()))
                            .collect::<BTreeMap<_, _>>()
                    );
                }
                let remaining = ms
                    .checked_sub(started.elapsed().as_millis() as u64)
                    .filter(|n| *n > 0)
                    .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
                let mut command = backend.role_command(
                    "agent",
                    &settings.platform_rootfs,
                    Path::new(string(&task_bootstrap, "package_directory")?),
                    &settings.role_arguments("uenv.worker.bootstrap:create_agent")?,
                    &task_bootstrap.to_string(),
                    remaining,
                )?;
                let process = RpcProcess::spawn_with_cancellation(&mut command, cancel.clone())?;
                let probe = process.call(
                    "host.workspace_probe",
                    json!({}),
                    ms.checked_sub(started.elapsed().as_millis() as u64)
                        .filter(|n| *n > 0)
                        .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?,
                );
                match probe {
                    Ok(value) if value.as_str() == Some(session_id) => {
                        *agent_slot.borrow_mut() = Some(process);
                        Ok(session_id.as_bytes().to_vec())
                    }
                    Ok(_) => {
                        process.close();
                        Err(ControlError::new("BACKEND_WORKSPACE_NOT_VISIBLE"))
                    }
                    Err(error) => {
                        process.close();
                        Err(error)
                    }
                }
            },
        )?;
        let encoded = task_bootstrap.to_string();
        for (role, slot) in &self.slots {
            if role == "agent" {
                continue;
            }
            let mut cmd = if role == "model" {
                // Only the trusted transport gets model credentials/network.
                let mut c = self.backend.managed_command(&[
                    self.settings.python.to_string_lossy().into_owned(),
                    "-m".into(),
                    "uenv.worker.task_host".into(),
                    "uenv.worker.bootstrap:create_model".into(),
                ])?;
                c.env("UENV_BOOTSTRAP", &encoded);
                // The trusted model transport uses the deployment CA alongside
                // system roots. Extension roles do not inherit host trust paths.
                if let Some(ca) = std::env::var_os("UENV_CA_CERT") {
                    c.env("UENV_CA_CERT", ca);
                }
                c.env(
                    "UENV_MODEL_CREDENTIALS",
                    selected_model_credentials(
                        self.settings.model_credentials_file.as_deref(),
                        &task_bootstrap["model"],
                    )?,
                );
                c
            } else {
                self.backend.role_command(
                    role,
                    &self.settings.platform_rootfs,
                    std::path::Path::new(string(&self.bootstrap, "package_directory")?),
                    &self
                        .settings
                        .role_arguments(&format!("uenv.worker.bootstrap:create_{role}"))?,
                    &encoded,
                    ms.checked_sub(started.elapsed().as_millis() as u64)
                        .filter(|n| *n > 0)
                        .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?,
                )?
            };
            *slot.borrow_mut() = Some(RpcProcess::spawn_with_cancellation(
                &mut cmd,
                self.cancel.clone(),
            )?);
        }
        // Readiness is acknowledged by the installed role host after its
        // process/namespace startup, before component prepare/reset runs.
        for slot in self.slots.values() {
            if let Some(process) = slot.borrow().as_ref() {
                process.call(
                    "host.ready",
                    json!({}),
                    ms.checked_sub(started.elapsed().as_millis() as u64)
                        .filter(|n| *n > 0)
                        .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?,
                )?;
            }
        }
        self.backend.capture_checkpoint_processes();
        Ok(session)
    }
    fn freeze(&mut self, ms: u64) -> Result<()> {
        // Tool executors have closed before freezing the task filesystem.
        self.backend.freeze(ms)
    }
    fn scoring_sandbox(
        &mut self,
        request: &ScoringSandboxRequest,
        timeout_ms: u64,
    ) -> Result<Value> {
        let started = std::time::Instant::now();
        let remaining = || {
            timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|n| *n > 0)
                .ok_or_else(|| ControlError::new("SCORER_TIMEOUT"))
        };
        if let ScoringSandboxRequest::Open {} = request {
            if self.scoring_process.is_some() {
                return Err(ControlError::new("SCORING_SANDBOX_ALREADY_OPEN"));
            }
            self.backend.prepare_scoring(remaining()?)?;
            self.scoring_session_id = self
                .scoring_session_id
                .checked_add(1)
                .ok_or_else(|| ControlError::new("SCORING_SESSION_OVERFLOW"))?;
            let launch = self.launch_scoring_process(remaining()?);
            match launch {
                Ok(process) => self.scoring_process = Some(process),
                Err(error) => {
                    self.backend.close_scoring()?;
                    return Err(error);
                }
            }
            return Ok(json!({"session_id": self.scoring_session_id}));
        }
        if request.session_id() != Some(self.scoring_session_id) || self.scoring_process.is_none() {
            return Err(ControlError::new("SCORING_SANDBOX_NOT_ACTIVE"));
        }
        if matches!(request, ScoringSandboxRequest::Close { .. }) {
            // Remove the owner-verified container before revoking its attached RPC.
            // Revoking first can start asynchronous engine exit cleanup, blocking
            // the subsequent ownership inspection on the container's exit lock.
            let process = self.scoring_process.take().unwrap();
            let cleanup = self.backend.close_scoring();
            process.close();
            cleanup?;
            return Ok(Value::Null);
        }
        if let ScoringSandboxRequest::ConfigureBindings { bindings, .. } = request {
            self.backend.validate_scoring_bindings(bindings)?;
            let process = self.scoring_process.take().unwrap();
            let configured = self.backend.configure_scoring_bindings(bindings);
            process.close();
            configured?;
            let process = self.launch_scoring_process(remaining()?)?;
            self.scoring_process = Some(process);
            return Ok(Value::Null);
        }
        let process = self.scoring_process.as_ref().unwrap();
        if let ScoringSandboxRequest::Export {
            path, media_type, ..
        } = request
        {
            if media_type.is_empty() || media_type.len() > 256 {
                return Err(ControlError::new("INVALID_MEDIA_TYPE"));
            }
            let mut content = Vec::new();
            loop {
                let bytes = self.backend.scoring_read(path, content.len() as u64)?;
                remaining()?;
                if bytes.len() > 256 * 1024 || content.len() + bytes.len() > 64 * 1024 * 1024 {
                    return Err(ControlError::new("SANDBOX_FILE_LIMIT"));
                }
                let done = bytes.len() < 256 * 1024;
                content.extend(bytes);
                if done {
                    break;
                }
            }
            return self.files.borrow_mut().put_bytes(&content, media_type);
        }
        match request {
            ScoringSandboxRequest::Read { path, offset, .. } => {
                let content = self.backend.scoring_read(path, *offset)?;
                return serde_json::to_value(ScoringFileChunk { content })
                    .map_err(|_| ControlError::new("WORKSPACE_FILE_LIMIT"));
            }
            ScoringSandboxRequest::Write {
                path,
                offset,
                content,
                ..
            } => {
                self.backend
                    .scoring_write(path, *offset, content, remaining()?)?;
                return Ok(Value::Null);
            }
            _ => {}
        }
        let mut params = serde_json::to_value(request)
            .map_err(|_| ControlError::new("INVALID_SCORING_SANDBOX_REQUEST"))?;
        let operation = params["operation"].as_str().unwrap().to_owned();
        params["remaining_timeout_ms"] = json!(remaining()?);
        process.call(&format!("sandbox.{operation}"), params, remaining()?)
    }
    fn resource_sample(&self) -> Option<Value> {
        self.backend.resource_sample()
    }
    fn workspace_dir(&self) -> Option<std::path::PathBuf> {
        self.backend.workspace_dir()
    }
    fn snapshot_workspace(
        &mut self,
        files: &mut dyn FileStore,
        timeout_ms: u64,
    ) -> Result<Option<Value>> {
        let mut guarded = super::checkpoint::SnapshotStorageGuard {
            files,
            root: &self.files_root,
            min_free_bytes: self.settings.preparation.min_free_bytes,
        };
        self.backend.snapshot_workspace(&mut guarded, timeout_ms)
    }
    fn restore_workspace(
        &mut self,
        snapshot: &Value,
        files: &dyn FileStore,
        timeout_ms: u64,
    ) -> Result<()> {
        self.backend.restore_workspace(snapshot, files, timeout_ms)
    }
    fn close(&mut self) -> Result<()> {
        // The backend owns container/cgroup revocation; reap RPC transports
        // afterwards, including when resource cleanup reports an error.
        let cleanup = self.backend.close();
        if let Some(process) = self.scoring_process.take() {
            process.close();
        }
        for slot in self.slots.values() {
            if let Some(p) = slot.borrow_mut().take() {
                p.close();
            }
        }
        cleanup
    }
}
impl AttemptExecutor for ManagedExecutor {
    fn available_resources(&self, registration: &Value) -> Option<Value> {
        super::available_resources::sample(&self.settings, registration)
    }

    fn recover(&self, plan: &Value) -> Result<()> {
        ManagedExecutor::recover(self, plan)
    }
    fn execute(
        &self,
        dispatch: &Value,
        snapshot: Option<&super::preparation_snapshot::PreparedSnapshot>,
        files: &mut LocalFileStore,
        cancel: &RpcCancellation,
    ) -> Result<Value> {
        let snapshot = snapshot.ok_or_else(|| ControlError::new("RESOURCES_NOT_PREPARED"))?;
        snapshot.admit(&dispatch["plan"])?;
        let settings = &snapshot.settings;
        let schema = &snapshot.schema;
        let plan = &dispatch["plan"];
        let observation = self
            .checkpoints
            .as_ref()
            .map(|store| store.observe(dispatch))
            .transpose()?;
        let engine = super::runtime_resources::engine(settings, plan)?;
        if let Some(observer) = &observation {
            let measure_engine = engine.clone();
            let measure_plan = plan.clone();
            let measure_root = settings.session_directory.clone();
            observer.measure_memory(move || {
                LinuxBackend::attempt_memory_reading(
                    std::slice::from_ref(&measure_engine),
                    &measure_root,
                    &measure_plan,
                    true,
                )
                .ok()
                .flatten()
            });
        }
        let packages = verified_packages(&settings.platform_rootfs, &settings.component_packages)?;
        let dataset_package = packages
            .iter()
            .find(|p| p.location.component == plan["dataset_package"])
            .ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?;
        let directory = &dataset_package.location.directory;
        let agent_package = packages
            .iter()
            .find(|p| p.location.component == plan["agent"]["implementation"])
            .ok_or_else(|| ControlError::new("AGENT_PACKAGE_NOT_INSTALLED"))?;
        if agent_package.manifest["config_schemas"]["agent"]
            != plan["agent"]["config"]["schema_ref"]
        {
            return Err(ControlError::new("AGENT_CONFIG_SCHEMA_MISMATCH"));
        }
        let mut selected_packages: BTreeMap<String, InstalledPackage> = BTreeMap::new();
        let mut native_factories = BTreeMap::new();
        let mut tool_schemas = BTreeMap::new();
        let mut companion: Option<Value> = None;
        let mut companion_tools = Vec::new();
        for binding in plan["tools"].as_array().unwrap() {
            let matches: Vec<_> = packages
                .iter()
                .flat_map(|p| p.tools.iter())
                .filter(|t| t.implementation == binding["implementation"])
                .collect();
            if matches.len() != 1 {
                return Err(ControlError::new("TOOL_INSTALLATION_MISSING_OR_AMBIGUOUS"));
            }
            let tool = matches[0];
            let owner = packages
                .iter()
                .find(|p| {
                    p.tools
                        .iter()
                        .any(|t| t.implementation == binding["implementation"])
                })
                .ok_or_else(|| ControlError::new("TOOL_PACKAGE_NOT_INSTALLED"))?;
            {
                let spec = owner.manifest["provided_tools"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|t| t["implementation"]["id"] == binding["implementation"]["id"])
                    .unwrap();
                if let Some(service) = spec.get("companion") {
                    schema.validate("CompanionContainer", service)?;
                    if matches!(engine, Engine::Process { .. }) {
                        return Err(ControlError::new("COMPANION_BACKEND_UNSUPPORTED"));
                    }
                    merge_companion(&mut companion, service)?;
                    companion_tools.push(string(binding, "name")?.to_owned());
                }
                let native = if spec["native"] == true {
                    Some(&owner.location.component)
                } else {
                    None
                };
                if spec["execution_scope"] != binding["execution_scope"]
                    || spec["config_schema"] != binding["config"]["schema_ref"]
                    || spec["required_capabilities"] != binding["required_capabilities"]
                    || native != binding.get("native_agent")
                {
                    return Err(ControlError::new("TOOL_PUBLISHED_BINDING_MISMATCH"));
                }
                selected_packages.insert(
                    string(&owner.location.component, "digest")?.into(),
                    owner.location.clone(),
                );
            }
            let id = string(&binding["implementation"], "id")?.to_owned();
            if binding.get("native_agent").is_some() {
                native_factories.insert(id, tool.entrypoint.clone());
            }
            tool_schemas.insert(
                string(binding, "name")?.to_owned(),
                json!({"description":tool.description,"input_schema":tool.input_schema}),
            );
        }
        let role_schemas =
            super::package_installation::role_schemas(packages.iter().filter(|p| {
                p.location.component == dataset_package.location.component
                    || p.location.component == agent_package.location.component
                    || selected_packages
                        .values()
                        .any(|selected| selected.component == p.location.component)
            }))?;
        let bootstrap = json!({"schemas":role_schemas,"package_directory":directory,"dataset_package":plan["dataset_package"],"agent_id":plan["agent"]["implementation"]["id"],"agent_package":&agent_package.location,"component_packages":selected_packages.values().collect::<Vec<_>>(),"native_factories":native_factories,"tool_schemas":tool_schemas,"tool_bindings":plan["tools"],"model":plan["model"]});
        let shared: Rc<RefCell<dyn FileStore>> =
            Rc::new(RefCell::new(LocalFileStore::open(&self.files)?));
        let mut roles: BTreeMap<String, RoleProcess> = BTreeMap::new();
        let mut readable = BTreeSet::new();
        if plan.get("checkpoint_resume").is_some() {
            let state = uenv_runtime::checkpoint::validate_resume(plan)?;
            let store = self
                .checkpoints
                .as_ref()
                .ok_or_else(|| ControlError::new("CHECKPOINT_UNAVAILABLE"))?;
            store.import_resume(plan)?;
            for reference in uenv_runtime::checkpoint::replay_artifact_references(&state)? {
                readable.insert(uenv_contracts::canonical_bytes(&reference)?);
            }
        }
        let readable_artifacts = Rc::new(RefCell::new(readable));
        for name in ["agent", "model"]
            .into_iter()
            .chain((plan["scoring"]["enabled"] == true).then_some("scorer"))
        {
            roles.insert(
                name.into(),
                RoleProcess {
                    readable_artifacts: readable_artifacts.clone(),
                    slot: Default::default(),
                    files: shared.clone(),
                    model_admission: self.model_admission.clone(),
                    admission_context: json!({"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"lease":dispatch["lease"]}),
                },
            );
        }
        let process_profile = match &engine {
            Engine::Process { profile_id, .. } => Some(profile_id.clone()),
            _ => None,
        };
        let backend = LinuxBackend::for_attempt(engine, &settings.session_directory, plan)?
            .with_prepared_images(settings.prepared_images.clone());
        let mut backend = RoleBackend {
            backend,
            files_root: self.files.clone(),
            settings: settings.clone(),
            bootstrap,
            slots: roles
                .iter()
                .map(|(k, v)| (k.clone(), v.slot.clone()))
                .collect(),
            cancel: cancel.clone(),
            files: shared.clone(),
            scoring_process: None,
            scoring_session_id: 0,
            companion,
            companion_tools,
            runtime: super::runtime_resources::select_runtime(
                plan,
                &dataset_package.manifest,
                &dataset_package.location.native_profiles,
                process_profile.as_deref(),
            )?,
        };
        let mut agent = roles["agent"].clone();
        let mut environment = agent.clone();
        let mut model = roles["model"].clone();
        let mut scorer = roles.get("scorer").cloned();
        let mut tools = agent.clone();
        let spool_root = super::recovery::spool_directory(&self.files)?;
        let mut effective_dispatch = dispatch.clone();
        if plan.get("checkpoint_resume").is_some() {
            // Read the latest confirmed/reserved watermark before rotation.
            // EventSpool also verifies this attempt's archived journals, so a
            // second crash between rotation and the next write loses no usage.
            let previous = uenv_runtime::event_spool::EventSpool::open(&spool_root, plan)?;
            effective_dispatch["consumed_usage"] =
                previous.recovered_usage(&dispatch["consumed_usage"])?;
            // A fenced resume starts a fresh trajectory; under a
            // same-attempt (Worker-local) resume the crashed attempt's
            // journal occupies the canonical directory and must rotate
            // aside first. New-attempt resumes have no journal there yet.
            uenv_runtime::event_spool::EventSpool::archive_existing(&spool_root, plan)?;
        }
        let supervisor = EpisodeSupervisor::with_cancellation(
            schema,
            &SystemClock,
            cancel,
            self.capabilities.clone(),
        )
        .with_spool(&spool_root);
        let supervisor = if let Some(observer) = &observation {
            supervisor.with_observer(observer)
        } else {
            supervisor
        };
        let supervisor = match &self.checkpoints {
            Some(store) => {
                let episode_id = string(plan, "episode_id")?;
                let epoch = super::checkpoint::ledger_epoch(plan)?;
                if let Some(resume) = plan.get("checkpoint_resume") {
                    // Fencing: exactly one attempt may resume this generation.
                    // Preserve a pause accepted for this exact attempt/lease;
                    // the sink ignores stale intent from a preceding attempt.
                    let generation = u64_field(&resume["manifest"], "generation")?;
                    if !store.claim_resume(
                        episode_id,
                        &epoch,
                        generation,
                        u64_field(plan, "attempt_id")?,
                        SystemClock.unix_time_ms(),
                    )? {
                        return Err(ControlError::new("CHECKPOINT_GENERATION_CLAIMED"));
                    }
                }
                supervisor.with_checkpointing(
                    store.ledger_for_attempt(
                        episode_id,
                        &epoch,
                        Some(u64_field(plan, "attempt_id")?),
                    ),
                    store.sink(
                        episode_id,
                        &epoch,
                        u64_field(plan, "attempt_id")?,
                        string(&dispatch["lease"], "lease_id")?,
                    ),
                    epoch,
                )
            }
            None => supervisor,
        };
        supervisor.execute(
            &effective_dispatch,
            &mut agent,
            &mut environment,
            scorer.as_mut().map(|s| s as &mut dyn ScorerHost),
            &mut backend,
            &mut tools,
            &mut model,
            files,
        )
    }
}

impl ManagedExecutor {
    pub fn recover(&self, plan: &Value) -> Result<()> {
        let engines = super::runtime_resources::configured_engines(&self.settings, plan)?;
        LinuxBackend::recover_configured_attempt(engines, &self.settings.session_directory, plan)
    }
}

impl RuntimeSettings {
    /// Derive a task-local binding for a publication without a container runtime.
    /// The prepared snapshot is exposed only after isolated role probing succeeds.
    /// Explicit node bindings remain authoritative for specialized environments.
    pub(crate) fn prepare_dataset_process(
        &mut self,
        dataset: &Value,
        component: &Value,
        manifest: &Value,
    ) -> Result<()> {
        if self.selected_dataset(dataset).is_some() {
            return Ok(());
        }
        if manifest.get("runtime").is_some() {
            return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
        }
        let profile = self.default_process()?.0.to_owned();
        let mut selected = dataset.clone();
        selected["process_profiles"] = serde_json::json!([profile]);
        let selected = serde_json::from_value(selected)
            .map_err(|_| ControlError::new("INVALID_NATIVE_BINDING"))?;
        let package = self
            .component_packages
            .iter_mut()
            .find(|package| package.component == *component)
            .ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?;
        package.native_profiles.insert(profile);
        self.dataset_selections.push(selected);
        Ok(())
    }

    pub fn selected_dataset(
        &self,
        dataset: &Value,
    ) -> Option<&uenv_common::catalog_loader::DatasetSelection> {
        self.dataset_selections.iter().find(|entry| {
            dataset["id"].as_str() == Some(entry.id.as_str())
                && dataset["revision"].as_str() == Some(entry.revision.as_str())
                && dataset["split"].as_str() == Some(entry.split.as_str())
                && dataset["subset"].as_str() == Some(entry.subset.as_str())
        })
    }

    /// Prefer a verified default; otherwise require one exact publication profile.
    pub fn dataset_process(&self, dataset: &Value) -> Result<(&str, &ProcessProfile)> {
        let selected = self
            .selected_dataset(dataset)
            .ok_or_else(|| ControlError::new("DATASET_NOT_INSTALLED"))?;
        if self
            .default_process_profile
            .as_ref()
            .is_some_and(|id| selected.process_profiles.contains(id))
        {
            return self.default_process();
        }
        if selected.process_profiles.is_empty() {
            return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
        }
        if selected.process_profiles.len() != 1 {
            return Err(ControlError::new("AMBIGUOUS_PROCESS_PROFILE"));
        }
        let id = selected.process_profiles.iter().next().unwrap();
        self.process_profiles
            .get_key_value(id)
            .map(|(id, profile)| (id.as_str(), profile))
            .ok_or_else(|| ControlError::new("PROCESS_PROFILE_NOT_INSTALLED"))
    }

    pub fn default_process(&self) -> Result<(&str, &ProcessProfile)> {
        let id = self
            .default_process_profile
            .as_deref()
            .ok_or_else(|| ControlError::new("DEFAULT_PROCESS_PROFILE_REQUIRED"))?;
        let profile = self
            .process_profiles
            .get(id)
            .ok_or_else(|| ControlError::new("PROCESS_PROFILE_NOT_INSTALLED"))?;
        Ok((id, profile))
    }
    pub fn resolve_paths(&mut self, root: &Path) {
        use uenv_common::configuration::resolve;
        for path in [
            &mut self.python,
            &mut self.platform_rootfs,
            &mut self.session_directory,
        ] {
            resolve(root, path);
        }
        for profile in self.process_profiles.values_mut() {
            for path in [
                &mut profile.rootfs,
                &mut profile.bubblewrap,
                &mut profile.cgroup_parent,
            ] {
                resolve(root, path);
            }
        }
        if let Some(engine) = &mut self.docker {
            for path in [
                &mut engine.executable,
                &mut engine.socket,
                &mut engine.bubblewrap,
                &mut engine.cgroup_parent,
            ] {
                resolve(root, path);
            }
        }
        if let Some(engine) = &mut self.podman {
            for path in [
                &mut engine.executable,
                &mut engine.bubblewrap,
                &mut engine.cgroup_parent,
            ] {
                resolve(root, path);
            }
        }
        for path in [&mut self.model_credentials_file].into_iter().flatten() {
            resolve(root, path);
        }

        // role_python and InstalledPackage.directory belong to the isolated rootfs.
    }

    fn role_arguments(&self, factory: &str) -> Result<Vec<String>> {
        if self.role_python.is_empty() {
            return Err(ControlError::new("ROLE_PYTHON_REQUIRED"));
        }
        // Isolated imports exclude cwd, PYTHONPATH and user site-packages.
        // Only the verified platform library and installed package loader
        // supply code to the role. Task subprocesses keep their own image env.
        Ok(vec![
            self.role_python.clone(), "-I".into(), "-S".into(), "-c".into(),
            "import runpy,sys; sys.path.insert(0,'/opt/uenv/python'); runpy.run_module('uenv.worker.task_host',run_name='__main__')".into(),
            factory.into(),
        ])
    }
}

fn selected_model_credentials(path: Option<&Path>, model: &Value) -> Result<String> {
    let reference = string(model, "credential_ref")?;
    if reference.is_empty() {
        return Ok("{}".into());
    }
    let path = path.ok_or_else(|| ControlError::new("MODEL_CREDENTIAL_NOT_FOUND"))?;
    let raw = std::fs::read_to_string(path)
        .map_err(|_| ControlError::new("MODEL_CREDENTIAL_FILE_UNREADABLE"))?;
    let values: Value = serde_json::from_str(&raw)
        .map_err(|_| ControlError::new("MODEL_CREDENTIAL_FILE_INVALID"))?;
    let credential = values
        .get(reference)
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("MODEL_CREDENTIAL_NOT_FOUND"))?;
    Ok(json!({reference: credential}).to_string())
}

#[cfg(test)]
mod companion_tests {
    use super::*;
    #[test]
    fn model_process_receives_only_the_selected_credential() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("credentials.json");
        std::fs::write(&path, r#"{"one":"first-secret","two":"second-secret"}"#).unwrap();
        let selected =
            selected_model_credentials(Some(&path), &json!({"credential_ref":"one"})).unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(&selected).unwrap(),
            json!({"one":"first-secret"})
        );
        assert_eq!(
            selected_model_credentials(None, &json!({"credential_ref":""})).unwrap(),
            "{}"
        );
        assert_eq!(
            selected_model_credentials(Some(&path), &json!({"credential_ref":"missing"}))
                .unwrap_err()
                .code,
            "MODEL_CREDENTIAL_NOT_FOUND"
        );
    }
    #[test]
    fn selected_tools_share_one_exact_service_or_fail_without_replacing_it() {
        let first = json!({"image":"registry/browser@sha256:aaa","argv":["/browser"],"port":9222});
        let mut selected = None;
        merge_companion(&mut selected, &first).unwrap();
        merge_companion(&mut selected, &first).unwrap();
        for field in ["image", "argv", "port"] {
            let mut different = first.clone();
            different[field] = Value::Null;
            assert_eq!(
                merge_companion(&mut selected, &different).unwrap_err().code,
                "COMPANION_REQUIREMENTS_CONFLICT"
            );
            assert_eq!(selected.as_ref(), Some(&first));
        }
    }
}
use uenv_runtime::backends::Engine;

#[cfg(test)]
#[path = "pro_native_scoring_acceptance.rs"]
mod pro_native_scoring_acceptance;

#[cfg(all(test, target_os = "linux"))]
#[path = "role_close_tests.rs"]
mod role_close_tests;
