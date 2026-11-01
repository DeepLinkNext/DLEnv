//! Dataset-neutral submission and result transactions for the unified protocol.
mod metadata;
use crate::application::plan::PlanResolver;
use crate::domain::ports::EpisodeRepository;
use crate::domain::ports::SharedEpisodeRepository;
use metadata::{MetadataCache, MetadataKey};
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
    metadata_cache: MetadataCache,
    profiles: BTreeMap<(String, String), AgentToolProfile>,
    model_services: crate::domain::model_service::ModelServiceCatalog,
    instance_image_map: Option<crate::domain::instance_image_map::InstanceImageMapper>,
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
            metadata_cache: MetadataCache::default(),
            catalog,
            datasets,
            profiles: indexed,
            model_services: Default::default(),
            instance_image_map: None,
            repository: Arc::new(Mutex::new(Box::new(repository))),
            changed: Arc::new(tokio::sync::Notify::new()),
            files,
        })
    }
    pub fn with_metadata(mut self, source: uenv_common::catalog_loader::MetadataSource) -> Self {
        self.metadata = Some(source);
        self.metadata_cache = MetadataCache::default();
        self
    }
    pub fn with_model_services(
        mut self,
        pools: Vec<crate::domain::model_service::ModelServicePool>,
    ) -> Result<Self> {
        self.model_services = crate::domain::model_service::ModelServiceCatalog::new(pools)?;
        Ok(self)
    }
    pub fn with_instance_image_map(
        mut self,
        mapper: Option<crate::domain::instance_image_map::InstanceImageMapper>,
    ) -> Self {
        self.instance_image_map = mapper;
        self
    }
    pub fn acquire_model_permit(
        &self,
        worker_id: &str,
        request: &Value,
        now: u64,
    ) -> Result<Value> {
        self.schema.validate("ModelPermitRequest", request)?;
        let service_id = string(request, "service_id")?;
        let hard_limit = self
            .model_services
            .get(service_id)
            .and_then(crate::domain::model_service::ModelServicePool::hard_limit)
            .ok_or_else(|| ControlError::new("MODEL_SERVICE_POOL_UNKNOWN"))?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .acquire_model_permit(worker_id, request, hard_limit, now)
    }
    pub fn release_model_permit(&self, worker_id: &str, request: &Value, now: u64) -> Result<()> {
        self.schema.validate("ModelPermitRelease", request)?;
        let hard_limit = self
            .model_services
            .get(string(request, "service_id")?)
            .and_then(crate::domain::model_service::ModelServicePool::hard_limit)
            .ok_or_else(|| ControlError::new("MODEL_SERVICE_POOL_UNKNOWN"))?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .release_model_permit(worker_id, request, hard_limit, now)?;
        Ok(())
    }
    pub fn dispatch_schema(&self, commands: &[(Value, bool, bool)]) -> Result<ContractSchema> {
        let Some(source) = &self.metadata else {
            return Ok((*self.schema).clone());
        };
        let mut schema: Option<ContractSchema> = None;
        let mut seen = std::collections::BTreeSet::new();
        for (dispatch, _, _) in commands {
            let plan = &dispatch["plan"];
            // Instance interactions have no Agent/Dataset packages or extension
            // schemas. Keep their dispatch, abort and result acknowledgement on
            // the same bundled contract used when submitting the instance.
            if plan["execution_kind"] == "instance_interaction" {
                continue;
            }
            let datasets = [plan["task"]["dataset"].clone()];
            // Check every requested digest, but merge each publication set once.
            let metadata = self.metadata_cache.selected(source, plan, &datasets)?;
            if !seen.insert(MetadataKey::new(plan, &datasets)?) {
                continue;
            }
            if let Some(schema) = &mut schema {
                for extension in &metadata.extensions {
                    schema.register_extension(extension.clone())?;
                }
            } else {
                schema = Some(metadata.schema.clone());
            }
        }
        Ok(schema.unwrap_or_else(|| (*self.schema).clone()))
    }
    fn result_schema(&self, identity: &Value) -> Result<ContractSchema> {
        if self.metadata.is_none() {
            return Ok((*self.schema).clone());
        }
        let dispatch = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .attempt_dispatch(
                string(identity, "episode_id")?,
                uenv_contracts::u64_field(identity, "attempt_id")?,
            )?;
        // Reuse the same pinned metadata as dispatch; never infer schemas from
        // untrusted result contents or hold the database lock during Hub I/O.
        self.dispatch_schema(&[(dispatch, false, false)])
    }

    pub fn existing_input_file(&self, reference: &Value) -> Result<bool> {
        self.schema.validate("ArtifactRef", reference)?;
        // A result object is not an input capability. Reuse only content that
        // already completed the ordinary input upload and registration path.
        if !self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .has_input_file(reference)?
        {
            return Ok(false);
        }
        let files = LocalFileStore::open(&self.files)?;
        if !files.object_exists(reference)? {
            return Ok(false);
        }
        drop(files.open_reader(reference).map_err(|error| {
            if error.code == "ARTIFACT_INTEGRITY_MISMATCH" {
                ControlError::new("INPUT_FILE_INTEGRITY_MISMATCH")
            } else {
                error
            }
        })?);
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .record_input_file(reference)?;
        Ok(true)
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
        // Instance-interaction runs carry no model; model-service mapping
        // only constrains runs that actually call a model (mirrors the
        // submission boundary in the public SDK's prepare_run).
        if batch["run_spec"]["execution_kind"] != "instance_interaction" {
            self.model_services
                .validate_model(&batch["run_spec"]["model"])?;
        }
        // Instance-interaction episodes have no dataset task to resolve
        // metadata for; the instance plan branch ignores catalog/datasets.
        let selected = if batch["run_spec"]["execution_kind"] == "instance_interaction" {
            None
        } else if let Some(source) = &self.metadata {
            let mut datasets = BTreeMap::new();
            for episode in batch["episodes"]
                .as_array()
                .ok_or_else(|| ControlError::new("INVALID_BATCH"))?
            {
                let dataset = &episode["task"]["dataset"];
                self.schema.validate("DatasetRef", dataset)?;
                datasets.insert(uenv_contracts::digest(dataset)?, dataset.clone());
            }
            Some(self.metadata_cache.selected(
                source,
                &batch["run_spec"],
                &datasets.into_values().collect::<Vec<_>>(),
            )?)
        } else {
            None
        };
        let schema = selected
            .as_ref()
            .map_or(self.schema.as_ref(), |m| &m.schema);
        let catalog = selected.as_ref().map_or(&self.catalog, |m| &m.catalog);
        let datasets = selected.as_ref().map_or(&self.datasets, |m| &m.datasets);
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
                if batch["run_spec"]["execution_kind"] != "instance_interaction" {
                    uenv_common::references::collect_references(
                        &episode["task"]["input"],
                        &mut references,
                    );
                }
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
        let profile = if batch["run_spec"]["execution_kind"] == "instance_interaction" {
            None
        } else {
            let agent = &batch["run_spec"]["agent"]["implementation"];
            let key = (
                string(agent, "id")?.to_owned(),
                string(agent, "version")?.to_owned(),
            );
            Some(
                if let Some(metadata) = &selected {
                    metadata
                        .agent_profiles
                        .iter()
                        .find(|p| p.agent["id"] == key.0 && p.agent["version"] == key.1)
                } else {
                    self.profiles.get(&key)
                }
                .ok_or_else(|| ControlError::new("AGENT_PROFILE_NOT_INSTALLED"))?,
            )
        };
        let resolver = PlanResolver {
            schema: schema,
            catalog,
            datasets,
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

    pub fn submit_as(&self, batch: &Value, now: u64, principal: &str) -> Result<Value> {
        let mut batch = batch.clone();
        if let Some(mapper) = &self.instance_image_map {
            mapper.apply_batch(&mut batch)?;
        }
        let run = &batch["run_spec"];
        if run["execution_kind"] == "instance_interaction" {
            let run_id = string(run, "run_id")?;
            let owner = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .run_owner(run_id)?;
            if let Some(owner) = owner
                && owner != principal
            {
                return Err(ControlError::new("RUN_OWNER_CONFLICT"));
            }
        }
        let receipt = self.submit(&batch, now)?;
        if run["execution_kind"] == "instance_interaction" {
            self.repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .bind_run_owner(string(run, "run_id")?, principal)?;
        }
        Ok(receipt)
    }

    pub fn authorize_run_principal(&self, run_id: &str, principal: &str) -> Result<()> {
        let run = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .run_spec(run_id)?;
        if run["execution_kind"] == "instance_interaction" {
            let owner = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .run_owner(run_id)?
                .ok_or_else(|| ControlError::new("RUN_OWNER_MISSING"))?;
            if owner != principal {
                return Err(ControlError::new("RUN_ACCESS_DENIED"));
            }
        }
        Ok(())
    }

    /// Stored RunSpec exactly as submitted, without metadata re-resolution.
    /// Interface layers that only need descriptive fields (for example the
    /// REST façade's environment body) use this instead of `run_spec`,
    /// whose metadata selection assumes dataset-backed runs.
    pub fn stored_run_spec(&self, run_id: &str) -> Result<Value> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .run_spec(run_id)
    }

    /// Owning run of an episode, for interface layers that already performed
    /// `authorize_episode_owner` and need run context for response bodies.
    pub fn episode_run_id(&self, episode_id: &str) -> Result<String> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .episode_run_id(episode_id)?
            .ok_or_else(|| ControlError::new("EPISODE_NOT_FOUND"))
    }

    pub fn authorize_episode_owner(&self, episode_id: &str, principal: &str) -> Result<()> {
        let run_id = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .episode_run_id(episode_id)?
            .ok_or_else(|| ControlError::new("EPISODE_NOT_FOUND"))?;
        self.authorize_run_principal(&run_id, principal)
    }

    pub fn authorize_episode_principal(
        &self,
        episode_id: &str,
        attempt_id: u64,
        principal: &str,
    ) -> Result<()> {
        let dispatch = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .attempt_dispatch(episode_id, attempt_id)?;
        self.authorize_run_principal(
            dispatch["plan"]["run_id"]
                .as_str()
                .ok_or_else(|| ControlError::new("INVALID_ATTEMPT_DISPATCH"))?,
            principal,
        )
    }

    pub fn instance_dispatch(&self, episode_id: &str, principal: &str) -> Result<Value> {
        self.authorize_episode_owner(episode_id, principal)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .active_dispatch(episode_id)?
            .ok_or_else(|| ControlError::new("INSTANCE_ATTEMPT_NOT_ACTIVE"))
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
    pub fn pause(&self, request: &Value, now: u64) -> Result<()> {
        self.schema.validate("CancelRequest", request)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .pause_episode(request, now)?;
        self.changed.notify_one();
        Ok(())
    }

    /// Resume a paused episode from its committed checkpoint. The checkpoint
    /// state object was uploaded to the Server file store together with the
    /// paused result; it is embedded in the new plan so any Worker can pick
    /// up the attempt.
    pub fn resume(&self, request: &Value, now: u64) -> Result<()> {
        self.schema.validate("CancelRequest", request)?;
        let episode_id = uenv_contracts::string(request, "episode_id")?;
        let mut repository = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        let manifest = repository.paused_checkpoint(episode_id)?;
        let state_ref = manifest
            .get("state_ref")
            .cloned()
            .unwrap_or(serde_json::Value::Null);
        let files = LocalFileStore::open(&self.files)?;
        let mut reader = files
            .open_reader(&state_ref)
            .map_err(|_| ControlError::new("CHECKPOINT_STATE_MISSING"))?;
        let mut bytes = Vec::new();
        std::io::Read::read_to_end(&mut reader, &mut bytes)
            .map_err(|_| ControlError::new("CHECKPOINT_STATE_MISSING"))?;
        let state: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ControlError::new("CHECKPOINT_STATE_INVALID"))?;
        repository.resume_episode(episode_id, &state, &self.schema, now)?;
        drop(repository);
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

    pub fn list_runs_for(&self, request: &Value, principal: &str) -> Result<Value> {
        self.schema.validate("RunListRequest", request)?;
        let limit = uenv_contracts::u64_field(request, "limit")? as usize;
        let offset = usize::try_from(uenv_contracts::u64_field(request, "offset")?)
            .map_err(|_| ControlError::new("INVALID_RUN_OFFSET"))?;
        let repository = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        let ids = repository.run_ids(limit.saturating_mul(2).saturating_add(1), offset)?;
        let mut runs = Vec::new();
        for id in ids {
            let spec = repository.run_spec(&id)?;
            if spec["execution_kind"] == "instance_interaction"
                && repository.run_owner(&id)?.as_deref() != Some(principal)
            {
                continue;
            }
            runs.push(repository.run_status(&id)?);
            if runs.len() == limit {
                break;
            }
        }
        let response = serde_json::json!({"runs": runs});
        self.schema.validate("RunListResponse", &response)?;
        Ok(response)
    }

    pub fn run_spec(&self, request: &Value) -> Result<(Value, ContractSchema)> {
        self.schema.validate("RunQuery", request)?;
        let result = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .run_spec(string(request, "run_id")?)?;
        // Release the database lock before resolving pinned package schemas.
        let schema = if let Some(source) = &self.metadata {
            self.metadata_cache
                .selected(source, &result, &[])?
                .schema
                .clone()
        } else {
            (*self.schema).clone()
        };
        schema.validate("RunSpec", &result)?;
        Ok((result, schema))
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
    pub fn assigned(&self, worker_id: &str) -> Result<Vec<(Value, bool, bool)>> {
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
    pub fn report_instance_state(&self, worker_id: &str, value: &Value, now: u64) -> Result<()> {
        self.schema.validate("InstanceStateReport", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .report_instance_state(worker_id, value, now)
    }
    pub fn report_instance_operation(&self, worker_id: &str, value: &Value, now: u64) -> Result<()> {
        self.schema.validate("InstanceOperationReport", value)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .report_instance_operation(worker_id, value, now)
    }
    /// State reported for the authorized dispatch. Until its first report,
    /// the Server knows only that this attempt is pending, not ready.
    /// Both public transports use this projection instead of racing the
    /// Worker's private session record while it is being opened.
    pub fn instance_state_projection(&self, episode_id: &str, attempt_id: u64) -> Result<Value> {
        use uenv_common::ports::{Clock, SystemClock};
        let state = self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .instance_state_projection(episode_id, attempt_id)?;
        Ok(state.unwrap_or_else(|| serde_json::json!({
            "episode_id": episode_id,
            "state": "pending",
            "updated_at_ms": SystemClock.unix_time_ms(),
        })))
    }
    pub fn instance_operation_projection(&self, episode_id: &str, attempt_id: u64, operation_id: &str) -> Result<Option<Value>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .instance_operation_projection(episode_id, attempt_id, operation_id)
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
        let expires = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .result_files_expires_at(
                string(query, "episode_id")?,
                uenv_contracts::u64_field(query, "attempt_id")?,
            )?;
        if expires.is_some_and(|expiry| now >= expiry) {
            return Err(ControlError::new("RESULT_FILES_EXPIRED"));
        }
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
                let schema = self.result_schema(&result)?;
                let dependencies = trajectory::result_references(&result, &files, &schema)?;
                if dependencies.contains(reference) {
                    return files.open_reader(reference);
                }
            }
        }
        Err(ControlError::new("RESULT_FILE_ACCESS_DENIED"))
    }
    pub fn accept_worker_result(&self, worker_id: &str, report: &Value, now: u64) -> Result<()> {
        self.schema.validate_shape("ResultReport", report)?;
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
        let schema = self.result_schema(&report["result"])?;
        schema.validate("ResultReport", report)?;
        self.verify_result_files(&report["result"], &schema)?;
        let mut db = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
        db.verify_report_worker(worker_id, report)?;
        db.accept_result(report, &schema, now)?;
        drop(db);
        self.changed.notify_one();
        Ok(())
    }
}
