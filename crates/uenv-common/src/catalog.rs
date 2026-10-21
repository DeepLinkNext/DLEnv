use serde::Deserialize;
use serde::Serialize;
use std::collections::BTreeMap;
use std::collections::BTreeSet;

use serde_json::Value;

use crate::ControlError;
use crate::Result;
use crate::contracts::string;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ComponentMetadata {
    pub component: Value,
    /// Roles exported by this installed component, for example `environment`
    /// and `scorer` for one dataset package.
    pub roles: BTreeSet<String>,
    pub role_config_schemas: BTreeMap<String, String>,
    pub required_capabilities: BTreeSet<String>,
    pub task_schemas: BTreeSet<String>,
    pub private_schemas: BTreeSet<String>,
    /// Tool execution metadata, independent of Agent transport (SDK or MCP).
    pub tool: Option<ToolMetadata>,
    pub requires_internet_access: bool,
    /// Package-owned scoring policy, independent of task network access.
    #[serde(default, skip_serializing_if = "scoring_network_disabled")]
    pub requires_scoring_internet_access: bool,
    pub supports_internet_access: bool,
    /// Optional immutable dataset package prior, used only by Server scheduling.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resource_prior: Option<Value>,
}

fn scoring_network_disabled(value: &bool) -> bool {
    !value
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ToolMetadata {
    /// Derived from the owning Agent package; no separately published adapter.
    pub native_agent: Option<Value>,
    pub execution_scope: String,
    pub required_capabilities: BTreeSet<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AgentToolProfile {
    pub agent: Value,
    pub required_names: BTreeSet<String>,
}

#[derive(Clone, Debug, Default)]
pub struct ComponentCatalog {
    entries: BTreeMap<(String, String), ComponentMetadata>,
}

impl ComponentCatalog {
    pub fn insert(&mut self, metadata: ComponentMetadata) -> Result<()> {
        if !metadata
            .role_config_schemas
            .keys()
            .all(|role| matches!(role.as_str(), "agent" | "tool") && metadata.roles.contains(role))
            || !metadata
                .roles
                .iter()
                .filter(|role| matches!(role.as_str(), "agent" | "tool"))
                .all(|role| metadata.role_config_schemas.contains_key(role))
        {
            return Err(ControlError::new("ROLE_CONFIG_SCHEMA_MISMATCH"));
        }
        if metadata.roles.contains("tool") != metadata.tool.is_some() {
            return Err(ControlError::new("TOOL_METADATA_MISMATCH"));
        }
        if metadata.resource_prior.is_some() && !metadata.roles.contains("environment") {
            return Err(ControlError::new("RESOURCE_PRIOR_ROLE_MISMATCH"));
        }
        let key = component_key(&metadata.component)?;
        if let Some(existing) = self.entries.get(&key) {
            if existing == &metadata {
                return Ok(());
            }
            return Err(ControlError::new("CONFLICTING_COMPONENT_METADATA"));
        }
        self.entries.insert(key, metadata);
        Ok(())
    }

    pub fn get(&self, reference: &Value) -> Result<&ComponentMetadata> {
        let metadata = self
            .entries
            .get(&component_key(reference)?)
            .ok_or_else(|| ControlError::new("COMPONENT_NOT_FOUND"))?;
        if reference
            .get("digest")
            .is_some_and(|digest| Some(digest) != metadata.component.get("digest"))
        {
            return Err(ControlError::new("COMPONENT_DIGEST_MISMATCH"));
        }
        Ok(metadata)
    }
}

fn component_key(reference: &Value) -> Result<(String, String)> {
    Ok((
        string(reference, "id")?.to_owned(),
        string(reference, "version")?.to_owned(),
    ))
}
