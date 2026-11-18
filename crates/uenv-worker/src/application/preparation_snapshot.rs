//! Immutable task content. Installation and image operations remain SDK/Runtime owned.
use super::{managed_executor::RuntimeSettings, package_installation::verified_packages};
use serde_json::{Value, json};
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use uenv_common::{
    catalog_loader::{DatasetCatalogCache, HubSource, InstalledCatalog},
    dataset_catalog::DatasetCatalog,
};
use uenv_contracts::{ContractSchema, ControlError, Result};
use uenv_runtime::images::PreparedImage;

pub struct PreparedSnapshot {
    pub selection: Value,
    pub schema: Arc<ContractSchema>,
    pub settings: RuntimeSettings,
    pub(crate) datasets: Arc<DatasetCatalog>,
    pub(crate) targets: Vec<PreparedImage>,
    pub(crate) _cache_leases: Vec<super::preparation_cache::CacheLease>,
}

impl PreparedSnapshot {
    pub fn load(
        settings: &RuntimeSettings,
        hub: Option<&HubSource>,
        backend: &InstalledCatalog,
        selection: &Value,
        cache: &Arc<super::preparation_cache::PreparationCache>,
        dataset_catalogs: &DatasetCatalogCache,
        remaining: impl Fn() -> Result<u64>,
    ) -> Result<Self> {
        remaining()?;
        // Recover SDK-owned partial downloads before storage admission. Digest
        // locks protect concurrent installers; complete publications stay intact.
        uenv_common::catalog_loader::metadata_request_bounded(
            &settings.python,
            &json!({"operation":"reclaim_staging", "rootfs":settings.platform_rootfs}),
            &remaining,
        )?;
        let space = cache.reserve(settings, &settings.platform_rootfs)?;
        let bounded_remaining = || {
            space.check()?;
            remaining()
        };
        let mut cache_leases = cache.publications(settings, selection)?;
        let metadata = uenv_common::catalog_loader::metadata_request_bounded(
            &settings.python,
            &json!({"operation":"prepare", "selection":selection,
                "rootfs":settings.platform_rootfs, "backend":backend, "hub":hub,
                "native_datasets":settings.dataset_selections}),
            &bounded_remaining,
        )?;
        let installation: InstalledCatalog =
            serde_json::from_value(metadata["metadata"].clone())
                .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))?;
        let (schema, catalog) = installation.resolve()?;
        for component in [
            selection.get("dataset_package"),
            selection.get("agent"),
            selection.get("backend"),
        ]
        .into_iter()
        .flatten()
        .chain(selection["tools"].as_array().unwrap().iter())
        {
            catalog.get(component)?;
        }
        let datasets = dataset_catalogs.get_or_build(&installation, &schema, &catalog)?;
        if selection.get("dataset").is_some()
            && !datasets.identities()?.contains(&selection["dataset"])
        {
            return Err(ControlError::new("DATASET_RELEASE_DIGEST_MISMATCH"));
        }
        let mut settings = settings.clone();
        settings.component_packages = serde_json::from_value(metadata["packages"].clone())
            .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))?;
        let images: Vec<PreparedImage> = serde_json::from_value(metadata["images"].clone())
            .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))?;
        for image in images {
            if let Some(existing) = settings
                .prepared_images
                .iter()
                .find(|entry| entry.backend_id == image.backend_id && entry.image == image.image)
            {
                if existing.registry_image != image.registry_image {
                    return Err(ControlError::new("IMAGE_MAPPING_CONFLICT"));
                }
            } else {
                settings.prepared_images.push(image);
            }
        }
        let packages = verified_packages(&settings.platform_rootfs, &settings.component_packages)?;
        let package = if selection.get("dataset").is_some() {
            Some(
                packages
                    .iter()
                    .find(|p| p.location.component == selection["dataset_package"])
                    .ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?,
            )
        } else {
            None
        };
        let mut plan = json!({"backend":{"implementation":selection["backend"]}});
        if let Some(dataset) = selection.get("dataset") {
            plan["task"] = json!({"dataset":dataset["dataset"]});
        }
        if selection["backend"]["id"] == "backends/process"
            && let Some(package) = package
        {
            settings.prepare_dataset_process(
                &selection["dataset"]["dataset"],
                &package.location.component,
                &package.manifest,
            )?;
        }
        let engine = super::runtime_resources::engine(&settings, &plan)?;
        let mut targets = Vec::new();
        if selection["backend"]["id"] == "backends/process" {
            if let Some(package) = package {
                let (profile, _) = settings.dataset_process(&selection["dataset"]["dataset"])?;
                let installed = settings.component_packages.iter().find(|entry| {
                    entry.component == package.location.component
                }).ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?;
                if !installed.native_profiles.contains(profile) {
                    return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
                }
            }
            if packages.iter().any(|owner| {
                owner.manifest["provided_tools"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .any(|tool| {
                        tool.get("companion").is_some()
                            && selection["tools"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .any(|selected| {
                                    selected["id"] == tool["implementation"]["id"]
                                        && selected["digest"] == owner.location.component["digest"]
                                })
                    })
            }) {
                return Err(ControlError::new("TOOL_COMPANION_REQUIRES_CONTAINER"));
            }
            if selection.get("runtime").is_some() {
                return Err(ControlError::new("PROCESS_IMAGE_CONFLICT"));
            }
        } else {
            let runtime = selection
                .get("runtime")
                .or_else(|| package.and_then(|p| p.manifest.get("runtime")));
            if package.is_some() && runtime.is_none() {
                return Err(ControlError::new("MISSING_IMAGE"));
            }
            if let Some(runtime) = runtime {
                schema.validate("RuntimeSpec", runtime)?;
            }
            let backend_id = selection["backend"]["id"].as_str().unwrap();
            let mut require = |image: &str| {
                if !targets.iter().any(|t: &PreparedImage| t.image == image) {
                    targets.push(
                        settings
                            .prepared_images
                            .iter()
                            .find(|t| t.image == image && t.backend_id == backend_id)
                            .cloned()
                            .unwrap_or_else(|| PreparedImage {
                                backend_id: backend_id.into(),
                                image: image.into(),
                                registry_image: None,
                            }),
                    );
                }
            };
            if let Some(runtime) = runtime {
                require(uenv_contracts::string(runtime, "image")?);
            }
            for owner in &packages {
                for tool in owner.manifest["provided_tools"]
                    .as_array()
                    .into_iter()
                    .flatten()
                {
                    if selection["tools"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .any(|selected| {
                            selected["id"] == tool["implementation"]["id"]
                                && selected["digest"] == owner.location.component["digest"]
                        })
                        && let Some(image) =
                            tool.pointer("/companion/image").and_then(Value::as_str)
                    {
                        require(image);
                    }
                }
            }
            for target in &targets {
                let image_space =
                    std::cell::RefCell::new(None::<super::preparation_cache::SpaceReservation>);
                let started = std::time::Instant::now();
                let image_remaining = || {
                    if let Some(guard) = image_space.borrow().as_ref() {
                        guard.check()?;
                    }
                    let ms = bounded_remaining()?.min(
                        settings
                            .preparation
                            .image_timeout_ms
                            .saturating_sub(started.elapsed().as_millis() as u64),
                    );
                    if ms == 0 {
                        return Err(ControlError::new("IMAGE_PREPARATION_TIMEOUT"));
                    }
                    Ok(ms)
                };
                let lease = cache.image(&engine, target)?;
                uenv_runtime::images::prepare_managed(
                    &engine,
                    &target.image,
                    target.registry_image.as_deref(),
                    image_remaining,
                    || {
                        let path = uenv_runtime::images::store_directory(&engine, remaining()?)?;
                        if uenv_runtime::backends::storage_capacity(&path)?.0 != space.device {
                            *image_space.borrow_mut() = Some(cache.reserve(&settings, &path)?);
                        }
                        lease.mark_owned()
                    },
                )?;
                cache_leases.push(lease);
            }
        }
        remaining()?;
        crate::bootstrap::probe_components_bounded(&settings, &remaining)?;
        remaining()?;
        Ok(Self {
            selection: selection.clone(),
            schema: Arc::new(schema),
            settings,
            datasets,
            targets,
            _cache_leases: cache_leases,
        })
    }

    pub fn admit(&self, plan: &Value) -> Result<()> {
        uenv_common::validation::validate_execution_plan(plan, &self.schema)?;
        if uenv_common::preparation::selection(plan)?.as_ref() != Some(&self.selection) {
            return Err(ControlError::new("PREPARATION_SELECTION_MISMATCH"));
        }
        let mut sample = json!({"task":plan["task"]});
        if let Some(private) = plan.get("private_data") {
            sample["private_data"] = private.clone();
        }
        if self.datasets.validate_sample(
            &sample,
            &plan["dataset_package"],
            plan.get("runtime"),
            plan["scoring"]["enabled"] == true,
        )? != plan["resolved_dataset"]
        {
            return Err(ControlError::new("DATASET_RELEASE_DIGEST_MISMATCH"));
        }
        Ok(())
    }

    pub fn verify(&self, stop: &AtomicBool) -> Result<()> {
        verified_packages(
            &self.settings.platform_rootfs,
            &self.settings.component_packages,
        )?;
        for target in &self.targets {
            if stop.load(Ordering::SeqCst) {
                return Err(ControlError::new("PREPARATION_CANCELLED"));
            }
            let engine = super::runtime_resources::engine(
                &self.settings,
                &json!({"backend":{"implementation":self.selection["backend"]}}),
            )?;
            uenv_runtime::images::verify(
                &engine,
                &target.image,
                target.registry_image.as_deref(),
                1000,
            )?;
        }
        Ok(())
    }
}
