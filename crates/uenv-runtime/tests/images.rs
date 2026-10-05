//! Opt-in image pull verification against an administrator-provided test Registry.
use uenv_runtime::{
    backends::{Engine, HostIsolation},
    images,
};
#[test]
#[ignore = "requires a dedicated engine and pinned Registry test image"]
fn registry_image_is_prepared_and_reused() {
    let image = std::env::var("UENV_IMAGE_TEST_SOURCE").unwrap();
    let target = std::env::var("UENV_IMAGE_TEST_TARGET").unwrap();
    let root = tempfile::tempdir().unwrap();
    let engine = Engine::Podman {
        executable: std::env::var("UENV_IMAGE_TEST_ENGINE")
            .unwrap_or("podman".into())
            .into(),
        isolation: HostIsolation {
            bubblewrap: "/usr/bin/bwrap".into(),
            cgroup_parent: root.path().to_owned(),
        },
    };
    let result = images::prepare(&engine, &image, Some(&target), || Ok(60000)).unwrap();
    assert_eq!(result, target);
    images::verify(&engine, &image, Some(&target), 1000).unwrap();
    assert_eq!(
        images::prepare(&engine, &image, Some(&target), || Ok(1000)).unwrap(),
        result
    );
}
