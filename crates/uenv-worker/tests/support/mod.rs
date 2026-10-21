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
            native_profiles: std::collections::BTreeSet::from(["native".into()]),
        },
        manifest: json!({"provided_tools":[]}),
        tools: vec![],
        schemas: vec![],
    };
    let mut datasets = uenv_common::dataset_catalog::DatasetCatalog::default();
    let mut selection = release.manifest["dataset"].clone();
    selection["process_profiles"] = json!(["native"]);
    datasets.insert(release, &schema).unwrap();
    // This fixture exercises coordination only; it never launches a process.
    let mut settings: RuntimeSettings = serde_json::from_value(json!({
        "python":"/unused", "role_python":"/unused", "platform_rootfs":"/unused",
        "session_directory":"/unused", "default_process_profile":"native",
        "process_profiles":{"native":{
            "rootfs":"/", "bubblewrap":std::env::current_exe().unwrap(), "cgroup_parent":"/"
        }}
    }))
    .unwrap();
    settings
        .dataset_selections
        .push(serde_json::from_value(selection).unwrap());
    let manager = Arc::new(
        PrewarmManager::new(
            settings,
            &datasets,
            &[package],
            &["backends/process".into()],
        )
        .unwrap(),
    );
    manager
        .prepare(&std::sync::atomic::AtomicBool::new(false))
        .unwrap();
    manager
}
