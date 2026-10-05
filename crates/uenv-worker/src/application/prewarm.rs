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
    pub concurrency: usize,
    pub image_timeout_ms: u64,
    pub total_timeout_ms: u64,
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    #[test]
    fn publication_archive_fetch_is_inside_prewarm_and_recovers_after_eviction() {
        let root = tempfile::tempdir().unwrap();
        let script = root.path().join("engine");
        let ready = root.path().join("ready");
        std::fs::write(&ready, b"").unwrap();
        std::fs::write(&script, format!("#!/bin/sh\ncase \"$2\" in\ninspect) test -f '{}' || exit 1; echo linux/amd64;;\nload) touch '{}';;\nesac\n", ready.display(), ready.display())).unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        let python = root.path().join("sdk");
        let archive = root.path().join("cache/archive");
        let calls = root.path().join("calls");
        // Test the supervised Worker -> SDK protocol without a real Hub or engine.
        std::fs::write(&python, format!(r#"#!/usr/bin/python3
import json,sys,pathlib
r=json.load(sys.stdin)
assert r['operation']=='resources' and len(r['required_images'])==1
p=pathlib.Path({archive:?});p.parent.mkdir(exist_ok=True);p.write_bytes(b'archive')
with open({calls:?}, 'a') as f:f.write('fetch\n')
print('{{}}')
"#, archive=archive.to_str().unwrap(), calls=calls.to_str().unwrap())).unwrap();
        std::fs::set_permissions(&python, std::fs::Permissions::from_mode(0o700)).unwrap();
        use sha2::Digest;
        let image = format!("repo/image@sha256:{:064x}", 1);
        let mut settings: RuntimeSettings = serde_json::from_value(json!({
            "python":python,"role_python":"/unused","platform_rootfs":root.path(),"session_directory":root.path(),
            "process_profiles":{},"podman":{"executable":script,"bubblewrap":"/unused","cgroup_parent":root.path()},
            "prepared_images":[{"backend_id":"backends/podman","image":image,"archive":{
                "path":archive,"digest":format!("sha256:{:x}",sha2::Sha256::digest(b"archive")),
                "image_id":format!("sha256:{:064x}",2)}}]
        })).unwrap();
        settings.dataset_resources = Some(DatasetResources {
            components: Default::default(), hub: None, backend: Default::default(),
            cache: root.path().join("cache"), images: std::collections::BTreeSet::from([image]),
        });
        let manager = PrewarmManager::new(settings, &DatasetCatalog::default(), &[], &["backends/podman".into()]).unwrap();
        let stop = AtomicBool::new(false);
        manager.prepare(&stop).unwrap();
        assert!(manager.is_ready());
        assert!(!calls.exists());
        std::fs::remove_file(&ready).unwrap();
        assert!(manager.verify(&stop).is_err());
        assert!(!manager.is_ready());
        manager.prepare(&stop).unwrap();
        assert!(manager.is_ready());
        assert_eq!(std::fs::read_to_string(&calls).unwrap(), "fetch\n");
        std::fs::remove_file(&archive).unwrap();
        manager.prepare(&stop).unwrap();
        assert_eq!(std::fs::read_to_string(&calls).unwrap(), "fetch\n");
        std::fs::remove_file(&ready).unwrap();
        manager.prepare(&stop).unwrap();
        assert_eq!(std::fs::read_to_string(&calls).unwrap(), "fetch\nfetch\n");
    }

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
        let native: uenv_common::dataset_catalog::DatasetRelease = serde_json::from_str(
            include_str!("../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json")
        ).unwrap();
        let mut selection = native.manifest["dataset"].clone();
        selection["process_profiles"] = json!(["native"]);
        settings.dataset_selections.push(serde_json::from_value(selection).unwrap());
        let mut container = native.clone();
        container.manifest["dataset"]["id"] = json!("container-data");
        container.execution_index["samples"][0]["runtime"] = json!({"image":format!("repo/task@sha256:{:064x}",1)});
        container.manifest["execution_index"]["digest"] = json!(uenv_contracts::digest(&container.execution_index).unwrap());
        container.manifest["execution_index"]["size_bytes"] = json!(uenv_contracts::canonical_bytes(&container.execution_index).unwrap().len());
        let package = VerifiedPackage {
            location: super::super::package_installation::InstalledPackage {
                component:native.manifest["dataset_package"].clone(), directory:"/unused".into(),
                native_profiles:std::collections::BTreeSet::from(["native".into()]),
            }, manifest:json!({"provided_tools":[]}), tools:vec![],
        };
        let mut datasets = DatasetCatalog::default();
        datasets.insert(native, &uenv_contracts::ContractSchema::bundled()).unwrap();
        datasets.insert(container, &uenv_contracts::ContractSchema::bundled()).unwrap();
        let backends = ["backends/process".into(), "backends/podman".into()];
        let manager = PrewarmManager::new(settings.clone(), &datasets, std::slice::from_ref(&package), &backends).unwrap();
        assert_eq!(manager.targets.len(), 1);
        manager.prepare(&AtomicBool::new(false)).unwrap();
        assert!(manager.is_ready());
        settings.dataset_selections.clear();
        assert_eq!(PrewarmManager::new(settings, &datasets, &[package], &backends).err().unwrap().code,
            "DATASET_SAMPLE_IMAGE_REQUIRED");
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
}
impl Default for PreparationSettings {
    fn default() -> Self {
        Self {
            concurrency: 4,
            image_timeout_ms: 600_000,
            total_timeout_ms: 21_600_000,
        }
    }
}
/// Worker publication selection used only when Runtime confirms an image miss.
/// Credentials remain in the normal SDK environment, not engine arguments.
#[derive(Clone)]
pub struct DatasetResources {
    pub components: uenv_common::catalog_loader::ComponentSelection,
    pub hub: Option<uenv_common::catalog_loader::HubSource>,
    pub backend: uenv_common::catalog_loader::InstalledCatalog,
    pub cache: std::path::PathBuf,
    pub images: std::collections::BTreeSet<String>,
}
impl DatasetResources {
    fn fetch(&self, settings: &RuntimeSettings, image: &str, remaining: impl Fn() -> Result<u64>) -> Result<()> {
        let input = serde_json::to_vec(&json!({
            "operation":"resources", "components":self.components,
            "rootfs":settings.platform_rootfs, "backend":self.backend, "hub":self.hub,
            "resource_cache":self.cache, "required_images":[image],
        })).map_err(|_| ControlError::new("INVALID_METADATA_REQUEST"))?;
        let output = uenv_runtime::process::run_checked_with_input(
            std::process::Command::new(&settings.python).args(["-m", "uenv.sdk.component_registry"]),
            remaining()?, 2 * 1024 * 1024, &input, || remaining().map(|_| ()),
        )?;
        if output.exit_code != 0 {
            eprintln!("Dataset resource: {}", String::from_utf8_lossy(&output.stderr));
            return Err(ControlError::new("DATASET_RESOURCE_UNAVAILABLE"));
        }
        Ok(())
    }
}

pub struct PrewarmManager {
    settings: RuntimeSettings,
    datasets: DatasetCatalog,
    targets: Vec<PreparedImage>,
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
                    archive: None,
                });
        };
        for release in datasets.releases() {
            let package = packages
                .iter()
                .find(|p| p.location.component == release.manifest["dataset_package"])
                .ok_or_else(|| ControlError::new("DATASET_PACKAGE_NOT_INSTALLED"))?;
            let dataset = &release.manifest["dataset"];
            let native = backends.iter().any(|id| id == "backends/process")
                && settings.selected_dataset(dataset)
                    .is_some_and(|entry| !entry.process_profiles.is_empty());
            if native {
                let (id, _) = settings.dataset_process(dataset)?;
                if !package.location.native_profiles.contains(id) {
                    return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
                }
            }
            let containers = backends.iter()
                .filter(|id| id.as_str() != "backends/process")
                .collect::<Vec<_>>();
            for entry in release.execution_index["samples"].as_array().unwrap() {
                let runtime = entry.get("runtime").or_else(|| package.manifest.get("runtime"));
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
            ready: AtomicBool::new(false),
            completed: AtomicUsize::new(0),
        };
        for target in &this.targets {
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
                                match uenv_runtime::images::prepare_with_archive_resolver(
                                    &engine,
                                    &target.image,
                                    target.archive.as_ref(),
                                    remaining,
                                    |_| {
                                        if let Some(source) = &self.settings.dataset_resources {
                                            if source.images.contains(&target.image) {
                                                source.fetch(&self.settings, &target.image, remaining)?;
                                            }
                                        }
                                        Ok(())
                                    },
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
    /// Inspect exact target images, not the capped advisory inventory. Missing
    /// resources immediately withdraw admission; the caller schedules repair.
    pub fn verify(&self, stop: &AtomicBool) -> Result<()> {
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
                    target.archive.as_ref(),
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
