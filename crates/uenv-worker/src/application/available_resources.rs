//! Trusted Worker-wide resource headroom for placement feedback.
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

/// Read only the aggregate task cgroup used by all selected backends. A
/// mismatch between runtime cgroup roots or the registered memory limit makes
/// the signal unknown instead of substituting host-wide memory statistics.
pub fn sample(
    settings: &super::managed_executor::RuntimeSettings,
    registration: &Value,
) -> Option<Value> {
    let cgroup = task_cgroup(settings)?;
    let registered = registration["resource_capacity"]["memory_bytes"].as_u64()?;
    let maximum = read_counter(&cgroup.join("memory.max"))?;
    let current = read_counter(&cgroup.join("memory.current"))?;
    if maximum != registered {
        return None;
    }
    Some(json!({"memory_bytes": maximum.saturating_sub(current)}))
}

fn task_cgroup(settings: &super::managed_executor::RuntimeSettings) -> Option<PathBuf> {
    let mut paths = settings
        .process_profiles
        .values()
        .map(|profile| profile.cgroup_parent.as_path())
        .chain(
            settings
                .docker
                .iter()
                .map(|engine| engine.cgroup_parent.as_path()),
        )
        .chain(
            settings
                .podman
                .iter()
                .map(|engine| engine.cgroup_parent.as_path()),
        );
    let first = paths.next()?.to_path_buf();
    paths.all(|path| path == first).then_some(first)
}

fn read_counter(path: &Path) -> Option<u64> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::application::managed_executor::{ProcessProfile, RuntimeSettings};
    use std::collections::BTreeMap;

    fn settings(root: &Path) -> RuntimeSettings {
        RuntimeSettings {
            python: "/usr/bin/python3".into(),
            role_python: "/usr/bin/python3".into(),
            platform_rootfs: root.into(),
            session_directory: root.into(),
            process_profiles: BTreeMap::from([(
                "default".into(),
                ProcessProfile {
                    rootfs: root.into(),
                    bubblewrap: root.join("bwrap"),
                    cgroup_parent: root.into(),
                },
            )]),
            default_process_profile: Some("default".into()),
            docker: None,
            podman: None,
            component_packages: vec![],
            dataset_selections: vec![],
            model_credentials_file: None,
            prepared_images: vec![],
            preparation: Default::default(),
        }
    }

    #[test]
    fn reports_only_headroom_from_the_matching_worker_task_cgroup() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("memory.max"), "1000\n").unwrap();
        std::fs::write(dir.path().join("memory.current"), "275\n").unwrap();
        let registration = json!({"resource_capacity":{"memory_bytes":1000}});
        assert_eq!(
            sample(&settings(dir.path()), &registration),
            Some(json!({"memory_bytes":725}))
        );
        std::fs::write(dir.path().join("memory.current"), "1200\n").unwrap();
        assert_eq!(
            sample(&settings(dir.path()), &registration),
            Some(json!({"memory_bytes":0}))
        );
        assert_eq!(
            sample(
                &settings(dir.path()),
                &json!({"resource_capacity":{"memory_bytes":999}})
            ),
            None
        );
    }
}
