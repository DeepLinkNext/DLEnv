//! Opt-in test: a real engine with a fresh, dedicated image store.
use serde_json::Value;
use std::path::PathBuf;
use uenv_runtime::backends::Engine;
use uenv_runtime::backends::HostIsolation;
use uenv_runtime::images;
use uenv_runtime::images::ImageArchive;
#[test]
#[ignore = "requires a dedicated container engine and prepared OCI archive"]
fn imports_fixed_image_and_uses_same_cache_for_execution() {
    let path =
        std::env::var("UENV_IMAGE_ARCHIVE_TEST").expect("explicit test resource configuration");
    let value: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let engine = Engine::Podman {
        executable: PathBuf::from(value["engine"].as_str().unwrap()),
        isolation: HostIsolation {
            bubblewrap: PathBuf::from("/unused"),
            cgroup_parent: PathBuf::from("/unused"),
        },
    };
    let image = value["image"].as_str().unwrap();
    assert!(
        !images::ready(&engine, "backends/podman")
            .unwrap()
            .iter()
            .any(|item| item["image"] == image),
        "test requires a fresh image store"
    );
    let archive = ImageArchive {
        path: PathBuf::from(value["archive"].as_str().unwrap()),
        digest: value["archive_digest"].as_str().unwrap().into(),
    };
    images::prepare(&engine, image, Some(&archive), || Ok(30000)).unwrap();
    assert!(
        images::ready(&engine, "backends/podman")
            .unwrap()
            .iter()
            .any(|item| item["image"] == image)
    );
    // The task path succeeds without needing the original archive again.
    images::prepare(&engine, image, None, || Ok(30000)).unwrap();
}
