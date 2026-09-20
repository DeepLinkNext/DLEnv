//! Administrator-owned installation index, independent of RunSpec.
use crate::ControlError;
use crate::Result;
use crate::catalog::AgentToolProfile;
use crate::catalog::ComponentCatalog;
use crate::catalog::ComponentMetadata;
use crate::contracts::ContractSchema;
use serde::Deserialize;
use serde_json::Value;
use std::path::Path;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstalledCatalog {
    pub components: Vec<ComponentMetadata>,
    pub agent_profiles: Vec<AgentToolProfile>,
    pub schemas: Vec<Value>,
    #[serde(default)]
    pub datasets: Vec<crate::dataset_catalog::DatasetRelease>,
}
impl InstalledCatalog {
    pub fn load(path: &Path) -> Result<Self> {
        serde_json::from_slice(
            &std::fs::read(path).map_err(|_| ControlError::new("INSTALLATION_INDEX_UNREADABLE"))?,
        )
        .map_err(|_| ControlError::new("INVALID_INSTALLATION_INDEX"))
    }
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
