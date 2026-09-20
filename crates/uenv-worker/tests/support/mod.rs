use serde_json::json;
use std::sync::Arc;
use uenv_worker::application::{
    managed_executor::RuntimeSettings,
    package_installation::{InstalledPackage, VerifiedPackage},
    prewarm::PrewarmManager,
};
pub fn preparation() -> Arc<PrewarmManager> {
    let schema = uenv_contracts::ContractSchema::bundled();
    let release: uenv_common::dataset_catalog::DatasetRelease = serde_json::from_str(include_str!(
        "../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
    ))
    .unwrap();
    let package = VerifiedPackage {
        location: InstalledPackage {
            component: release.manifest["dataset_package"].clone(),
            directory: "/unused".into(),
            native_profiles: Default::default(),
        },
        manifest: json!({"provided_tools":[]}),
        tools: vec![],
    };
    let mut datasets = uenv_common::dataset_catalog::DatasetCatalog::default();
    datasets.insert(release, &schema).unwrap();
    let settings:RuntimeSettings=serde_json::from_value(json!({"python":"/unused","role_python":"/unused","platform_rootfs":"/unused","session_directory":"/unused","process_profiles":{}})).unwrap();
    let manager = Arc::new(PrewarmManager::new(settings, &datasets, &[package], &[]).unwrap());
    manager
        .prepare(&std::sync::atomic::AtomicBool::new(false))
        .unwrap();
    manager
}
