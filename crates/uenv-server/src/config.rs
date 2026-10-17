//! Strict deployment settings for the unified Server entrypoint.

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentSettings {
    pub metrics: Option<MetricsSettings>,
    pub listen: std::net::SocketAddr,
    pub database: std::path::PathBuf,
    pub files: std::path::PathBuf,
    pub metadata: uenv_common::catalog_loader::MetadataSource,
    pub epoch: u64,
    pub queue_capacity: usize,
    /// Instance-interaction admission is opt-in. `None` keeps that execution
    /// kind disabled instead of silently assigning it a queue budget.
    #[serde(default)]
    pub instance_interaction_queue_capacity: Option<usize>,
    pub tls: Option<DeploymentTls>,
    #[serde(default)]
    pub model_services: Vec<crate::domain::model_service::ModelServicePool>,
    #[serde(default)]
    pub scheduler: PlacementSettings,
}
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentTls {
    pub certificate: std::path::PathBuf,
    pub private_key: std::path::PathBuf,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlacementSettings {
    #[serde(default)]
    pub strategy: crate::domain::placement_policy::PlacementStrategy,
    #[serde(default = "default_schedule_retry_interval")]
    pub schedule_retry_interval_ms: u64,
    /// Use Server-owned scheduling estimates for reservation only. Worker execution
    /// continues to use the RunSpec backend.resources limit.
    #[serde(default)]
    pub resource_estimate: bool,
    /// Compute and persist a shadow estimate while static resources still control fit.
    #[serde(default)]
    pub resource_shadow: bool,
}
fn default_schedule_retry_interval() -> u64 {
    500
}
impl Default for PlacementSettings {
    fn default() -> Self {
        Self {
            strategy: Default::default(),
            schedule_retry_interval_ms: 500,
            resource_estimate: false,
            resource_shadow: false,
        }
    }
}
impl DeploymentSettings {
    pub fn resolve_paths(&mut self, root: &std::path::Path) {
        use uenv_common::configuration::resolve;
        for path in [&mut self.database, &mut self.files] {
            resolve(root, path);
        }
        self.metadata.resolve_paths(root);
        if let Some(tls) = &mut self.tls {
            resolve(root, &mut tls.certificate);
            resolve(root, &mut tls.private_key);
        }
    }

    pub fn validate_unified(&self) -> Result<(), String> {
        if let Some(metrics) = &self.metrics
            && (!metrics.listen.ip().is_loopback() || metrics.listen == self.listen)
        {
            return Err("metrics.listen must be a separate loopback listener".into());
        }
        if self.scheduler.schedule_retry_interval_ms == 0 {
            return Err("scheduler.schedule_retry_interval_ms must be positive".into());
        }
        if self.scheduler.resource_estimate && !self.scheduler.resource_shadow {
            return Err("scheduler.resource_estimate requires scheduler.resource_shadow so gate observations continue".into());
        }
        crate::domain::model_service::ModelServiceCatalog::new(self.model_services.clone())
            .map_err(|error| error.code.to_owned())?;
        Ok(())
    }
}

/// Optional administrator endpoint; only a separate loopback listener is allowed.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MetricsSettings {
    pub listen: std::net::SocketAddr,
}

#[cfg(test)]
mod tests {
    use super::*;

    const YAML: &str = "# Local deployment\nlisten: '127.0.0.1:19100'\ndatabase: /tmp/server.db\nfiles: /tmp/files\nmetadata: {python: /usr/bin/python3, hub: {endpoint: http://127.0.0.1:19120, cache: /tmp/metadata}}\nepoch: 1\nqueue_capacity: 100\ntls: null\nscheduler:\n  schedule_retry_interval_ms: 250\n";

    #[test]
    fn yaml_and_legacy_json_preserve_types_and_validation() {
        let value: serde_json::Value = serde_yaml::from_str(YAML).unwrap();
        let json = serde_json::to_string(&value).unwrap();
        for input in [YAML, json.as_str()] {
            let config: DeploymentSettings = serde_yaml::from_str(input).unwrap();
            config.validate_unified().unwrap();
            assert_eq!(config.scheduler.schedule_retry_interval_ms, 250);
            assert!(config.tls.is_none());
        }
        for input in [
            format!("{YAML}typo: true\n"),
            format!("{YAML}clients: {{}}\n"),
            format!("{YAML}autoscaling: {{enabled: false}}\n"),
            format!("{YAML}deployment: null\n"),
            YAML.replace("epoch: 1", "epoch: invalid"),
        ] {
            assert!(serde_yaml::from_str::<DeploymentSettings>(&input).is_err());
        }
        let config: DeploymentSettings =
            serde_yaml::from_str(&YAML.replace("interval_ms: 250", "interval_ms: 0")).unwrap();
        assert!(config.validate_unified().is_err());
        let estimate = serde_yaml::from_str::<DeploymentSettings>(&YAML.replace(
            "schedule_retry_interval_ms: 250",
            "schedule_retry_interval_ms: 250\n  resource_estimate: true",
        ))
        .unwrap();
        assert!(estimate.validate_unified().is_err());
    }

    #[test]
    fn static_model_service_catalog_requires_unique_mappings_and_a_hard_bound() {
        let valid_yaml = format!(
            "{YAML}model_services:\n  - service_id: shared-vllm\n    endpoints:\n      - endpoint: https://models.example/v1\n        model_id: model-a\n    max_concurrent_requests: 16\n    exploration_safety_limit: 8\n"
        );
        let valid = serde_yaml::from_str::<DeploymentSettings>(&valid_yaml).unwrap();
        valid.validate_unified().unwrap();

        let missing_bound_yaml = valid_yaml
            .replace("    max_concurrent_requests: 16\n", "")
            .replace("    exploration_safety_limit: 8\n", "");
        let missing_bound =
            serde_yaml::from_str::<DeploymentSettings>(&missing_bound_yaml).unwrap();
        assert!(missing_bound.validate_unified().is_err());
    }
}
