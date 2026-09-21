//! Dataset-neutral submission and result transactions for the unified protocol.
use crate::application::plan::PlanResolver;
use crate::domain::ports::EpisodeRepository;
use crate::domain::ports::SharedEpisodeRepository;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_common::trajectory;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;

pub struct EpisodeApplication {
    pub schema: Arc<ContractSchema>,
    catalog: ComponentCatalog,
    metadata: Option<uenv_common::catalog_loader::MetadataSource>,
    datasets: uenv_common::dataset_catalog::DatasetCatalog,
    profiles: BTreeMap<(String, String), AgentToolProfile>,
    pub(crate) repository: SharedEpisodeRepository,
    pub changed: Arc<tokio::sync::Notify>,
    pub(crate) files: PathBuf,
}
impl EpisodeApplication {
    pub fn new(
        schema: Arc<ContractSchema>,
        catalog: ComponentCatalog,
        datasets: uenv_common::dataset_catalog::DatasetCatalog,
        profiles: Vec<AgentToolProfile>,
        repository: impl EpisodeRepository + 'static,
        files: PathBuf,
    ) -> Result<Self> {
        LocalFileStore::open(&files)?;
        let mut indexed = BTreeMap::new();
        for profile in profiles {
            let key = (
                string(&profile.agent, "id")?.to_owned(),
                string(&profile.agent, "version")?.to_owned(),
            );
            if indexed.insert(key, profile).is_some() {
                return Err(ControlError::new("DUPLICATE_AGENT_PROFILE"));
            }
        }
        Ok(Self {
            schema,
            metadata: None,
            catalog,
            datasets,
            profiles: indexed,
            repository: Arc::new(Mutex::new(Box::new(repository))),
            changed: Arc::new(tokio::sync::Notify::new()),
            files,
        })
    }
    pub fn with_metadata(mut self, source: uenv_common::catalog_loader::MetadataSource) -> Self {
        self.metadata = Some(source);
        self
    }
    pub fn dispatch_schema(&self, commands: &[(Value, bool)]) -> Result<ContractSchema> {
        let mut schema = (*self.schema).clone();
        if let Some(source) = &self.metadata {
            for (dispatch, _) in commands {
                let plan = &dispatch["plan"];
                let metadata = source.selected(plan, &[plan["task"]["dataset"].clone()])?;
                for extension in metadata.schemas {
                    schema.register_extension(extension)?;
                }
            }
        }
        Ok(schema)
    }
    pub fn begin_input_upload(
        &self,
        reference: &Value,
    ) -> Result<uenv_common::storage::FileUpload> {
        LocalFileStore::open(&self.files)?.begin_upload(reference)
    }
    pub fn finish_input_upload(&self, upload: uenv_common::storage::FileUpload) -> Result<Value> {
        let reference = upload.finish()?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .record_input_file(&reference)?;
        Ok(reference)
    }
    pub fn submit(&self, batch: &Value, now: u64) -> Result<Value> {
        self.schema.validate_shape("BatchRequest", batch)?;
        self.schema.validate_shape("RunSpec", &batch["run_spec"])?;
        let selected = if let Some(source) = &self.metadata {
            let mut datasets = BTreeMap::new();
            for episode in batch["episodes"]
                .as_array()
                .ok_or_else(|| ControlError::new("INVALID_BATCH"))?
            {
                let dataset = &episode["task"]["dataset"];
                self.schema.validate("DatasetRef", dataset)?;
                datasets.insert(uenv_contracts::digest(dataset)?, dataset.clone());
            }
            Some(source.selected(
                &batch["run_spec"],
                &datasets.into_values().collect::<Vec<_>>(),
            )?)
        } else {
            None
        };
        let resolved = selected.as_ref().map(|m| m.resolve()).transpose()?;
        let schema = resolved
            .as_ref()
            .map_or(self.schema.as_ref(), |(schema, _)| schema);
        let catalog = resolved
            .as_ref()
            .map_or(&self.catalog, |(_, catalog)| catalog);
        let datasets = selected.as_ref().map(|m| m.dataset_catalog()).transpose()?;
        schema.validate("BatchRequest", batch)?;
        let (receipt, mut plans) = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .submission_snapshot(batch, schema)?;
        if let Some(receipt) = receipt {
            return Ok(receipt);
        }
        {
            let repository = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
            for episode in batch["episodes"].as_array().unwrap() {
                let mut references = std::collections::BTreeSet::new();
                uenv_common::references::collect_references(&batch["run_spec"], &mut references);
                uenv_common::references::collect_references(
                    &episode["task"]["input"],
                    &mut references,
                );
                if batch["run_spec"]["scoring"]["enabled"] == true
                    && let Some(private) = episode.get("private_data")
                {
                    uenv_common::references::collect_references(private, &mut references);
                }
                for bytes in references {
                    let reference: Value = serde_json::from_slice(&bytes)
                        .map_err(|_| ControlError::new("INVALID_INPUT_FILE"))?;
                    if !repository.has_input_file(&reference)? {
                        return Err(ControlError::new("INPUT_FILE_NOT_UPLOADED"));
                    }
                }
            }
        }
        let agent = &batch["run_spec"]["agent"]["implementation"];
        let key = (
            string(agent, "id")?.to_owned(),
            string(agent, "version")?.to_owned(),
        );
        let profile = if let Some(metadata) = &selected {
            metadata
                .agent_profiles
                .iter()
                .find(|p| p.agent["id"] == key.0 && p.agent["version"] == key.1)
        } else {
            self.profiles.get(&key)
        }
        .ok_or_else(|| ControlError::new("AGENT_PROFILE_NOT_INSTALLED"))?;
        let resolver = PlanResolver {
            schema: schema,
            catalog,
            datasets: datasets.as_ref().unwrap_or(&self.datasets),
            agent_profile: profile,
        };
        // Plan construction performs no external resource preparation.
        for episode in batch["episodes"].as_array().unwrap() {
            let id = string(episode, "episode_id")?;
            if plans.contains_key(id) {
                continue;
            }
            let plan = resolver.resolve(episode, &batch["run_spec"], now)?;
            plans.insert(id.to_owned(), plan);
        }
        let result = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .submit(batch, schema, &|episode, _| {
                plans
                    .get(string(episode, "episode_id")?)
                    .cloned()
                    .ok_or_else(|| ControlError::new("PREPARED_PLAN_MISSING"))
            })?;
        self.changed.notify_one();
        Ok(result)
    }
    pub fn read_results(&self, query: &Value) -> Result<Vec<Value>> {
        self.schema.validate("CursorRequest", query)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .result_events(query)
    }
    pub fn cancel(&self, request: &Value, now: u64) -> Result<()> {
        self.schema.validate("CancelRequest", request)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .cancel_episode(request, now)?;
        self.changed.notify_one();
        Ok(())
    }
    pub fn list_runs(&self, request: &Value) -> Result<Value> {
        self.schema.validate("RunListRequest", request)?;
        let limit = uenv_contracts::u64_field(request, "limit")? as usize;
        let offset = usize::try_from(uenv_contracts::u64_field(request, "offset")?)
            .map_err(|_| ControlError::new("INVALID_RUN_OFFSET"))?;
        let repository = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        let ids = repository.run_ids(limit + 1, offset)?;
        let runs = ids
            .iter()
            .take(limit)
            .map(|id| repository.run_status(id))
            .collect::<Result<Vec<_>>>()?;
        let mut response = serde_json::json!({"runs": runs});
        if ids.len() > limit {
            response["next_offset"] = serde_json::json!(
                offset
                    .checked_add(limit)
                    .ok_or_else(|| ControlError::new("INVALID_RUN_OFFSET"))?
            );
        }
        self.schema.validate("RunListResponse", &response)?;
        Ok(response)
    }

    pub fn run_status(&self, request: &Value) -> Result<Value> {
        self.schema.validate("RunQuery", request)?;
        let result = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .run_status(string(request, "run_id")?)?;
        self.schema.validate("RunStatus", &result)?;
        Ok(result)
    }
    pub fn cancel_run(&self, request: &Value, now: u64) -> Result<()> {
        self.schema.validate("RunQuery", request)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .cancel_run(string(request, "run_id")?, now)?;
        self.changed.notify_one();
        Ok(())
    }
    pub fn dispatch(
        &self,
        episode_id: &str,
        worker: &Value,
        epoch: u64,
        now: u64,
        lease_ms: u64,
    ) -> Result<Value> {
        self.schema.validate("WorkerRegistration", worker)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .dispatch(episode_id, worker, epoch, now, lease_ms)
    }
    pub fn accept_result(&self, report: &Value, now: u64) -> Result<()> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .accept_result(report, &self.schema, now)
    }
    pub fn expire_deadlines(&self, now: u64) -> Result<usize> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .expire_deadlines(now)
    }
    pub fn queued(&self, now: u64, limit: usize) -> Result<Vec<String>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .queued(now, limit)
    }
    pub fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool)>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .assigned(worker_id)
    }
    pub fn confirm_cleanup(&self, worker_id: &str, value: &Value, now: u64) -> Result<()> {
        self.schema.validate("CleanupConfirmation", value)?;
        let changed = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .confirm_cleanup(worker_id, value, now)?;
        if changed {
            self.changed.notify_one();
        }
        Ok(())
    }
    pub fn open_result_file(&self, query: &Value) -> Result<Box<dyn std::io::Read>> {
        use uenv_common::ports::Clock;
        self.open_result_file_at(query, uenv_common::ports::SystemClock.unix_time_ms())
    }

    pub fn open_result_file_at(&self, query: &Value, now: u64) -> Result<Box<dyn std::io::Read>> {
        self.schema.validate("ResultFileRequest", query)?;
        let result = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .attempt_result(
                string(query, "episode_id")?,
                uenv_contracts::u64_field(query, "attempt_id")?,
            )?;
        let reference = &query["artifact_ref"];
        let encoded = uenv_contracts::canonical_bytes(reference)?;
        if !self.result_file_grants(query)?.contains(&encoded) {
            return Err(ControlError::new("RESULT_FILE_ACCESS_DENIED"));
        }
        let mut allowed = std::collections::BTreeSet::new();
        // These references passed Worker ownership checks before result acceptance.
        if let Some(answer) = result.get("final_answer") {
            uenv_common::references::collect_references(answer, &mut allowed);
        }
        if let Some(evidence) = result.pointer("/score/evidence") {
            uenv_common::references::collect_references(evidence, &mut allowed);
        }
        let files = LocalFileStore::open(&self.files)?;
        if allowed.contains(&encoded) {
            return files.open_reader(reference);
        }
        if let Some(root) = result.get("trajectory_ref") {
            let expires = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .trajectory_expires_at(
                    string(query, "episode_id")?,
                    uenv_contracts::u64_field(query, "attempt_id")?,
                )?;
            if reference == root && now >= expires {
                return Err(ControlError::new("TRAJECTORY_EXPIRED"));
            }
            if now >= expires && !files.object_exists(root)? {
                return Err(ControlError::new("RESULT_FILE_ACCESS_DENIED"));
            }
            let manifest = trajectory::read_manifest(root, &result, &files, &self.schema)?;
            if reference == root
                || manifest["event_segments"]
                    .as_array()
                    .unwrap()
                    .contains(reference)
            {
                if now >= expires {
                    return Err(ControlError::new("TRAJECTORY_EXPIRED"));
                }
                return files.open_reader(reference);
            }
            if now < expires {
                let dependencies = trajectory::result_references(&result, &files, &self.schema)?;
                if dependencies.contains(reference) {
                    return files.open_reader(reference);
                }
            }
        }
        Err(ControlError::new("RESULT_FILE_ACCESS_DENIED"))
    }
    pub fn accept_worker_result(&self, worker_id: &str, report: &Value, now: u64) -> Result<()> {
        self.schema.validate("ResultReport", report)?;
        {
            let db = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
            db.verify_report_worker(worker_id, report)?;
            if db.is_report_accepted(report)? {
                return Ok(());
            }
        }
        // Files must already be durable and readable by Server before ACK.
        // Worker transfers dependencies through the control plane before reporting.
        self.verify_result_files(&report["result"])?;
        let mut db = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        db.verify_report_worker(worker_id, report)?;
        db.accept_result(report, &self.schema, now)?;
        drop(db);
        self.changed.notify_one();
        Ok(())
    }
}

/// Resolve the managed template before any Worker exists (including scale-to-zero).
pub fn worker_metadata(
    source: &uenv_common::catalog_loader::MetadataSource,
    worker: &Value,
) -> Result<uenv_common::catalog_loader::InstalledCatalog> {
    let components: uenv_common::catalog_loader::ComponentSelection =
        serde_json::from_value(worker["components"].clone())
            .map_err(|_| ControlError::new("INVALID_WORKER_COMPONENTS"))?;
    let mut request = serde_json::json!({"operation":"selection", "components":components,
        "hub":source.hub,"worker_program":source.worker_program});
    let runtime = &worker["runtime"];
    let mut backends = vec![];
    if runtime["process_profiles"]
        .as_object()
        .is_some_and(|m| !m.is_empty())
    {
        backends.push("process");
    }
    if runtime.get("docker").is_some_and(|v| !v.is_null()) {
        backends.push("docker");
    }
    if runtime.get("podman").is_some_and(|v| !v.is_null()) {
        backends.push("podman");
    }
    request["backends"] = serde_json::json!(backends);
    serde_json::from_value(uenv_common::catalog_loader::metadata_request(
        &source.python,
        &request,
    )?)
    .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))
}
