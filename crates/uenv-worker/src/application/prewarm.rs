//! Owns preparation targets and admission readiness, never Episode execution.
use super::managed_executor::RuntimeSettings;
use super::package_installation::VerifiedPackage;
use super::runtime_resources::{engine, preparation_key};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::{
    Mutex,
    atomic::{AtomicBool, AtomicUsize, Ordering},
};
use std::time::{Duration, Instant};
use uenv_common::dataset_catalog::DatasetCatalog;
use uenv_contracts::{ControlError, Result};
use uenv_runtime::images::PreparedImage;

#[derive(Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct PreparationSettings {
    pub mode: PreparationMode,
    pub concurrency: usize,
    pub image_timeout_ms: u64,
    pub total_timeout_ms: u64,
}

#[derive(Clone, Copy, Default, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PreparationMode {
    #[default]
    Eager,
    OnDemand,
}

// Locality is advisory. Bound cache probes independently of catalog size.
const ON_DEMAND_LOCALITY_LIMIT: usize = 32;

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    #[test]
    fn mixed_worker_prepares_container_samples_and_keeps_native_data_imageless() {
        let root = tempfile::tempdir().unwrap();
        let executable = root.path().join("engine");
        std::fs::write(&executable, "#!/bin/sh\necho linux/amd64\n").unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        let mut settings: RuntimeSettings = serde_json::from_value(json!({
            "python":"/unused", "role_python":"/unused", "platform_rootfs":root.path(),
            "session_directory":root.path(), "default_process_profile":"native",
            "process_profiles":{"native":{"rootfs":root.path(),"bubblewrap":executable,"cgroup_parent":root.path()}},
            "podman":{"executable":executable,"bubblewrap":executable,"cgroup_parent":root.path()}
        })).unwrap();
        let native: uenv_common::dataset_catalog::DatasetRelease =
            serde_json::from_str(include_str!(
                "../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
            ))
            .unwrap();
        let mut selection = native.manifest["dataset"].clone();
        selection["process_profiles"] = json!(["native"]);
        settings
            .dataset_selections
            .push(serde_json::from_value(selection).unwrap());
        let mut container = native.clone();
        container.manifest["dataset"]["id"] = json!("container-data");
        container.execution_index["samples"][0]["runtime"] =
            json!({"image":format!("repo/task@sha256:{:064x}",1)});
        container.manifest["execution_index"]["digest"] =
            json!(uenv_contracts::digest(&container.execution_index).unwrap());
        container.manifest["execution_index"]["size_bytes"] = json!(
            uenv_contracts::canonical_bytes(&container.execution_index)
                .unwrap()
                .len()
        );
        let package = VerifiedPackage {
            location: super::super::package_installation::InstalledPackage {
                component: native.manifest["dataset_package"].clone(),
                directory: "/unused".into(),
                native_profiles: std::collections::BTreeSet::from(["native".into()]),
            },
            manifest: json!({"provided_tools":[]}),
            tools: vec![],
            schemas: vec![],
        };
        let mut datasets = DatasetCatalog::default();
        datasets
            .insert(native, &uenv_contracts::ContractSchema::bundled())
            .unwrap();
        datasets
            .insert(container, &uenv_contracts::ContractSchema::bundled())
            .unwrap();
        let backends = ["backends/process".into(), "backends/podman".into()];
        let manager = PrewarmManager::new(
            settings.clone(),
            &datasets,
            std::slice::from_ref(&package),
            &backends,
        )
        .unwrap();
        assert_eq!(manager.targets.len(), 1);
        manager.prepare(&AtomicBool::new(false)).unwrap();
        assert!(manager.is_ready());
        settings.dataset_selections.clear();
        assert_eq!(
            PrewarmManager::new(settings, &datasets, &[package], &backends)
                .err()
                .unwrap()
                .code,
            "DATASET_SAMPLE_IMAGE_REQUIRED"
        );
    }

    #[test]
    fn all_images_are_prepared_without_512_truncation_and_eviction_withdraws_readiness() {
        let root = tempfile::tempdir().unwrap();
        let script = root.path().join("engine");
        let missing = root.path().join("missing");
        std::fs::write(&script,format!("#!/bin/sh\ncase \"$2\" in\ninspect) test ! -f '{}' || exit 1; echo linux/amd64;;\npull) exit 1;;\nesac\n",missing.display())).unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        let settings:RuntimeSettings=serde_json::from_value(json!({
            "python":"/unused","role_python":"/unused","platform_rootfs":root.path(),"session_directory":root.path(),
            "process_profiles":{},"podman":{"executable":script,"bubblewrap":"/unused","cgroup_parent":root.path()},
            "preparation":{"image_timeout_ms":200,"concurrency":4},
            "prepared_images":[{"backend_id":"backends/podman","image":format!("repo/image@sha256:{:064x}",0)}]
        })).unwrap();
        let failing_settings = settings.clone();
        let mut release: uenv_common::dataset_catalog::DatasetRelease =
            serde_json::from_str(include_str!(
                "../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
            ))
            .unwrap();
        release.execution_index = json!({"samples":(0..514).map(|i|json!({
            "sample_id":format!("sample-{i}"), "task_digest":format!("sha256:{i:064x}"),
            "runtime":{"image":format!("repo/image@sha256:{i:064x}")}
        })).collect::<Vec<_>>()});
        release.manifest["execution_index"]["digest"] =
            json!(uenv_contracts::digest(&release.execution_index).unwrap());
        release.manifest["execution_index"]["size_bytes"] = json!(
            uenv_contracts::canonical_bytes(&release.execution_index)
                .unwrap()
                .len()
        );
        let package = VerifiedPackage {
            location: super::super::package_installation::InstalledPackage {
                component: release.manifest["dataset_package"].clone(),
                directory: "/unused".into(),
                native_profiles: Default::default(),
            },
            manifest: json!({"provided_tools":[]}),
            tools: vec![],
            schemas: vec![],
        };
        let mut datasets = DatasetCatalog::default();
        datasets
            .insert(release, &uenv_contracts::ContractSchema::bundled())
            .unwrap();
        let manager =
            PrewarmManager::new(settings, &datasets, &[package], &["backends/podman".into()])
                .unwrap();
        assert!(!manager.is_ready());
        let stop = AtomicBool::new(false);
        manager.prepare(&stop).unwrap();
        assert_eq!(manager.completed.load(Ordering::SeqCst), 514);
        assert!(manager.is_ready());
        std::fs::write(&missing, b"").unwrap();
        assert!(manager.verify(&stop).is_err());
        assert!(!manager.is_ready());
        let failing = PrewarmManager::new(
            failing_settings,
            &DatasetCatalog::default(),
            &[],
            &["backends/podman".into()],
        )
        .unwrap();
        assert!(failing.prepare(&stop).is_err());
        assert!(!failing.is_ready());
        stop.store(true, Ordering::SeqCst);
        assert!(manager.prepare(&stop).is_err());
        assert!(!manager.is_ready());
    }

    fn on_demand_inputs(
        root: &std::path::Path,
        count: usize,
    ) -> (
        RuntimeSettings,
        DatasetCatalog,
        Vec<VerifiedPackage>,
        Vec<String>,
    ) {
        let script = root.join("engine");
        std::fs::write(
            &script,
            format!(
                r#"#!/bin/sh
if [ "$1" = "--host" ]; then shift 2; fi
printf '%s\n' "$*" >> '{root}/calls'
case "$1 $2" in
  "info "*) test ! -f '{root}/unavailable' || exit 1; echo cgroupfs ;;
  "image ls") test ! -f '{root}/cached' || cat '{root}/aliases' ;;
  "image inspect")
    test -f '{root}/cached' || exit 1
    for arg do last="$arg"; done
    grep -Fx -- "$last" '{root}/aliases' >/dev/null || exit 1
    cat '{root}/platform' ;;
  "image pull") touch '{root}/cached' ;;
  *) exit 1 ;;
esac
"#,
                root = root.display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        std::fs::write(root.join("platform"), "linux/amd64\n").unwrap();
        std::fs::write(
            root.join("aliases"),
            (0..count)
                .map(|i| format!("registry/image@sha256:{i:064x}\n"))
                .collect::<String>(),
        )
        .unwrap();
        let settings: RuntimeSettings = serde_json::from_value(json!({
            "python":"/unused", "role_python":"/unused", "platform_rootfs":root,
            "session_directory":root, "process_profiles":{},
            "docker":{"executable":script,"socket":root.join("socket"),
                      "bubblewrap":"/unused","cgroup_parent":root},
            "preparation":{"mode":"on_demand"},
            "prepared_images":(0..count).map(|i|json!({
                "backend_id":"backends/docker", "image":format!("repo/image@sha256:{i:064x}"),
                "registry_image":format!("registry/image@sha256:{i:064x}")
            })).collect::<Vec<_>>()
        }))
        .unwrap();
        let mut release: uenv_common::dataset_catalog::DatasetRelease =
            serde_json::from_str(include_str!(
                "../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
            ))
            .unwrap();
        release.execution_index = json!({"samples":(0..count).map(|i|json!({
            "sample_id":format!("sample-{i}"), "task_digest":format!("sha256:{i:064x}"),
            "runtime":{"image":format!("repo/image@sha256:{i:064x}")}
        })).collect::<Vec<_>>()});
        release.manifest["execution_index"]["digest"] =
            json!(uenv_contracts::digest(&release.execution_index).unwrap());
        release.manifest["execution_index"]["size_bytes"] = json!(
            uenv_contracts::canonical_bytes(&release.execution_index)
                .unwrap()
                .len()
        );
        let package = VerifiedPackage {
            location: super::super::package_installation::InstalledPackage {
                component: release.manifest["dataset_package"].clone(),
                directory: "/unused".into(),
                native_profiles: Default::default(),
            },
            manifest: json!({"provided_tools":[]}),
            tools: vec![],
            schemas: vec![],
        };
        let mut datasets = DatasetCatalog::default();
        datasets
            .insert(release, &uenv_contracts::ContractSchema::bundled())
            .unwrap();
        (
            settings,
            datasets,
            vec![package],
            vec!["backends/docker".into()],
        )
    }
    fn on_demand_manager(root: &std::path::Path, count: usize) -> PrewarmManager {
        let (settings, datasets, packages, backends) = on_demand_inputs(root, count);
        PrewarmManager::new(settings, &datasets, &packages, &backends).unwrap()
    }
    fn calls(root: &std::path::Path) -> String {
        std::fs::read_to_string(root.join("calls")).unwrap_or_default()
    }

    #[test]
    fn preparation_mode_defaults_to_eager_and_rejects_unknown_modes() {
        let default: PreparationSettings = serde_json::from_value(json!({})).unwrap();
        assert!(default.mode == PreparationMode::Eager);
        assert!(serde_json::from_value::<PreparationSettings>(json!({"mode":"skip"})).is_err());
    }

    #[test]
    fn on_demand_cold_full_catalog_does_not_pull_or_inspect_each_image() {
        let root = tempfile::tempdir().unwrap();
        let manager = on_demand_manager(root.path(), 642);
        let stop = AtomicBool::new(false);
        assert_eq!(manager.targets.len(), 642);
        manager.prepare(&stop).unwrap();
        manager.verify(&stop).unwrap();
        assert!(manager.is_ready());
        assert!(manager.advisory_keys().is_empty());
        assert!(!calls(root.path()).contains("image pull"));
        assert!(!calls(root.path()).contains("image inspect"));
        assert_eq!(
            calls(root.path())
                .lines()
                .filter(|l| l.starts_with("info "))
                .count(),
            2
        );
        assert_eq!(
            calls(root.path())
                .lines()
                .filter(|l| l.starts_with("image ls "))
                .count(),
            2
        );
    }

    #[test]
    fn on_demand_locality_is_verified_bounded_and_eviction_is_only_a_cache_miss() {
        let root = tempfile::tempdir().unwrap();
        let manager = on_demand_manager(root.path(), 642);
        std::fs::write(root.path().join("cached"), b"").unwrap();
        let stop = AtomicBool::new(false);
        manager.prepare(&stop).unwrap();
        assert_eq!(manager.advisory_keys().len(), ON_DEMAND_LOCALITY_LIMIT);
        assert_eq!(
            calls(root.path())
                .lines()
                .filter(|l| l.starts_with("image inspect "))
                .count(),
            ON_DEMAND_LOCALITY_LIMIT
        );
        assert!(!calls(root.path()).contains("image pull"));
        std::fs::remove_file(root.path().join("cached")).unwrap();
        manager.verify(&stop).unwrap();
        assert!(manager.is_ready());
        assert!(manager.advisory_keys().is_empty());
        assert_eq!(
            calls(root.path())
                .lines()
                .filter(|l| l.starts_with("image inspect "))
                .count(),
            ON_DEMAND_LOCALITY_LIMIT
        );
    }

    #[test]
    fn on_demand_attempt_preparation_uses_the_existing_pinned_image_owner() {
        let root = tempfile::tempdir().unwrap();
        let manager = on_demand_manager(root.path(), 1);
        let stop = AtomicBool::new(false);
        manager.prepare(&stop).unwrap();
        let target = &manager.targets[0];
        let engine = engine(
            &manager.settings,
            &json!({"backend":{"implementation":{"id":"backends/docker"}}}),
        )
        .unwrap();
        for _ in 0..2 {
            assert_eq!(
                uenv_runtime::images::prepare(
                    &engine,
                    &target.image,
                    target.registry_image.as_deref(),
                    || Ok(1000)
                )
                .unwrap(),
                target.registry_image.as_ref().unwrap().as_str()
            );
        }
        manager.verify(&stop).unwrap();
        assert_eq!(
            calls(root.path())
                .lines()
                .filter(|l| l.starts_with("image pull "))
                .count(),
            1
        );
        assert_eq!(
            manager.advisory_keys(),
            vec![Value::String(
                preparation_key("backends/docker", &json!({"image":target.image})).unwrap()
            )]
        );
    }

    #[test]
    fn on_demand_bad_profile_or_engine_withdraws_admission_and_hints() {
        let root = tempfile::tempdir().unwrap();
        let mut manager = on_demand_manager(root.path(), 1);
        let stop = AtomicBool::new(false);
        std::fs::write(root.path().join("cached"), b"").unwrap();
        manager.prepare(&stop).unwrap();
        assert!(!manager.advisory_keys().is_empty());
        std::fs::write(root.path().join("unavailable"), b"").unwrap();
        assert!(manager.verify(&stop).is_err());
        assert!(!manager.is_ready());
        assert!(manager.advisory_keys().is_empty());
        std::fs::remove_file(root.path().join("unavailable")).unwrap();
        manager.verify(&stop).unwrap();
        manager.settings.process_profiles.insert("bad".into(),serde_json::from_value(json!({
            "rootfs":root.path().join("absent"),"bubblewrap":root.path().join("engine"),"cgroup_parent":root.path()
        })).unwrap());
        assert_eq!(
            manager.verify(&stop).unwrap_err().code,
            "PROCESS_PROFILE_NOT_INSTALLED"
        );
        assert!(!manager.is_ready());
        assert!(manager.advisory_keys().is_empty());
    }

    #[test]
    fn on_demand_rejects_unpinned_or_mismatched_registry_mappings_before_engine_io() {
        for image in [
            "repo/image:latest".to_owned(),
            format!("repo/image@sha256:{:064x}", 1),
        ] {
            let root = tempfile::tempdir().unwrap();
            let (mut settings, datasets, packages, backends) = on_demand_inputs(root.path(), 1);
            settings.prepared_images[0].registry_image = Some(image);
            assert!(PrewarmManager::new(settings, &datasets, &packages, &backends).is_err());
            assert!(calls(root.path()).is_empty());
        }
    }

    #[test]
    fn on_demand_does_not_advertise_an_unverified_platform() {
        let root = tempfile::tempdir().unwrap();
        let manager = on_demand_manager(root.path(), 1);
        std::fs::write(root.path().join("cached"), b"").unwrap();
        std::fs::write(root.path().join("platform"), "windows/amd64\n").unwrap();
        manager.prepare(&AtomicBool::new(false)).unwrap();
        assert!(manager.is_ready());
        assert!(manager.advisory_keys().is_empty());
    }

    #[test]
    fn on_demand_cancelled_checks_never_run_the_engine() {
        let root = tempfile::tempdir().unwrap();
        let manager = on_demand_manager(root.path(), 1);
        let stop = AtomicBool::new(true);
        assert_eq!(
            manager.prepare(&stop).unwrap_err().code,
            "IMAGE_PREPARATION_CANCELLED"
        );
        assert!(!manager.is_ready());
        assert!(calls(root.path()).is_empty());
        assert!(manager.verify(&stop).is_err());
        assert!(calls(root.path()).is_empty());
    }
}
impl Default for PreparationSettings {
    fn default() -> Self {
        Self {
            mode: PreparationMode::Eager,
            concurrency: 4,
            image_timeout_ms: 600_000,
            total_timeout_ms: 21_600_000,
        }
    }
}
pub struct PrewarmManager {
    settings: RuntimeSettings,
    datasets: DatasetCatalog,
    targets: Vec<PreparedImage>,
    container_backends: Vec<String>,
    cached_keys: Mutex<Vec<Value>>,
    ready: AtomicBool,
    completed: AtomicUsize,
}
impl PrewarmManager {
    pub fn new(
        settings: RuntimeSettings,
        datasets: &DatasetCatalog,
        packages: &[VerifiedPackage],
        backends: &[String],
    ) -> Result<Self> {
        let limits = &settings.preparation;
        if !(1..=32).contains(&limits.concurrency)
            || limits.image_timeout_ms == 0
            || limits.total_timeout_ms == 0
        {
            return Err(ControlError::new("INVALID_PREPARATION_LIMITS"));
        }
        let mut targets = BTreeMap::new();
        for entry in &settings.prepared_images {
            let key = (entry.backend_id.clone(), entry.image.clone());
            if targets.insert(key, entry.clone()).is_some() {
                return Err(ControlError::new("DUPLICATE_PREPARED_IMAGE"));
            }
        }
        let mut require = |backend: &str, image: &str| {
            targets
                .entry((backend.to_owned(), image.to_owned()))
                .or_insert_with(|| PreparedImage {
                    backend_id: backend.to_owned(),
                    image: image.to_owned(),
                    registry_image: None,
                });
        };
        for release in datasets.releases() {
            let package = packages
                .iter()
                .find(|p| p.location.component == release.manifest["dataset_package"])
                .ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?;
            let dataset = &release.manifest["dataset"];
            let native = backends.iter().any(|id| id == "backends/process")
                && settings
                    .selected_dataset(dataset)
                    .is_some_and(|entry| !entry.process_profiles.is_empty());
            if native {
                let (id, _) = settings.dataset_process(dataset)?;
                if !package.location.native_profiles.contains(id) {
                    return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
                }
            }
            let containers = backends
                .iter()
                .filter(|id| id.as_str() != "backends/process")
                .collect::<Vec<_>>();
            for entry in release.execution_index["samples"].as_array().unwrap() {
                let runtime = entry
                    .get("runtime")
                    .or_else(|| package.manifest.get("runtime"));
                if let Some(image) = runtime.and_then(|r| r["image"].as_str()) {
                    if containers.is_empty() && !native {
                        return Err(ControlError::new("CONTAINER_RUNTIME_NOT_INSTALLED"));
                    }
                    for backend in &containers {
                        require(backend, image);
                    }
                } else if !native {
                    return Err(ControlError::new("DATASET_SAMPLE_IMAGE_REQUIRED"));
                }
            }
        }
        for package in packages {
            for tool in package.manifest["provided_tools"]
                .as_array()
                .into_iter()
                .flatten()
            {
                if let Some(image) = tool.pointer("/companion/image").and_then(Value::as_str) {
                    for backend in backends
                        .iter()
                        .filter(|id| id.as_str() != "backends/process")
                    {
                        require(backend, image);
                    }
                }
            }
        }
        let this = Self {
            settings,
            datasets: datasets.clone(),
            targets: targets.into_values().collect(),
            container_backends: backends
                .iter()
                .filter(|id| id.as_str() != "backends/process")
                .cloned()
                .collect::<std::collections::BTreeSet<_>>()
                .into_iter()
                .collect(),
            cached_keys: Mutex::new(Vec::new()),
            ready: AtomicBool::new(false),
            completed: AtomicUsize::new(0),
        };
        for target in &this.targets {
            uenv_runtime::images::execution_image(&target.image, target.registry_image.as_deref())?;
            engine(
                &this.settings,
                &json!({"backend":{"implementation":{"id":target.backend_id}}}),
            )?;
        }
        this.check_profiles()?;
        Ok(this)
    }
    fn check_profiles(&self) -> Result<()> {
        for profile in self.settings.process_profiles.values() {
            if !profile.rootfs.is_dir()
                || !profile.bubblewrap.is_file()
                || !profile.cgroup_parent.is_dir()
            {
                return Err(ControlError::new("PROCESS_PROFILE_NOT_INSTALLED"));
            }
        }
        Ok(())
    }
    pub fn is_ready(&self) -> bool {
        self.ready.load(Ordering::SeqCst)
    }
    pub fn admit(&self, plan: &Value) -> Result<()> {
        if !self.is_ready() {
            return Err(ControlError::new("WORKER_NOT_PREPARED"));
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
    pub fn advisory_keys(&self) -> Vec<Value> {
        if !self.is_ready() {
            return vec![];
        }
        if self.settings.preparation.mode == PreparationMode::OnDemand {
            return self
                .cached_keys
                .lock()
                .map(|keys| keys.clone())
                .unwrap_or_default();
        }
        self.targets
            .iter()
            .take(512)
            .filter_map(|t| {
                preparation_key(&t.backend_id, &json!({"image":t.image}))
                    .ok()
                    .map(Value::String)
            })
            .collect()
    }
    pub fn prepare(&self, stop: &AtomicBool) -> Result<()> {
        self.ready.store(false, Ordering::SeqCst);
        if self.settings.preparation.mode == PreparationMode::OnDemand {
            return self.verify_on_demand(stop);
        }
        self.check_profiles()?;
        self.completed.store(0, Ordering::SeqCst);
        let started = Instant::now();
        let next = AtomicUsize::new(0);
        let errors = Mutex::new(Vec::new());
        std::thread::scope(|scope| {
            for _ in 0..self.settings.preparation.concurrency {
                scope.spawn(|| {
                    loop {
                        let n = next.fetch_add(1, Ordering::SeqCst);
                        if n >= self.targets.len() || stop.load(Ordering::SeqCst) {
                            break;
                        }
                        let target = &self.targets[n];
                        let outcome = (|| {
                            let engine = engine(
                                &self.settings,
                                &json!({"backend":{"implementation":{"id":target.backend_id}}}),
                            )?;
                            let item_started = Instant::now();
                            let remaining = || {
                                if stop.load(Ordering::SeqCst) {
                                    return Err(ControlError::new("IMAGE_PREPARATION_CANCELLED"));
                                }
                                let total = self
                                    .settings
                                    .preparation
                                    .total_timeout_ms
                                    .saturating_sub(started.elapsed().as_millis() as u64);
                                let item = self
                                    .settings
                                    .preparation
                                    .image_timeout_ms
                                    .saturating_sub(item_started.elapsed().as_millis() as u64);
                                if total.min(item) == 0 {
                                    return Err(ControlError::new("IMAGE_PREPARATION_TIMEOUT"));
                                }
                                Ok(total.min(item))
                            };
                            for attempt in 0..3 {
                                match uenv_runtime::images::prepare(
                                    &engine,
                                    &target.image,
                                    target.registry_image.as_deref(),
                                    remaining,
                                ) {
                                    Err(e)
                                        if e.code == "IMAGE_PREPARATION_FAILED" && attempt < 2 =>
                                    {
                                        for _ in 0..(10 << attempt) {
                                            remaining()?;
                                            std::thread::sleep(Duration::from_millis(100));
                                        }
                                    }
                                    result => return result.map(|_| ()),
                                }
                            }
                            unreachable!()
                        })();
                        if let Err(e) = outcome {
                            eprintln!(
                                "Resource preparation failed: {} {} {}",
                                target.backend_id, target.image, e.code
                            );
                            errors.lock().unwrap().push(e);
                        }
                        let count = self.completed.fetch_add(1, Ordering::SeqCst) + 1;
                        eprintln!("Resource preparation {count}/{}", self.targets.len());
                    }
                });
            }
        });
        if stop.load(Ordering::SeqCst) {
            return Err(ControlError::new("IMAGE_PREPARATION_CANCELLED"));
        }
        if let Some(error) = errors.into_inner().unwrap().into_iter().next() {
            return Err(error);
        }
        self.ready.store(true, Ordering::SeqCst);
        Ok(())
    }

    /// Check installed backends, then advertise only a bounded set of exact
    /// images verified from the engine's current inventory. A cold or evicted
    /// image remains a cache miss: attempt creation owns its pinned pull.
    fn verify_on_demand(&self, stop: &AtomicBool) -> Result<()> {
        let result = (|| {
            let started = Instant::now();
            let remaining = || {
                if stop.load(Ordering::SeqCst) {
                    return Err(ControlError::new("IMAGE_PREPARATION_CANCELLED"));
                }
                self.settings
                    .preparation
                    .total_timeout_ms
                    .checked_sub(started.elapsed().as_millis() as u64)
                    .filter(|ms| *ms > 0)
                    .ok_or_else(|| ControlError::new("IMAGE_PREPARATION_TIMEOUT"))
            };
            remaining()?;
            self.check_profiles()?;
            let mut keys = Vec::new();
            let mut probed = 0;
            for backend in &self.container_backends {
                let engine = engine(
                    &self.settings,
                    &json!({"backend":{"implementation":{"id":backend}}}),
                )?;
                engine.validate_container_runtime(remaining()?.min(1000))?;
                remaining()?;
                let inventory = uenv_runtime::images::ready(&engine, backend)?;
                remaining()?;
                for target in self.targets.iter().filter(|t| &t.backend_id == backend) {
                    if probed >= ON_DEMAND_LOCALITY_LIMIT {
                        break;
                    }
                    let executable = uenv_runtime::images::execution_image(
                        &target.image,
                        target.registry_image.as_deref(),
                    )?;
                    if !inventory
                        .iter()
                        .any(|entry| entry["image"].as_str() == Some(executable))
                    {
                        continue;
                    }
                    probed += 1;
                    let timeout = remaining()?.min(1000);
                    if uenv_runtime::images::verify(
                        &engine,
                        &target.image,
                        target.registry_image.as_deref(),
                        timeout,
                    )
                    .is_ok()
                    {
                        keys.push(Value::String(preparation_key(
                            &target.backend_id,
                            &json!({"image":target.image}),
                        )?));
                    }
                }
            }
            remaining()?;
            *self
                .cached_keys
                .lock()
                .map_err(|_| ControlError::new("IMAGE_LOCK_POISONED"))? = keys;
            Ok(())
        })();
        self.ready.store(result.is_ok(), Ordering::SeqCst);
        if result.is_err() {
            if let Ok(mut keys) = self.cached_keys.lock() {
                keys.clear();
            }
        }
        result
    }
    /// Inspect exact target images, not the capped advisory inventory. Missing
    /// resources immediately withdraw admission; the caller schedules repair.
    pub fn verify(&self, stop: &AtomicBool) -> Result<()> {
        if self.settings.preparation.mode == PreparationMode::OnDemand {
            return self.verify_on_demand(stop);
        }
        let result = (|| {
            self.check_profiles()?;
            for target in &self.targets {
                if stop.load(Ordering::SeqCst) {
                    return Err(ControlError::new("IMAGE_PREPARATION_CANCELLED"));
                }
                let engine = engine(
                    &self.settings,
                    &json!({"backend":{"implementation":{"id":target.backend_id}}}),
                )?;
                uenv_runtime::images::verify(
                    &engine,
                    &target.image,
                    target.registry_image.as_deref(),
                    1000,
                )?;
            }
            Ok(())
        })();
        if result.is_err() {
            self.ready.store(false, Ordering::SeqCst);
        }
        result
    }
}
