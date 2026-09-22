//! In-memory metadata resolved from package-owned publications by the SDK.
use crate::ControlError;
use crate::Result;
use crate::catalog::AgentToolProfile;
use crate::catalog::ComponentCatalog;
use crate::catalog::ComponentMetadata;
use crate::contracts::ContractSchema;
use serde::Deserialize;
use serde_json::Value;
use std::path::{Path, PathBuf};

#[derive(Clone, Default, serde::Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstalledCatalog {
    pub components: Vec<ComponentMetadata>,
    pub agent_profiles: Vec<AgentToolProfile>,
    pub schemas: Vec<Value>,
    #[serde(default)]
    pub datasets: Vec<crate::dataset_catalog::DatasetRelease>,
}
impl InstalledCatalog {
    /// Versioned platform contracts, shared with the SDK's bundled resources.
    /// The digest identifies the descriptor; release checksums verify binaries.
    pub fn builtin_backends(names: &[&str]) -> Result<Self> {
        let definitions: Vec<ComponentMetadata> =
            serde_json::from_str(include_str!("../../../contracts/backends.json"))
                .map_err(|_| ControlError::new("INVALID_BUILTIN_BACKENDS"))?;
        let mut components = Vec::new();
        let mut seen = std::collections::BTreeSet::new();
        for name in names {
            if !seen.insert(*name) {
                return Err(ControlError::new("INVALID_BACKEND_SELECTION"));
            }
            let mut metadata = definitions
                .iter()
                .find(|entry| entry.component["id"] == format!("backends/{name}"))
                .cloned()
                .ok_or_else(|| ControlError::new("INVALID_BACKEND_SELECTION"))?;
            let descriptor = serde_json::to_value(&metadata)
                .map_err(|_| ControlError::new("INVALID_BUILTIN_BACKENDS"))?;
            metadata.component["digest"] = Value::String(uenv_contracts::digest(&descriptor)?);
            components.push(metadata);
        }
        Ok(Self {
            components,
            ..Self::default()
        })
    }

    /// Reuse the schema and component catalog already resolved by this caller.
    pub fn dataset_catalog(
        &self,
        schema: &ContractSchema,
        components: &ComponentCatalog,
    ) -> Result<crate::dataset_catalog::DatasetCatalog> {
        let mut catalog = crate::dataset_catalog::DatasetCatalog::default();
        for release in &self.datasets {
            let component = components.get(&release.manifest["dataset_package"])?;
            if !component.roles.contains("environment") {
                return Err(ControlError::new("DATASET_PACKAGE_ROLE_MISMATCH"));
            }
            catalog.insert(release.clone(), schema)?;
        }
        Ok(catalog)
    }
    pub fn resolve(&self) -> Result<(ContractSchema, ComponentCatalog)> {
        let mut schema = ContractSchema::bundled();
        for extension in &self.schemas {
            schema.register_extension(extension.clone())?;
        }
        let mut catalog = ComponentCatalog::default();
        for metadata in &self.components {
            schema.validate("ResolvedComponent", &metadata.component)?;
            catalog.insert(metadata.clone())?;
        }
        Ok((schema, catalog))
    }
}

#[derive(Clone, serde::Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HubSource {
    pub endpoint: String,
    #[serde(default)]
    pub cache: PathBuf,
}

/// A metadata-only SDK process shares publication rules with Python clients.
/// It never imports Agent, Environment or Tool implementations in Server.
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MetadataSource {
    pub python: PathBuf,
    pub hub: HubSource,
}
impl MetadataSource {
    pub fn resolve_paths(&mut self, root: &Path) {
        for path in [&mut self.python, &mut self.hub.cache] {
            crate::configuration::resolve(root, path);
        }
    }
    pub fn selected(&self, run: &Value, datasets: &[Value]) -> Result<InstalledCatalog> {
        let value = metadata_request(
            &self.python,
            &serde_json::json!({
                "operation":"hub",
                "hub":self.hub, "run":run, "datasets":datasets,
            }),
        )?;
        serde_json::from_value(value).map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))
    }
}

pub fn metadata_request(python: &Path, request: &Value) -> Result<Value> {
    use std::io::Write;
    use std::process::{Command, Stdio};
    let mut child = Command::new(python)
        .args(["-m", "uenv.sdk.component_registry"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|_| ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"))?;
    let input =
        serde_json::to_vec(request).map_err(|_| ControlError::new("INVALID_METADATA_REQUEST"))?;
    let write = child.stdin.take().unwrap().write_all(&input);
    if write.is_err() {
        let _ = child.kill();
        let _ = child.wait();
        return Err(ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"));
    }
    let output = child
        .wait_with_output()
        .map_err(|_| ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"))?;
    if !output.status.success() {
        eprintln!(
            "Component metadata: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        return Err(ControlError::new("COMPONENT_METADATA_UNAVAILABLE"));
    }
    serde_json::from_slice(&output.stdout)
        .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))
}

#[derive(Clone, Default, serde::Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct ComponentSelection {
    pub agents: Vec<PackageSelection>,
    pub tools: Vec<PackageSelection>,
    pub datasets: Vec<DatasetSelection>,
}
#[derive(Clone, serde::Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PackageSelection {
    pub id: String,
    pub version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source: Option<PathBuf>,
}
#[derive(Clone, serde::Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DatasetSelection {
    pub id: String,
    pub revision: String,
    pub split: String,
    pub subset: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source: Option<PathBuf>,
    #[serde(default)]
    pub process_profiles: std::collections::BTreeSet<String>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn builtin_backends_preserve_selection_and_identity_checks() {
        let installed = InstalledCatalog::builtin_backends(&["docker", "process"]).unwrap();
        let (_, catalog) = installed.resolve().unwrap();
        assert_eq!(installed.components.len(), 2);
        let component = &installed.components[0].component;
        assert_eq!(component["id"], "backends/docker");
        assert_eq!(
            installed.components[0].role_config_schemas["backend"],
            "uenv://schemas/vnext/ContainerBackendConfig"
        );
        assert_eq!(
            component,
            &InstalledCatalog::builtin_backends(&["docker"])
                .unwrap()
                .components[0]
                .component
        );
        let mut wrong = component.clone();
        wrong["digest"] = json!(format!("sha256:{}", "0".repeat(64)));
        assert_eq!(
            catalog.get(&wrong).unwrap_err().code,
            "COMPONENT_DIGEST_MISMATCH"
        );
        wrong = component.clone();
        wrong["version"] = json!("99.0.0");
        assert_eq!(catalog.get(&wrong).unwrap_err().code, "COMPONENT_NOT_FOUND");
        assert!(
            InstalledCatalog::builtin_backends(&[])
                .unwrap()
                .components
                .is_empty()
        );
        assert!(InstalledCatalog::builtin_backends(&["unknown"]).is_err());
        assert!(InstalledCatalog::builtin_backends(&["process", "process"]).is_err());
    }

    #[test]
    fn sdk_resource_and_rust_contract_descriptors_match() {
        let rust: Value =
            serde_json::from_str(include_str!("../../../contracts/backends.json")).unwrap();
        let sdk: Value = serde_json::from_str(include_str!(
            "../../../python/uenv_sdk/src/uenv/sdk/resources/backends.json"
        ))
        .unwrap();
        assert_eq!(rust, sdk);
        for definition in rust.as_array().unwrap() {
            let name = definition["component"]["id"]
                .as_str()
                .unwrap()
                .strip_prefix("backends/")
                .unwrap();
            let installed = InstalledCatalog::builtin_backends(&[name]).unwrap();
            assert_eq!(
                installed.components[0].component["digest"],
                uenv_contracts::digest(definition).unwrap()
            );
            let mut changed = definition.clone();
            changed["component"]["version"] = json!("99.0.0");
            assert_ne!(
                uenv_contracts::digest(&changed).unwrap(),
                uenv_contracts::digest(definition).unwrap()
            );
        }
    }
}
