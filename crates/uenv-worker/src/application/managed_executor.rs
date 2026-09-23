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
    /// Derived from selected, verified package manifests at startup.
    #[serde(skip)]
    pub component_packages: Vec<InstalledPackage>,
    pub model_credentials_file: Option<PathBuf>,
    #[serde(default)]
    pub prepared_images: Vec<uenv_runtime::images::PreparedImage>,
    #[serde(default)]
    pub preparation: super::prewarm::PreparationSettings,
}
pub struct ManagedExecutor {
    pub settings: RuntimeSettings,
    pub schema: Arc<ContractSchema>,
    pub schemas: Vec<Value>,
    pub capabilities: BTreeSet<String>,
    pub files: PathBuf,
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
    fn state_snapshot(&mut self, ms: u64) -> Result<Option<Value>> {
        RpcEnvironmentHost {
            readable_artifacts: self.readable_artifacts.clone(),
            process: self.get()?,
            files: self.files.clone(),
        }
        .state_snapshot(ms)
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
        RpcModelProvider(self.get()?).generate_with_files(r, self.files.clone())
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
    fn freeze(&mut self, ms: u64) -> Result<()> {
        RpcToolHost::with_artifact_access(self.get()?, self.readable_artifacts.clone()).freeze(ms)
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}
struct RoleBackend {
    backend: LinuxBackend,
    settings: RuntimeSettings,
    bootstrap: Value,
    slots: BTreeMap<String, Slot>,
    cancel: RpcCancellation,
    files: Rc<RefCell<dyn FileStore>>,
    test_result: Option<Value>,
    task: Value,
    runtime: Option<Value>,
    companion: Option<Value>,
    companion_tools: Vec<String>,
}
impl Backend for RoleBackend {
    fn open(&mut self, b: &Value, _r: Option<&Value>, internet: bool, ms: u64) -> Result<Value> {
        let started = std::time::Instant::now();
        let session = self.backend.open(b, self.runtime.as_ref(), internet, ms)?;
        let mut task_bootstrap = self.bootstrap.clone();
        if let Some(spec) = &self.companion {
            if self.cancel.is_cancelled() {
                return Err(ControlError::new("EPISODE_CANCELLED"));
            }
            let remaining = ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|n| *n > 0)
                .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
            let endpoint = self.backend.start_companion(spec, remaining)?;
            task_bootstrap["tool_services"] = json!(
                self.companion_tools
                    .iter()
                    .map(|name| (name.clone(), endpoint.clone()))
                    .collect::<BTreeMap<_, _>>()
            );
        }
        let encoded = task_bootstrap.to_string();
        for (role, slot) in &self.slots {
            let mut cmd = if role == "model" {
                // Only the trusted transport gets model credentials/network.
                let mut c = self.backend.managed_command(&[
                    self.settings.python.to_string_lossy().into_owned(),
                    "-m".into(),
                    "uenv.worker.task_host".into(),
                    "uenv.worker.bootstrap:create_model".into(),
                ])?;
                c.env("UENV_BOOTSTRAP", &encoded);
                if let Some(path) = &self.settings.model_credentials_file {
                    c.env(
                        "UENV_MODEL_CREDENTIALS",
                        std::fs::read_to_string(path)
                            .map_err(|_| ControlError::new("MODEL_CREDENTIAL_FILE_UNREADABLE"))?,
                    );
                }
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
        Ok(session)
    }
    fn freeze(&mut self, ms: u64) -> Result<()> {
        // Tool executors have closed before freezing the task filesystem.
        self.backend.freeze(ms)
    }
    fn run_tests(&mut self, request: &Value) -> Result<Value> {
        if let Some(result) = &self.test_result {
            return Ok(result.clone());
        }
        let started = std::time::Instant::now();
        let limit = uenv_contracts::u64_field(request, "remaining_timeout_ms")?;
        let remaining = || {
            limit
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|n| *n > 0)
                .ok_or_else(|| ControlError::new("SCORER_TIMEOUT"))
        };
        let mut bootstrap = self.bootstrap.clone();
        bootstrap["task"] = self.task.clone();
        self.backend.prepare_tests(remaining()?)?;
        let mut command = self.backend.role_command(
            "test",
            &self.settings.platform_rootfs,
            std::path::Path::new(string(&bootstrap, "package_directory")?),
            &self
                .settings
                .role_arguments("uenv.worker.test_host:create")?,
            &bootstrap.to_string(),
            remaining()?,
        )?;
        let process = RpcProcess::spawn_with_cancellation(&mut command, self.cancel.clone())?;
        let mut allowed = BTreeSet::new();
        uenv_common::references::collect_references(request, &mut allowed);
        let mut readers = uenv_common::storage::ArtifactReaders::default();
        let result = process.call_with(
            "test.run",
            request.clone(),
            remaining()?,
            &mut |method, params| {
                remaining()?;
                match method {
                    "__poll" => Ok(Value::Null),
                    "test.run_program" => {
                        let output = self.backend.run_program(params, remaining()?)?;
                        if self.cancel.is_cancelled() {
                            return Err(ControlError::new("EPISODE_CANCELLED"));
                        }
                        Ok(json!({"exit_code": output.command.exit_code,
                            "stdout": String::from_utf8_lossy(&output.command.stdout),
                            "stderr": String::from_utf8_lossy(&output.command.stderr),
                            "output_files": output.output_files}))
                    }
                    "test.read_artifact" => readers.read_chunk(params, |reference| {
                        if !allowed.contains(&uenv_contracts::canonical_bytes(reference)?) {
                            return Err(ControlError::new("SCORING_ARTIFACT_ACCESS_DENIED"));
                        }
                        self.files.borrow().open_reader(reference)
                    }),
                    _ => Err(ControlError::new("RPC_METHOD_NOT_ALLOWED")),
                }
            },
        );
        process.close();
        let mut result = result?;
        let report = result
            .as_object_mut()
            .ok_or_else(|| ControlError::new("INVALID_TEST_EXECUTION_RESULT"))?
            .remove("report")
            .ok_or_else(|| ControlError::new("TEST_EXECUTION_REPORT_MISSING"))?;
        result["report_ref"] = self.files.borrow_mut().put_bytes(
            &uenv_contracts::canonical_bytes(&report)?,
            "application/json",
        )?;
        ContractSchema::bundled().validate("TestExecutionResult", &result)?;
        let count = uenv_contracts::u64_field(&result, "tests_run")?;
        if uenv_contracts::u64_field(&result, "tests_passed")? > count {
            return Err(ControlError::new("INVALID_TEST_EXECUTION_TEST_COUNTS"));
        }
        self.test_result = Some(result.clone());
        Ok(result)
    }
    fn close(&mut self) -> Result<()> {
        for slot in self.slots.values() {
            if let Some(p) = slot.borrow_mut().take() {
                p.close();
            }
        }
        self.backend.close()
    }
}
impl AttemptExecutor for ManagedExecutor {
    fn recover(&self, plan: &Value) -> Result<()> {
        ManagedExecutor::recover(self, plan)
    }
    fn execute(
        &self,
        dispatch: &Value,
        files: &mut LocalFileStore,
        cancel: &RpcCancellation,
    ) -> Result<Value> {
        let plan = &dispatch["plan"];
        let engine = super::runtime_resources::engine(&self.settings, plan)?;
        let packages = verified_packages(
            &self.settings.platform_rootfs,
            &self.settings.component_packages,
        )?;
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
                    self.schema.validate("CompanionContainer", service)?;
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
        let bootstrap = json!({"schemas":self.schemas,"package_directory":directory,"dataset_package":plan["dataset_package"],"agent_id":plan["agent"]["implementation"]["id"],"agent_package":&agent_package.location,"component_packages":selected_packages.values().collect::<Vec<_>>(),"native_factories":native_factories,"tool_schemas":tool_schemas,"tool_bindings":plan["tools"]});
        let shared: Rc<RefCell<dyn FileStore>> =
            Rc::new(RefCell::new(LocalFileStore::open(&self.files)?));
        let mut roles: BTreeMap<String, RoleProcess> = BTreeMap::new();
        let readable_artifacts = Rc::new(RefCell::new(BTreeSet::new()));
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
                },
            );
        }
        let backend = LinuxBackend::for_attempt(engine, &self.settings.session_directory, plan)?
            .with_image_archives(self.settings.prepared_images.clone());
        let mut backend = RoleBackend {
            backend,
            settings: self.settings.clone(),
            bootstrap,
            slots: roles
                .iter()
                .map(|(k, v)| (k.clone(), v.slot.clone()))
                .collect(),
            cancel: cancel.clone(),
            files: shared.clone(),
            test_result: None,
            companion,
            companion_tools,
            task: plan["task"].clone(),
            runtime: super::runtime_resources::select_runtime(
                plan,
                &dataset_package.manifest,
                &dataset_package.location.native_profiles,
                self.settings.default_process_profile.as_deref(),
            )?,
        };
        let mut agent = roles["agent"].clone();
        let mut environment = agent.clone();
        let mut model = roles["model"].clone();
        let mut scorer = roles.get("scorer").cloned();
        let mut tools = agent.clone();
        EpisodeSupervisor::with_cancellation(
            &self.schema,
            &SystemClock,
            cancel,
            self.capabilities.clone(),
        )
        .with_spool(&super::recovery::spool_directory(&self.files)?)
        .execute(
            dispatch,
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
        LinuxBackend::recover_attempt(
            super::runtime_resources::engine(&self.settings, plan)?,
            &self.settings.session_directory,
            plan,
        )
    }
}

impl RuntimeSettings {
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
        for image in &mut self.prepared_images {
            if let Some(archive) = &mut image.archive {
                resolve(root, &mut archive.path);
            }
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

#[cfg(test)]
mod companion_tests {
    use super::*;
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
