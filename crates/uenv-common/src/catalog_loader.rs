//! In-memory metadata resolved from package-owned publications by the SDK.
use crate::ControlError;
use crate::Result;
use crate::catalog::AgentToolProfile;
use crate::catalog::ComponentCatalog;
use crate::catalog::ComponentMetadata;
use crate::contracts::ContractSchema;
use crate::dataset_catalog::{DatasetCatalog, DatasetRelease};
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, Weak};

#[derive(Clone, Default, serde::Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstalledCatalog {
    pub components: Vec<ComponentMetadata>,
    pub agent_profiles: Vec<AgentToolProfile>,
    pub schemas: Vec<Value>,
    #[serde(default)]
    pub datasets: Vec<DatasetRelease>,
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
    ) -> Result<DatasetCatalog> {
        let mut catalog = DatasetCatalog::default();
        for release in &self.datasets {
            validate_dataset_package(release, components)?;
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

fn validate_dataset_package(release: &DatasetRelease, components: &ComponentCatalog) -> Result<()> {
    let component = components.get(&release.manifest["dataset_package"])?;
    if !component.roles.contains("environment") {
        return Err(ControlError::new("DATASET_PACKAGE_ROLE_MISMATCH"));
    }
    Ok(())
}

/// Prepared snapshots for different runtimes can pin the same immutable index.
/// The cache only holds weak references, so it cannot keep an evicted index alive.
#[derive(Default)]
pub struct DatasetCatalogCache {
    catalogs: Mutex<BTreeMap<String, Weak<DatasetCatalog>>>,
}

impl DatasetCatalogCache {
    pub fn get_or_build(
        &self,
        installed: &InstalledCatalog,
        schema: &ContractSchema,
        components: &ComponentCatalog,
    ) -> Result<Arc<DatasetCatalog>> {
        let [release] = installed.datasets.as_slice() else {
            return Ok(Arc::new(installed.dataset_catalog(schema, components)?));
        };
        let key = uenv_contracts::digest(&release.manifest)?;
        let mut catalogs = self
            .catalogs
            .lock()
            .map_err(|_| ControlError::new("DATASET_CATALOG_CACHE_LOCK_POISONED"))?;
        if let Some(catalog) = catalogs.get(&key).and_then(Weak::upgrade) {
            drop(catalogs);
            validate_dataset_package(release, components)?;
            release.validate_schema(schema)?;
            // The manifest digest alone does not authenticate the supplied
            // index bytes. Reuse only the exact contents already verified.
            if catalog.releases().next() != Some(release) {
                return Err(ControlError::new("DATASET_INDEX_DIGEST_MISMATCH"));
            }
            return Ok(catalog);
        }
        // Serialize misses so concurrent preparation cannot build two copies.
        let catalog = Arc::new(installed.dataset_catalog(schema, components)?);
        catalogs.retain(|_, entry| entry.strong_count() > 0);
        catalogs.insert(key, Arc::downgrade(&catalog));
        Ok(catalog)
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
    let started = std::time::Instant::now();
    metadata_request_bounded(python, request, &|| {
        600_000u64
            .checked_sub(started.elapsed().as_millis() as u64)
            .filter(|ms| *ms > 0)
            .ok_or_else(|| ControlError::new("COMPONENT_METADATA_TIMEOUT"))
    })
}

/// The same SDK process boundary with cancellation and a caller-owned deadline.
/// Drain both pipes concurrently so large publication indexes cannot deadlock.
pub fn metadata_request_bounded(
    python: &Path,
    request: &Value,
    remaining: &dyn Fn() -> Result<u64>,
) -> Result<Value> {
    use std::io::{Read, Write};
    use std::process::{Command, Stdio};
    remaining()?;
    let mut child = Command::new(python)
        .args(["-m", "uenv.sdk.component_registry"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|_| ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"))?;
    let input =
        serde_json::to_vec(request).map_err(|_| ControlError::new("INVALID_METADATA_REQUEST"))?;
    let stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();
    let (status, written, output, error) = std::thread::scope(|scope| {
        let writer = scope.spawn(move || {
            let mut stdin = stdin;
            stdin.write_all(&input)
        });
        let read = |mut stream: Box<dyn Read + Send>, limit: usize| {
            let mut bytes = Vec::new();
            let mut buf = [0u8; 65536];
            loop {
                let n = stream.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                if bytes.len() <= limit {
                    bytes.extend_from_slice(&buf[..n]);
                }
            }
            Ok::<_, std::io::Error>(bytes)
        };
        let out = scope.spawn(move || read(Box::new(stdout), 64 * 1024 * 1024));
        let err = scope.spawn(move || read(Box::new(stderr), 65536));
        let status = loop {
            match remaining() {
                Err(error) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    break Err(error);
                }
                Ok(_) => {}
            }
            match child.try_wait() {
                Ok(Some(status)) => break Ok(status),
                Ok(None) => std::thread::sleep(std::time::Duration::from_millis(25)),
                Err(_) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    break Err(ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"));
                }
            }
        };
        (status, writer.join(), out.join(), err.join())
    });
    let status = status?;
    let output = output
        .map_err(|_| ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"))?
        .map_err(|_| ControlError::new("COMPONENT_METADATA_PROCESS_FAILED"))?;
    if !status.success() || !matches!(written, Ok(Ok(()))) {
        if let Ok(value) = serde_json::from_slice::<Value>(&output)
            && let Some(code) = value["error_code"].as_str()
            && !code.is_empty()
            && code.len() <= 128
            && code
                .bytes()
                .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
        {
            return Err(ControlError::new(code));
        }
        let _ = error;
        return Err(ControlError::new("COMPONENT_METADATA_UNAVAILABLE"));
    }
    if output.len() > 64 * 1024 * 1024 {
        return Err(ControlError::new("COMPONENT_METADATA_TOO_LARGE"));
    }
    serde_json::from_slice(&output).map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))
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
        assert!(installed.components[0].role_config_schemas.is_empty());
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
