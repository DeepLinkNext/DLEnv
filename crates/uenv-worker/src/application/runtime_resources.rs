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

/// Package defaults are advertised only when their exact image is actually ready.
/// The Server receives opaque keys, never this Worker-local association.
pub fn package_readiness(
    packages: &[super::package_installation::VerifiedPackage],
) -> Result<std::collections::BTreeMap<String, Vec<String>>> {
    let mut keys = std::collections::BTreeMap::<String, Vec<String>>::new();
    for package in packages {
        if let Some(runtime) = package.manifest.get("runtime") {
            ContractSchema::bundled().validate("RuntimeSpec", runtime)?;
            for backend in ["backends/docker", "backends/podman"] {
                let image = preparation_key(backend, runtime)?;
                let component = preparation_key(
                    backend,
                    &json!({"dataset_package":package.location.component}),
                )?;
                keys.entry(image).or_default().push(component);
            }
        }
    }
    Ok(keys)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn image(character: char) -> Value {
        json!({"image": format!("example/task@sha256:{}", character.to_string().repeat(64))})
    }

    #[test]
    fn package_readiness_keeps_backend_and_release_identities_distinct() {
        use super::super::package_installation::{InstalledPackage, VerifiedPackage};
        let component = json!({"id":"datasets/example","version":"1.0.0","digest":format!("sha256:{}", "b".repeat(64))});
        let package = VerifiedPackage {
            location: InstalledPackage {
                component: component.clone(),
                directory: "/unused".into(),
                native_profiles: BTreeSet::new(),
            },
            manifest: json!({"runtime": image('a')}),
            tools: vec![],
        };
        let mapping = package_readiness(&[package]).unwrap();
        assert_eq!(mapping.len(), 2);
        for backend in ["backends/docker", "backends/podman"] {
            let key = preparation_key(backend, &image('a')).unwrap();
            let expected = preparation_key(backend, &json!({"dataset_package":component})).unwrap();
            assert_eq!(mapping[&key], vec![expected]);
        }
        assert!(!mapping.contains_key(&preparation_key("backends/docker", &image('c')).unwrap()));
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
