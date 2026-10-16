//! Static, versioned-at-deployment identities for shared model capacity pools.
//! This catalog describes mappings and hard admission bounds; live permit state
//! remains owned by the Server repository.
use serde::Deserialize;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use uenv_contracts::{ControlError, Result, string};

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ModelEndpoint {
    pub endpoint: String,
    pub model_id: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ModelServicePool {
    pub service_id: String,
    pub endpoints: Vec<ModelEndpoint>,
    pub max_concurrent_requests: Option<u64>,
    pub exploration_safety_limit: Option<u64>,
}

impl ModelServicePool {
    /// Configured UEnv hard ceiling. A provider budget is authoritative; the
    /// exploration limit can only make it stricter. Without a provider budget,
    /// the operator's explicit exploration ceiling is required.
    pub fn hard_limit(&self) -> Option<u64> {
        match (self.max_concurrent_requests, self.exploration_safety_limit) {
            (Some(provider), Some(operator)) => Some(provider.min(operator)),
            (Some(provider), None) => Some(provider),
            (None, Some(operator)) => Some(operator),
            (None, None) => None,
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct ModelServiceCatalog {
    pools: BTreeMap<String, ModelServicePool>,
    endpoint_owner: BTreeMap<(String, String), String>,
}

impl ModelServiceCatalog {
    pub fn new(pools: Vec<ModelServicePool>) -> Result<Self> {
        let mut catalog = Self::default();
        for pool in pools {
            if pool.service_id.trim().is_empty() || pool.service_id.len() > 256 {
                return Err(ControlError::new("INVALID_MODEL_SERVICE_ID"));
            }
            if pool.endpoints.is_empty() || pool.hard_limit().is_none_or(|limit| limit == 0) {
                return Err(ControlError::new("MODEL_SERVICE_CAPACITY_BOUND_REQUIRED"));
            }
            if pool.max_concurrent_requests.is_some_and(|value| value == 0)
                || pool
                    .exploration_safety_limit
                    .is_some_and(|value| value == 0)
            {
                return Err(ControlError::new("INVALID_MODEL_SERVICE_CAPACITY"));
            }
            for endpoint in &pool.endpoints {
                let normalized = normalize_endpoint(&endpoint.endpoint)?;
                if endpoint.model_id.trim().is_empty() || endpoint.model_id.len() > 256 {
                    return Err(ControlError::new("INVALID_MODEL_SERVICE_MODEL_ID"));
                }
                if catalog
                    .endpoint_owner
                    .insert(
                        (normalized, endpoint.model_id.clone()),
                        pool.service_id.clone(),
                    )
                    .is_some()
                {
                    return Err(ControlError::new("DUPLICATE_MODEL_SERVICE_MAPPING"));
                }
            }
            if catalog
                .pools
                .insert(pool.service_id.clone(), pool)
                .is_some()
            {
                return Err(ControlError::new("DUPLICATE_MODEL_SERVICE_ID"));
            }
        }
        Ok(catalog)
    }

    /// Validate the RunSpec's explicit pool reference and exact endpoint/model
    /// mapping. Unregistered legacy services remain outside D4; a registered
    /// mapping cannot be silently used without its declared service identity.
    pub fn validate_model(&self, model: &Value) -> Result<()> {
        let endpoint = normalize_endpoint(string(model, "endpoint")?)?;
        let model_id = string(model, "model_id")?;
        let mapped = self.endpoint_owner.get(&(endpoint, model_id.to_owned()));
        match model.get("model_service_id").and_then(Value::as_str) {
            Some(service_id) => {
                if !self.pools.contains_key(service_id) {
                    return Err(ControlError::new("MODEL_SERVICE_POOL_UNKNOWN"));
                }
                if mapped.map(String::as_str) != Some(service_id) {
                    return Err(ControlError::new("MODEL_SERVICE_MAPPING_MISMATCH"));
                }
            }
            None if mapped.is_some() => {
                return Err(ControlError::new("MODEL_SERVICE_ID_REQUIRED"));
            }
            None => {}
        }
        Ok(())
    }

    pub fn get(&self, service_id: &str) -> Option<&ModelServicePool> {
        self.pools.get(service_id)
    }

    pub fn ids(&self) -> BTreeSet<&str> {
        self.pools.keys().map(String::as_str).collect()
    }
}

fn normalize_endpoint(endpoint: &str) -> Result<String> {
    let Some((scheme, authority)) = endpoint.split_once("://") else {
        return Err(ControlError::new("INVALID_MODEL_SERVICE_ENDPOINT"));
    };
    if !matches!(scheme, "http" | "https")
        || authority.is_empty()
        || authority.contains(['@', '?', '#', ' ', '\t', '\r', '\n'])
        || authority.starts_with('/')
    {
        return Err(ControlError::new("INVALID_MODEL_SERVICE_ENDPOINT"));
    }
    Ok(format!("{scheme}://{}", authority.trim_end_matches('/')))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn pool() -> ModelServicePool {
        ModelServicePool {
            service_id: "shared-vllm".into(),
            endpoints: vec![ModelEndpoint {
                endpoint: "https://models.example/v1/".into(),
                model_id: "model-a".into(),
            }],
            max_concurrent_requests: Some(12),
            exploration_safety_limit: Some(8),
        }
    }

    #[test]
    fn provider_budget_and_operator_limit_form_one_hard_ceiling() {
        assert_eq!(pool().hard_limit(), Some(8));
        let mut no_provider = pool();
        no_provider.max_concurrent_requests = None;
        assert_eq!(no_provider.hard_limit(), Some(8));
        let mut no_operator = pool();
        no_operator.exploration_safety_limit = None;
        assert_eq!(no_operator.hard_limit(), Some(12));
    }

    #[test]
    fn exact_endpoint_model_mapping_requires_explicit_pool_identity() {
        let catalog = ModelServiceCatalog::new(vec![pool()]).unwrap();
        let model = json!({"endpoint":"https://models.example/v1","model_id":"model-a","model_service_id":"shared-vllm"});
        catalog.validate_model(&model).unwrap();
        let mut missing_id = model.clone();
        missing_id
            .as_object_mut()
            .unwrap()
            .remove("model_service_id");
        assert_eq!(
            catalog.validate_model(&missing_id).unwrap_err().code,
            "MODEL_SERVICE_ID_REQUIRED"
        );
        let mut wrong_model = model.clone();
        wrong_model["model_id"] = json!("model-b");
        assert_eq!(
            catalog.validate_model(&wrong_model).unwrap_err().code,
            "MODEL_SERVICE_MAPPING_MISMATCH"
        );
        let mut wrong_pool = model;
        wrong_pool["model_service_id"] = json!("other");
        assert_eq!(
            catalog.validate_model(&wrong_pool).unwrap_err().code,
            "MODEL_SERVICE_POOL_UNKNOWN"
        );
    }

    #[test]
    fn duplicated_shared_mapping_or_missing_bound_is_rejected() {
        let mut duplicate = pool();
        duplicate.service_id = "other".into();
        let mut pools = vec![pool(), duplicate];
        assert_eq!(
            ModelServiceCatalog::new(pools.clone()).unwrap_err().code,
            "DUPLICATE_MODEL_SERVICE_MAPPING"
        );
        pools[0].max_concurrent_requests = None;
        pools[0].exploration_safety_limit = None;
        assert_eq!(
            ModelServiceCatalog::new(vec![pools.remove(0)])
                .unwrap_err()
                .code,
            "MODEL_SERVICE_CAPACITY_BOUND_REQUIRED"
        );
    }
}
