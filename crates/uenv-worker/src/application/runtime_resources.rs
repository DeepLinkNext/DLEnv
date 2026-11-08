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
    default_profile: Option<&str>,
) -> Result<Option<Value>> {
    let backend = &plan["backend"];
    if backend["implementation"]["id"] == "backends/process" {
        if plan.get("runtime").is_some() {
            return Err(ControlError::new("PROCESS_IMAGE_CONFLICT"));
        }
        let profile =
            default_profile.ok_or_else(|| ControlError::new("DEFAULT_PROCESS_PROFILE_REQUIRED"))?;
        if !native_profiles.contains(profile) {
            return Err(ControlError::new("NATIVE_PROFILE_NOT_VERIFIED"));
        }
        return Ok(None);
    }
    let runtime = uenv_common::preparation::runtime(plan, Some(manifest))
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
    fn new_process_publication_uses_default_without_mutating_node_settings() {
        use super::super::{
            managed_executor::RuntimeSettings, package_installation::InstalledPackage,
        };
        let mut node: RuntimeSettings = serde_json::from_value(json!({
            "python":"/python", "role_python":"/python", "platform_rootfs":"/platform",
            "session_directory":"/sessions", "default_process_profile":"tutorial",
            "process_profiles":{"tutorial":{"rootfs":"/tutorial","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"}}
        })).unwrap();
        let component = json!({"id":"new-dataset", "version":"1.0.0", "digest":"fixed"});
        node.component_packages.push(InstalledPackage {
            component: component.clone(),
            directory: "/packages/fixed".into(),
            native_profiles: Default::default(),
        });
        let dataset = json!({"id":"new-data", "revision":"one", "split":"test", "subset":""});
        let mut task = node.clone();
        task.prepare_dataset_process(&dataset, &component, &json!({}))
            .unwrap();
        task.prepare_dataset_process(&dataset, &component, &json!({}))
            .unwrap();
        assert_eq!(task.dataset_process(&dataset).unwrap().0, "tutorial");
        assert_eq!(task.dataset_selections.len(), 1);
        assert!(
            task.component_packages[0]
                .native_profiles
                .contains("tutorial")
        );
        assert!(node.dataset_selections.is_empty());
        assert!(node.component_packages[0].native_profiles.is_empty());

        let mut requires_image = node.clone();
        assert_eq!(
            requires_image
                .prepare_dataset_process(&dataset, &component, &json!({"runtime":image('a')}))
                .unwrap_err()
                .code,
            "NATIVE_PROFILE_NOT_VERIFIED"
        );
        assert!(requires_image.dataset_selections.is_empty());
        let mut missing_default = node.clone();
        missing_default.default_process_profile = None;
        assert_eq!(
            missing_default
                .prepare_dataset_process(&dataset, &component, &json!({}))
                .unwrap_err()
                .code,
            "DEFAULT_PROCESS_PROFILE_REQUIRED"
        );

        // An explicit compatibility decision, including no native profile, is
        // not overwritten by automatic preparation.
        let mut explicit = node.clone();
        let mut selected = dataset.clone();
        selected["process_profiles"] = json!([]);
        explicit
            .dataset_selections
            .push(serde_json::from_value(selected).unwrap());
        explicit
            .prepare_dataset_process(&dataset, &component, &json!({}))
            .unwrap();
        assert_eq!(
            explicit.dataset_process(&dataset).err().unwrap().code,
            "NATIVE_PROFILE_NOT_VERIFIED"
        );
        assert!(explicit.component_packages[0].native_profiles.is_empty());
    }

    #[test]
    fn process_profiles_follow_exact_data_publications_and_reject_ambiguity() {
        let mut settings: super::super::managed_executor::RuntimeSettings =
            serde_json::from_value(json!({
                "python":"/python", "role_python":"/python", "platform_rootfs":"/rootfs",
                "session_directory":"/sessions", "default_process_profile":"tutorial",
                "process_profiles":{
                    "tutorial":{"rootfs":"/tutorial","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"},
                    "scientific":{"rootfs":"/scientific","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"},
                    "tensorflow":{"rootfs":"/tensorflow","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"}
                }
            })).unwrap();
        let data = json!({"id":"same-package", "revision":"one", "split":"test", "subset":""});
        let mut other = data.clone();
        other["revision"] = json!("two");
        for (dataset, profile) in [(&data, "scientific"), (&other, "tensorflow")] {
            let mut selection = dataset.clone();
            selection["process_profiles"] = json!([profile]);
            settings
                .dataset_selections
                .push(serde_json::from_value(selection).unwrap());
        }
        for (dataset, expected) in [(&data, "scientific"), (&other, "tensorflow")] {
            let plan = json!({"backend":{"implementation":{"id":"backends/process"}}, "task":{"dataset":dataset}});
            match engine(&settings, &plan).unwrap() {
                Engine::Process {
                    profile_id, rootfs, ..
                } => {
                    assert_eq!(profile_id, expected);
                    assert_eq!(rootfs, std::path::PathBuf::from(format!("/{expected}")));
                }
                _ => panic!("expected process"),
            }
        }
        settings.dataset_selections[0]
            .process_profiles
            .insert("tensorflow".into());
        assert_eq!(
            settings.dataset_process(&data).err().unwrap().code,
            "AMBIGUOUS_PROCESS_PROFILE"
        );
        settings.dataset_selections[0]
            .process_profiles
            .insert("tutorial".into());
        assert_eq!(settings.dataset_process(&data).unwrap().0, "tutorial");
        settings.dataset_selections[0].process_profiles.clear();
        assert_eq!(
            settings.dataset_process(&data).err().unwrap().code,
            "NATIVE_PROFILE_NOT_VERIFIED"
        );
        settings.dataset_selections[0]
            .process_profiles
            .insert("not-installed".into());
        assert_eq!(
            settings.dataset_process(&data).err().unwrap().code,
            "PROCESS_PROFILE_NOT_INSTALLED"
        );
    }

    #[test]
    fn readiness_key_matches_python_contract_vector() {
        assert_eq!(
            preparation_key("backends/docker", &image('a')).unwrap(),
            "sha256:d6c4b66a48cee8975466e23697e29ca4e7aad530428b9f19e95009af6a5519f5"
        );
    }

    #[test]
    fn process_uses_explicit_worker_default_and_rejects_missing_selection() {
        let mut settings: super::super::managed_executor::RuntimeSettings =
            serde_json::from_value(json!({
                "python":"/python", "role_python":"/python", "platform_rootfs":"/rootfs",
                "session_directory":"/sessions", "default_process_profile":"second",
                "process_profiles":{
                    "first":{"rootfs":"/first","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"},
                    "second":{"rootfs":"/second","bubblewrap":"/bwrap","cgroup_parent":"/cgroup"}
                }
            }))
            .unwrap();
        let plan = json!({"backend":{"implementation":{"id":"backends/process"}}});
        match engine(&settings, &plan).unwrap() {
            Engine::Process {
                profile_id, rootfs, ..
            } => {
                assert_eq!(profile_id, "second");
                assert_eq!(rootfs, std::path::PathBuf::from("/second"));
            }
            _ => panic!("Expected Process"),
        }
        settings.default_process_profile = None;
        assert!(engine(&settings, &plan).is_err());
        settings.default_process_profile = Some("missing".into());
        assert!(engine(&settings, &plan).is_err());
    }

    #[test]
    fn package_and_sample_defaults_are_selected_without_rewriting_the_plan() {
        let mut plan = json!({"backend":{"implementation":{"id":"backends/docker"}},"task":{}});
        let manifest = json!({"runtime":image('a')});
        let profiles = BTreeSet::new();
        let before = plan.clone();
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles, Some("native")).unwrap(),
            Some(image('a'))
        );
        assert_eq!(plan, before);
        plan["task"]["runtime"] = image('b');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles, Some("native")).unwrap(),
            Some(image('b'))
        );
        plan["runtime"] = image('c');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles, Some("native")).unwrap(),
            Some(image('c'))
        );
    }

    #[test]
    fn missing_or_mutable_container_resources_fail_before_launch() {
        let mut plan = json!({"backend":{"implementation":{"id":"backends/docker"}},"task":{}});
        assert_eq!(
            select_runtime(&plan, &json!({}), &BTreeSet::new(), None)
                .unwrap_err()
                .code,
            "MISSING_IMAGE"
        );
        plan["runtime"] = json!({"image":"example/task:latest"});
        assert!(select_runtime(&plan, &json!({}), &BTreeSet::new(), None).is_err());
    }

    #[test]
    fn process_backend_ignores_package_images_but_requires_verified_profile() {
        let mut plan = json!({"backend":{"implementation":{"id":"backends/process"}},"task":{"runtime":image('b')}});
        let manifest = json!({"runtime":image('a')});
        assert_eq!(
            select_runtime(&plan, &manifest, &BTreeSet::new(), Some("native"))
                .unwrap_err()
                .code,
            "NATIVE_PROFILE_NOT_VERIFIED"
        );
        let profiles = BTreeSet::from(["native".to_owned()]);
        assert!(
            select_runtime(&plan, &manifest, &profiles, Some("native"))
                .unwrap()
                .is_none()
        );
        plan["runtime"] = image('c');
        assert_eq!(
            select_runtime(&plan, &manifest, &profiles, Some("native"))
                .unwrap_err()
                .code,
            "PROCESS_IMAGE_CONFLICT"
        );
    }
}

use uenv_runtime::backends::{Engine, HostIsolation};
/// Enumerate only configured drivers for durable ownership checks. The actual
/// attempt owner, not a mutable dataset compatibility binding, selects one.
pub fn configured_engines(
    settings: &super::managed_executor::RuntimeSettings,
    plan: &Value,
) -> Result<Vec<Engine>> {
    if plan["backend"]["implementation"]["id"] == "backends/process" {
        Ok(settings
            .process_profiles
            .iter()
            .map(|(id, p)| Engine::Process {
                profile_id: id.clone(),
                rootfs: p.rootfs.clone(),
                bubblewrap: p.bubblewrap.clone(),
                cgroup_parent: p.cgroup_parent.clone(),
            })
            .collect())
    } else {
        Ok(vec![engine(settings, plan)?])
    }
}

pub fn engine(settings: &super::managed_executor::RuntimeSettings, plan: &Value) -> Result<Engine> {
    match string(&plan["backend"]["implementation"], "id")? {
        "backends/process" => {
            let (id, p) = if let Some(dataset) = plan["task"].get("dataset") {
                settings.dataset_process(dataset)?
            } else {
                settings.default_process()?
            };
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
