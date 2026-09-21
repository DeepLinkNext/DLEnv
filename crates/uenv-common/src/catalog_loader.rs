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

#[derive(Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstalledCatalog {
    pub components: Vec<ComponentMetadata>,
    pub agent_profiles: Vec<AgentToolProfile>,
    pub schemas: Vec<Value>,
    #[serde(default)]
    pub datasets: Vec<crate::dataset_catalog::DatasetRelease>,
}
impl InstalledCatalog {
    pub fn dataset_catalog(&self) -> Result<crate::dataset_catalog::DatasetCatalog> {
        let (schema, components) = self.resolve()?;
        let mut catalog = crate::dataset_catalog::DatasetCatalog::default();
        for release in &self.datasets {
            let component = components.get(&release.manifest["dataset_package"])?;
            if !component.roles.contains("environment") {
                return Err(ControlError::new("DATASET_PACKAGE_ROLE_MISMATCH"));
            }
            catalog.insert(release.clone(), &schema)?;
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
    pub worker_program: PathBuf,
    pub hub: HubSource,
}
impl MetadataSource {
    pub fn resolve_paths(&mut self, root: &Path) {
        for path in [
            &mut self.python,
            &mut self.worker_program,
            &mut self.hub.cache,
        ] {
            crate::configuration::resolve(root, path);
        }
    }
    pub fn selected(&self, run: &Value, datasets: &[Value]) -> Result<InstalledCatalog> {
        let value = metadata_request(
            &self.python,
            &serde_json::json!({
                "operation":"hub", "worker_program":self.worker_program,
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
