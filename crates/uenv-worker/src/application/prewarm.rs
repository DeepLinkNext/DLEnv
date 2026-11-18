//! Node preparation queue and immutable snapshot cache. No execution slots are consumed.
use super::{managed_executor::RuntimeSettings, preparation_snapshot::PreparedSnapshot};
use serde::Deserialize;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
};
use uenv_common::catalog_loader::{DatasetCatalogCache, HubSource, InstalledCatalog};
use uenv_contracts::{ControlError, Result};

#[derive(Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct PreparationSettings {
    pub concurrency: usize,
    pub min_free_bytes: u64,
    pub reserve_bytes_per_preparation: u64,
    pub image_timeout_ms: u64,
    pub total_timeout_ms: u64,
    pub max_cached_snapshots: usize,
    pub max_package_bytes: u64,
    pub max_cached_images: usize,
    pub cache_retention_ms: u64,
}
impl Default for PreparationSettings {
    fn default() -> Self {
        Self {
            concurrency: 4,
            min_free_bytes: 1_073_741_824,
            reserve_bytes_per_preparation: 268_435_456,
            image_timeout_ms: 600_000,
            total_timeout_ms: 21_600_000,
            max_cached_snapshots: 128,
            max_package_bytes: 21_474_836_480,
            max_cached_images: 64,
            cache_retention_ms: 604_800_000,
        }
    }
}

pub struct PrewarmManager {
    settings: RuntimeSettings,
    hub: Option<HubSource>,
    backend: InstalledCatalog,
    snapshots: Mutex<BTreeMap<String, Arc<PreparedSnapshot>>>,
    dataset_catalogs: DatasetCatalogCache,
    native_bindings: Mutex<BTreeMap<String, Value>>,
    cache: Arc<super::preparation_cache::PreparationCache>,
    last_used: Mutex<BTreeMap<String, u64>>,
    invalidated: Mutex<Vec<String>>,
    ready: AtomicBool,
    pub slots: Arc<tokio::sync::Semaphore>,
}
impl PrewarmManager {
    pub fn new(
        settings: RuntimeSettings,
        hub: Option<HubSource>,
        backend: InstalledCatalog,
        database: &std::path::Path,
    ) -> Result<Self> {
        let limits = &settings.preparation;
        if !(1..=32).contains(&limits.concurrency)
            || limits.reserve_bytes_per_preparation == 0
            || limits.image_timeout_ms == 0
            || limits.total_timeout_ms == 0
            || limits.max_cached_snapshots == 0
            || limits.max_package_bytes == 0
            || limits.max_cached_images == 0
            || limits.cache_retention_ms == 0
        {
            return Err(ControlError::new("INVALID_PREPARATION_LIMITS"));
        }
        Ok(Self {
            cache: super::preparation_cache::PreparationCache::open(database)?,
            last_used: Mutex::new(BTreeMap::new()),
            invalidated: Mutex::new(Vec::new()),
            slots: Arc::new(tokio::sync::Semaphore::new(limits.concurrency)),
            settings,
            hub,
            backend,
            snapshots: Mutex::new(BTreeMap::new()),
            dataset_catalogs: DatasetCatalogCache::default(),
            native_bindings: Mutex::new(BTreeMap::new()),
            ready: AtomicBool::new(false),
        })
    }
    /// Existing coordination tests supply metadata fixtures and never execute roles.
    #[cfg(feature = "test-support")]
    pub fn seed_fixture(
        &self,
        plan: &Value,
        schema: Arc<uenv_contracts::ContractSchema>,
        datasets: uenv_common::dataset_catalog::DatasetCatalog,
    ) -> Result<()> {
        let selection = uenv_common::preparation::selection(plan)?.unwrap();
        let key = uenv_common::preparation::key(&selection)?;
        self.snapshots.lock().unwrap().insert(
            key,
            Arc::new(PreparedSnapshot {
                selection,
                schema,
                datasets: Arc::new(datasets),
                settings: self.settings.clone(),
                targets: vec![],
                _cache_leases: vec![],
            }),
        );
        Ok(())
    }
    pub fn restore_native_bindings(&self, selections: &[Value]) -> Result<()> {
        let mut bindings = self
            .native_bindings
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        for selection in selections {
            if selection.get("native_binding").is_none() {
                continue;
            }
            let dataset = selection
                .get("dataset")
                .ok_or_else(|| ControlError::new("NATIVE_BINDING_DATASET_REQUIRED"))?;
            for profile in selection["native_binding"]["profiles"].as_array().unwrap() {
                if !self
                    .settings
                    .process_profiles
                    .contains_key(profile.as_str().unwrap())
                {
                    return Err(ControlError::new("PROCESS_PROFILE_NOT_INSTALLED"));
                }
            }
            bindings.insert(uenv_contracts::digest(dataset)?, selection.clone());
        }
        Ok(())
    }
    fn selected_settings(&self, selection: &Value) -> Result<RuntimeSettings> {
        let mut settings = self.settings.clone();
        if let Some(dataset) = selection.get("dataset") {
            let bindings = self
                .native_bindings
                .lock()
                .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
            let binding = if selection.get("native_binding").is_some() {
                Some(selection)
            } else {
                bindings.get(&uenv_contracts::digest(dataset)?)
            };
            if let Some(binding) = binding {
                let data = &dataset["dataset"];
                settings.dataset_selections.retain(|entry| {
                    entry.id != data["id"]
                        || entry.revision != data["revision"]
                        || entry.split != data["split"]
                        || entry.subset != data["subset"]
                });
                let mut entry = data.clone();
                entry["process_profiles"] = binding["native_binding"]["profiles"].clone();
                settings.dataset_selections.push(
                    serde_json::from_value(entry)
                        .map_err(|_| ControlError::new("INVALID_NATIVE_BINDING"))?,
                );
            }
        }
        Ok(settings)
    }
    fn touch(&self, key: &str) {
        use uenv_common::ports::{Clock, SystemClock};
        self.last_used
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(key.to_owned(), SystemClock.unix_time_ms());
    }
    fn evict(&self, key: &str) {
        self.snapshots
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(key);
        self.last_used
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(key);
        self.invalidated
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push(key.to_owned());
    }
    pub fn flush_invalidations(&self, mut persist: impl FnMut(&str) -> Result<()>) -> Result<()> {
        let mut pending = self.invalidated.lock().unwrap_or_else(|e| e.into_inner());
        while let Some(key) = pending.last() {
            persist(key)?;
            pending.pop();
        }
        Ok(())
    }
    pub fn maintain_cache(&self) -> Result<()> {
        use uenv_common::ports::{Clock, SystemClock};
        let now = SystemClock.unix_time_ms();
        let mut entries = self
            .last_used
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .iter()
            .map(|(k, v)| (k.clone(), *v))
            .collect::<Vec<_>>();
        entries.sort_by_key(|(_, time)| *time);
        for (key, last) in &entries {
            let count = self
                .snapshots
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .len();
            if count < self.settings.preparation.max_cached_snapshots
                && now.saturating_sub(*last) < self.settings.preparation.cache_retention_ms
                && self
                    .cache
                    .has_space(&self.settings, &self.settings.platform_rootfs)?
            {
                break;
            }
            self.evict(key);
        }
        loop {
            match self.cache.collect(&self.settings) {
                Err(error) if error.code == "PREPARATION_CACHE_FULL" => {
                    let oldest = self
                        .last_used
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .iter()
                        .min_by_key(|(_, v)| *v)
                        .map(|(k, _)| k.clone());
                    if let Some(key) = oldest {
                        self.evict(&key);
                    } else {
                        return Err(error);
                    }
                }
                outcome => return outcome,
            }
        }
    }
    pub fn queue_capacity(&self) -> usize {
        self.settings.preparation.concurrency * 2
    }
    pub fn is_ready(&self) -> bool {
        self.ready.load(Ordering::SeqCst)
    }
    /// Platform readiness is independent of whether any particular image is cached.
    pub fn prepare(&self, stop: &AtomicBool) -> Result<()> {
        self.verify(stop)?;
        let mut platform = self.settings.clone();
        platform.component_packages.clear();
        let result = if platform.process_profiles.is_empty()
            && platform.docker.is_none()
            && platform.podman.is_none()
        {
            Ok(()) // A remote-instance-only node has no local execution platform.
        } else {
            crate::bootstrap::probe_platform(&platform)
        };
        self.ready.store(result.is_ok(), Ordering::SeqCst);
        result
    }
    pub fn verify(&self, stop: &AtomicBool) -> Result<()> {
        let result = (|| {
            if stop.load(Ordering::SeqCst) {
                return Err(ControlError::new("PREPARATION_CANCELLED"));
            }
            let mut platform = self.settings.clone();
            platform.component_packages.clear();
            crate::bootstrap::verify_platform(&platform)
        })();
        self.ready.store(result.is_ok(), Ordering::SeqCst);
        result
    }
    pub fn advisory_keys(&self) -> Vec<Value> {
        if !self.is_ready() {
            return vec![];
        }
        self.snapshots
            .lock()
            .map(|items| items.keys().take(512).cloned().map(Value::String).collect())
            .unwrap_or_default()
    }
    pub fn prepare_selection(
        &self,
        selection: &Value,
        deadline: impl Fn() -> u64,
        stop: &AtomicBool,
    ) -> Result<Arc<PreparedSnapshot>> {
        use uenv_common::ports::{Clock, SystemClock};
        let started = std::time::Instant::now();
        let remaining = || {
            if stop.load(Ordering::SeqCst) {
                return Err(ControlError::new("PREPARATION_CANCELLED"));
            }
            let ms = deadline().saturating_sub(SystemClock.unix_time_ms()).min(
                self.settings
                    .preparation
                    .total_timeout_ms
                    .saturating_sub(started.elapsed().as_millis() as u64),
            );
            if ms == 0 {
                return Err(ControlError::new("PREPARATION_TIMEOUT"));
            }
            Ok(ms)
        };
        remaining()?;
        let key = uenv_common::preparation::key(selection)?;
        let cached = self
            .snapshots
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .get(&key)
            .cloned();
        if let Some(snapshot) = cached {
            if snapshot.verify(stop).is_ok() {
                self.touch(&key);
                return Ok(snapshot);
            }
            self.evict(&key);
        }
        self.maintain_cache()?;
        let snapshot = Arc::new(PreparedSnapshot::load(
            &self.selected_settings(selection)?,
            self.hub.as_ref(),
            &self.backend,
            selection,
            &self.cache,
            &self.dataset_catalogs,
            remaining,
        )?);
        if selection.get("native_binding").is_some() {
            self.restore_native_bindings(std::slice::from_ref(selection))?;
            // Existing attempts retain their Arc; new admission obtains this binding.
            let stale = self
                .snapshots
                .lock()
                .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
                .iter()
                .filter(|(_, cached)| cached.selection.get("dataset") == selection.get("dataset"))
                .map(|(key, _)| key.clone())
                .collect::<Vec<_>>();
            for key in stale {
                self.evict(&key);
            }
        }
        self.maintain_cache()?;
        self.touch(&key);
        self.snapshots
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .insert(key, snapshot.clone());
        Ok(snapshot)
    }
    pub fn startup_selections(
        &self,
        components: &uenv_common::catalog_loader::ComponentSelection,
        stop: &AtomicBool,
    ) -> Result<Vec<Value>> {
        let started = std::time::Instant::now();
        let remaining = || {
            if stop.load(Ordering::SeqCst) {
                return Err(ControlError::new("PREPARATION_CANCELLED"));
            }
            self.settings
                .preparation
                .total_timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|ms| *ms > 0)
                .ok_or_else(|| ControlError::new("PREPARATION_TIMEOUT"))
        };
        let value = uenv_common::catalog_loader::metadata_request_bounded(
            &self.settings.python,
            &serde_json::json!({"operation":"warmup","components":components,"rootfs":self.settings.platform_rootfs,"backend":self.backend,"hub":self.hub}),
            &remaining,
        )?;
        serde_json::from_value(value).map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))
    }
    /// Arc pins the selected content for admission, execution and cleanup.
    pub fn admit(&self, plan: &Value) -> Result<Option<Arc<PreparedSnapshot>>> {
        if !self.is_ready() {
            return Err(ControlError::new("WORKER_NOT_PREPARED"));
        }
        let Some(selection) = uenv_common::preparation::selection(plan)? else {
            return Ok(None);
        };
        let key = uenv_common::preparation::key(&selection)?;
        let snapshot = self
            .snapshots
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .get(&key)
            .cloned()
            .ok_or_else(|| ControlError::new("RESOURCES_NOT_PREPARED"))?;
        if let Err(error) = snapshot.verify(&AtomicBool::new(false)) {
            // Keep the admission gate and invalidation report unchanged, but
            // retain the fixed error code that caused verification to fail.
            eprintln!("Preparation snapshot validation failed: {}", error.code);
            self.evict(&key);
            return Err(ControlError::new("RESOURCES_NOT_PREPARED"));
        }
        snapshot.admit(plan)?;
        self.touch(&key);
        Ok(Some(snapshot))
    }
}
