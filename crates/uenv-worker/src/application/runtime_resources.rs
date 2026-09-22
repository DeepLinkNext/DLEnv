//! Worker owns runtime selection and readiness; Server only compares opaque keys.
use serde_json::{Value, json};
use std::collections::BTreeSet;
use uenv_contracts::{ContractSchema, ControlError, Result};

pub fn preparation_key(backend_id: &str, resource: &Value) -> Result<String> {
    uenv_contracts::digest(&json!({"backend_id": backend_id, "resource": resource}))
}

pub fn select_runtime(
    plan: &Value,
    manifest: &Value,
    native_profiles: &BTreeSet<String>,
) -> Result<Option<Value>> {
    let backend = &plan["backend"];
    if backend["config"]["schema_ref"] == "uenv://schemas/vnext/ProcessBackendConfig" {
        if plan.get("runtime").is_some() {
            return Err(ControlError::new("PROCESS_IMAGE_CONFLICT"));
        }
        let profile = uenv_contracts::string(&backend["config"]["data"], "runtime_profile")?;
        if !native_profiles.contains(profile) {
            return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
        }
        return Ok(None);
    }
    let runtime = plan
        .get("runtime")
        .or_else(|| plan["task"].get("runtime"))
        .or_else(|| manifest.get("runtime"))
        .ok_or_else(|| ControlError::new("MISSING_IMAGE"))?;
    ContractSchema::bundled().validate("RuntimeSpec", runtime)?;
    Ok(Some(runtime.clone()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn image(character: char) -> Value {
        json!({"image": format!("example/task@sha256:{}", character.to_string().repeat(64))})
    }

    #[test]
    fn readiness_key_matches_python_contract_vector() {
        assert_eq!(
            preparation_key("backends/docker", &image('a')).unwrap(),
            "sha256:d6c4b66a48cee8975466e23697e29ca4e7aad530428b9f19e95009af6a5519f5"
        );
    }

    #[test]
    fn package_and_sample_defaults_are_selected_without_rewriting_the_plan() {
        let mut plan = json!({"backend":{"config":{"schema_ref":"uenv://schemas/vnext/ContainerBackendConfig"}},"task":{}});
        let manifest = json!({"runtime":image('a')});
        let profiles = BTreeSet::new();
        let before = plan.clone();
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles).unwrap(),
            Some(image('a'))
        );
        assert_eq!(plan, before);
        plan["task"]["runtime"] = image('b');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles).unwrap(),
            Some(image('b'))
        );
        plan["runtime"] = image('c');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles).unwrap(),
            Some(image('c'))
        );
    }

    #[test]
    fn missing_or_mutable_container_resources_fail_before_launch() {
        let mut plan = json!({"backend":{"config":{"schema_ref":"uenv://schemas/vnext/ContainerBackendConfig"}},"task":{}});
        assert_eq!(
            select_runtime(&plan, &json!({}), &BTreeSet::new())
                .unwrap_err()
                .code,
            "MISSING_IMAGE"
        );
        plan["runtime"] = json!({"image":"example/task:latest"});
        assert!(select_runtime(&plan, &json!({}), &BTreeSet::new()).is_err());
    }

    #[test]
    fn process_backend_ignores_package_images_but_requires_verified_profile() {
        let mut plan = json!({"backend":{"config":{"schema_ref":"uenv://schemas/vnext/ProcessBackendConfig","data":{"runtime_profile":"native"}}},"task":{"runtime":image('b')}});
        let manifest = json!({"runtime":image('a')});
        assert_eq!(
            select_runtime(&plan, &manifest, &BTreeSet::new())
                .unwrap_err()
                .code,
            "NATIVE_PROFILE_NOT_VERIFIED"
        );
        let profiles = BTreeSet::from(["native".to_owned()]);
        assert!(
            select_runtime(&plan, &manifest, &profiles)
                .unwrap()
                .is_none()
        );
        plan["runtime"] = image('c');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles)
                .unwrap_err()
                .code,
            "PROCESS_IMAGE_CONFLICT"
        );
    }
}

use uenv_runtime::backends::{Engine, HostIsolation};
pub fn engine(settings: &super::managed_executor::RuntimeSettings, plan: &Value) -> Result<Engine> {
    match string(&plan["backend"]["implementation"], "id")? {
        "backends/process" => {
            let id = string(&plan["backend"]["config"]["data"], "runtime_profile")?;
            let p = settings
                .process_profiles
                .get(id)
                .ok_or_else(|| ControlError::new("PROCESS_PROFILE_NOT_INSTALLED"))?;
            Ok(Engine::Process {
                profile_id: id.into(),
                rootfs: p.rootfs.clone(),
                bubblewrap: p.bubblewrap.clone(),
                cgroup_parent: p.cgroup_parent.clone(),
            })
        }
        "backends/docker" => {
            let d = settings
                .docker
                .as_ref()
                .ok_or_else(|| ControlError::new("DOCKER_RUNTIME_NOT_INSTALLED"))?;
            Ok(Engine::Docker {
                executable: d.executable.clone(),
                socket: d.socket.clone(),
                isolation: HostIsolation {
                    bubblewrap: d.bubblewrap.clone(),
                    cgroup_parent: d.cgroup_parent.clone(),
                },
            })
        }
        "backends/podman" => {
            let p = settings
                .podman
                .as_ref()
                .ok_or_else(|| ControlError::new("PODMAN_RUNTIME_NOT_INSTALLED"))?;
            Ok(Engine::Podman {
                executable: p.executable.clone(),
                isolation: HostIsolation {
                    bubblewrap: p.bubblewrap.clone(),
                    cgroup_parent: p.cgroup_parent.clone(),
                },
            })
        }
        _ => Err(ControlError::new("BACKEND_ROLE_DRIVER_UNAVAILABLE")),
    }
}
use uenv_contracts::string;


#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreparedFile {
    reference: Value,
    path: std::path::PathBuf,
}

pub fn install_files(root: &std::path::Path, prepared: &[PreparedFile]) -> Result<()> {
    use uenv_common::{ports::FileStore, storage::LocalFileStore};
    use std::io::Read;
    let files = LocalFileStore::open(root)?;
    for file in prepared {
        if files.object_exists(&file.reference)? {
            drop(files.open_reader(&file.reference)?);
            continue;
        }
        let mut input = std::fs::File::open(&file.path)
            .map_err(|_| ControlError::new("DATASET_RESOURCE_UNREADABLE"))?;
        let mut upload = files.begin_upload(&file.reference)?;
        let mut buffer = [0u8; 65536];
        loop {
            let size = input.read(&mut buffer)
                .map_err(|_| ControlError::new("DATASET_RESOURCE_UNREADABLE"))?;
            if size == 0 { break; }
            upload.write_chunk(&buffer[..size])?;
        }
        upload.finish()?;
    }
    Ok(())
}
