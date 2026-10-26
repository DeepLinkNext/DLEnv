use serde_json::json;
use std::sync::Arc;
use uenv_worker::application::{managed_executor::RuntimeSettings, prewarm::PrewarmManager};
pub fn preparation() -> Arc<PrewarmManager> {
    let schema = uenv_contracts::ContractSchema::bundled();
    let release: uenv_common::dataset_catalog::DatasetRelease = serde_json::from_str(include_str!(
        "../../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
    ))
    .unwrap();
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
            None,
            uenv_common::catalog_loader::InstalledCatalog::default(),
            std::path::Path::new(":memory:"),
        )
        .unwrap(),
    );
    let plan: serde_json::Value = serde_json::from_str(include_str!(
        "../../../../tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
    ))
    .unwrap();
    let mut schema = schema;
    for entry in std::fs::read_dir(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/contracts/packages/gsm8k/schemas"),
    )
    .unwrap()
    {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(entry.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    manager
        .seed_fixture(&plan, Arc::new(schema), datasets)
        .unwrap();
    manager
        .verify(&std::sync::atomic::AtomicBool::new(false))
        .unwrap();
    manager
}
