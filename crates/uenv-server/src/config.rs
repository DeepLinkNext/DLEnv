//! Strict deployment settings for the unified Server entrypoint.

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentSettings {
    pub metrics: Option<MetricsSettings>,
    /// Optional REST façade for instance-interaction sessions; `None` keeps
    /// the gRPC-only surface. See `interfaces::rest_facade`.
    #[serde(default)]
    pub rest: Option<RestSettings>,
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
    /// continues to use the RunSpec backend.resources limit. Estimates engage
    /// progressively per profile (acknowledged budget, then observed peaks,
    /// then trusted samples) with no manual rollout gate; setting this to
    /// false is the operator kill switch that forces static reservations.
    #[serde(default = "default_true")]
    pub resource_estimate: bool,
    /// Compute and persist shadow estimate observations for monitoring. The
    /// shadow gate no longer blocks placement; it is an alerting projection.
    #[serde(default = "default_true")]
    pub resource_shadow: bool,
    #[serde(default)]
    pub pressure_pause: bool,
    /// Fraction of registered `resource_capacity` held back for cold/provisional
    /// admissions while `resource_estimate` is on. Trusted / request_spec
    /// admissions omit this exploration discount; node guards still apply.
    #[serde(default = "default_exploration_reserve_ratio")]
    pub exploration_reserve_ratio: f64,
}
fn default_true() -> bool {
    true
}
fn default_exploration_reserve_ratio() -> f64 {
    0.15
}
fn default_schedule_retry_interval() -> u64 {
    500
}
impl Default for PlacementSettings {
    fn default() -> Self {
        Self {
            strategy: Default::default(),
            schedule_retry_interval_ms: 500,
            resource_estimate: true,
            resource_shadow: true,
            pressure_pause: false,
            exploration_reserve_ratio: 0.15,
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
        if let Some(rest) = &mut self.rest
            && let Some(map) = &mut rest.instance_image_map
        {
            if let Some(path) = &mut map.catalog_path {
                resolve(root, path);
            }
            if let Some(hub) = &mut map.hub
                && let Some(path) = &mut hub.token_file
            {
                resolve(root, path);
            }
        }
    }

    pub fn validate_unified(&self) -> Result<(), String> {
        if let Some(metrics) = &self.metrics
            && (!metrics.listen.ip().is_loopback() || metrics.listen == self.listen)
        {
            return Err("metrics.listen must be a separate loopback listener".into());
        }
        if let Some(rest) = &self.rest {
            if rest.listen == self.listen
                || self
                    .metrics
                    .as_ref()
                    .is_some_and(|m| m.listen == rest.listen)
            {
                return Err("rest.listen must be a separate listener".into());
            }
            if rest.tls && self.tls.is_none() {
                return Err("rest.tls requires the deployment tls certificate".into());
            }
            if let Some(base) = &rest.public_base_url
                && !(base.starts_with("https://") || base.starts_with("http://"))
            {
                return Err("rest.public_base_url must be an http(s) URL".into());
            }
            if let Some(map) = &rest.instance_image_map
                && map.enabled
            {
                if map.match_prefixes.is_empty() {
                    return Err(
                        "rest.instance_image_map.enabled requires non-empty match_prefixes".into(),
                    );
                }
                let on_miss = map.on_miss.as_deref().unwrap_or("reject");
                if crate::domain::instance_image_map::OnMiss::parse(on_miss).is_none() {
                    return Err(
                        "rest.instance_image_map.on_miss must be \"official\" or \"reject\"".into(),
                    );
                }
                let hub = map.hub.as_ref();
                let has_resolve = hub
                    .and_then(|h| h.resolve_url.as_ref())
                    .is_some_and(|url| !url.trim().is_empty());
                let has_ensure = hub
                    .and_then(|h| h.ensure_url.as_ref())
                    .is_some_and(|url| !url.trim().is_empty())
                    || has_resolve;
                let has_supply = map.catalog_path.is_some() || has_resolve || has_ensure;
                // reject needs a lookup/ensure source; official may rewrite without Hub.
                if on_miss == "reject" && !has_supply {
                    return Err(
                        "rest.instance_image_map.on_miss=reject requires catalog_path or hub.resolve_url/ensure_url"
                            .into(),
                    );
                }
            }
        }
        if self.scheduler.schedule_retry_interval_ms == 0 {
            return Err("scheduler.schedule_retry_interval_ms must be positive".into());
        }
        if self.scheduler.pressure_pause && !self.scheduler.resource_estimate {
            return Err("scheduler.pressure_pause requires resource_estimate".into());
        }
        if self.scheduler.resource_estimate && !self.scheduler.resource_shadow {
            return Err("scheduler.resource_estimate requires scheduler.resource_shadow so estimate observations continue".into());
        }
        if !(self.scheduler.exploration_reserve_ratio.is_finite()
            && self.scheduler.exploration_reserve_ratio >= 0.0
            && self.scheduler.exploration_reserve_ratio < 1.0)
        {
            return Err("scheduler.exploration_reserve_ratio must be in [0, 1)".into());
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

/// REST façade listener. A separate listener from the gRPC endpoint so the
/// HTTP surface can be enabled, TLS-terminated and firewalled independently.
#[derive(Clone, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RestSettings {
    pub listen: std::net::SocketAddr,
    /// Serve HTTPS with the deployment-level `tls` certificate. Required
    /// when service credentials are configured and the listener is not
    /// loopback (enforced at startup, mirroring the gRPC rule).
    #[serde(default)]
    pub tls: bool,
    /// Public base URL used to build the `url` field of environment bodies
    /// (for example `https://server.example:8778`). Without it, relative
    /// instance paths are returned.
    #[serde(default)]
    pub public_base_url: Option<String>,
    /// Defaults applied to gateway-shaped create requests that omit fields.
    #[serde(default)]
    pub defaults: RestDefaults,
    /// Optional inbound image dialect → Hub digest mapping for
    /// `instance_interaction`. Disabled unless `enabled: true`.
    #[serde(default)]
    pub instance_image_map: Option<InstanceImageMapSettings>,
}

/// Recognize external eval-registry image refs (pjlab namespaces etc.) and
/// resolve them via Hub DatasetImage (`registry_image@sha256`), or rewrite to
/// the official SWE image name when `on_miss` is `official`. See
/// `domain::instance_image_map`.
#[derive(Clone, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstanceImageMapSettings {
    #[serde(default)]
    pub enabled: bool,
    /// Refs starting with any of these prefixes enter mapping. SWE dialect
    /// tags rewrite to the official Hub key; other `{benchmark}:{tag}` refs
    /// under a matched prefix try Hub lookup by several candidate keys.
    /// Empty prefixes mean SWE tag-only matching (no generic benchmark path).
    #[serde(default)]
    pub match_prefixes: Vec<String>,
    #[serde(default)]
    pub tag_pattern: Option<String>,
    #[serde(default)]
    pub official_image_template: Option<String>,
    #[serde(default = "default_true")]
    pub require_digest: bool,
    /// `official` | `reject`. When structure hits but catalog/Hub miss:
    /// rewrite to official image name, or fail create. Default `reject`.
    #[serde(default)]
    pub on_miss: Option<String>,
    #[serde(default)]
    pub hub: Option<InstanceImageMapHubSettings>,
    /// Transitional DatasetImage catalog JSON (array or `{images:[…]}`).
    #[serde(default)]
    pub catalog_path: Option<std::path::PathBuf>,
}

#[derive(Clone, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstanceImageMapHubSettings {
    /// Full URL to Hub `POST /api/v1/images/resolve`.
    #[serde(default)]
    pub resolve_url: Option<String>,
    /// Full URL to Hub `POST /api/v1/images/ensure`. When omitted but
    /// `resolve_url` ends with `/images/resolve`, Server derives `/images/ensure`.
    #[serde(default)]
    pub ensure_url: Option<String>,
    #[serde(default)]
    pub platform: Option<String>,
    /// Optional bearer token file (Hub admin / service token).
    #[serde(default)]
    pub token_file: Option<std::path::PathBuf>,
    /// Optional PEM CA for Hub HTTPS (Hub deployment CA; may differ from Server TLS CA).
    #[serde(default)]
    pub ca_file: Option<std::path::PathBuf>,
}

/// Defaults for gateway-shaped REST creates. Fields stay unset when the
/// deployment does not serve that shape; a create that needs a missing
/// default is rejected with the field name instead of inventing a value.
#[derive(Clone, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RestDefaults {
    #[serde(default)]
    pub project: Option<String>,
    #[serde(default)]
    pub credential_ref: Option<String>,
    #[serde(default)]
    pub network_policy: Option<String>,
    #[serde(default)]
    pub resources: RestInstanceResources,
    #[serde(default)]
    pub finalize_reserve_ms: Option<u64>,
    #[serde(default)]
    pub purpose: Option<String>,
}

#[derive(Clone, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RestInstanceResources {
    #[serde(default)]
    pub cpu_cores: Option<u64>,
    #[serde(default)]
    pub memory_bytes: Option<u64>,
    #[serde(default)]
    pub process_limit: Option<u64>,
    #[serde(default)]
    pub disk_bytes: Option<u64>,
}

impl RestInstanceResources {
    pub fn to_json(&self) -> serde_json::Map<String, serde_json::Value> {
        let mut map = serde_json::Map::new();
        for (key, value) in [
            ("cpu_cores", self.cpu_cores),
            ("memory_bytes", self.memory_bytes),
            ("process_limit", self.process_limit),
            ("disk_bytes", self.disk_bytes),
        ] {
            if let Some(value) = value {
                map.insert(key.to_owned(), serde_json::json!(value));
            }
        }
        map
    }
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
        // Estimates require shadow observations; with shadow explicitly off
        // the combination stays invalid (both default on otherwise).
        let estimate = serde_yaml::from_str::<DeploymentSettings>(&YAML.replace(
            "schedule_retry_interval_ms: 250",
            "schedule_retry_interval_ms: 250\n  resource_estimate: true\n  resource_shadow: false",
        ))
        .unwrap();
        assert!(estimate.validate_unified().is_err());
        // Defaults: progressive estimates and shadow observations are on.
        let defaults: DeploymentSettings = serde_yaml::from_str(YAML).unwrap();
        assert!(defaults.scheduler.resource_estimate);
        assert!(defaults.scheduler.resource_shadow);
        assert_eq!(defaults.scheduler.exploration_reserve_ratio, 0.15);
        let bad_ratio = serde_yaml::from_str::<DeploymentSettings>(&YAML.replace(
            "schedule_retry_interval_ms: 250",
            "schedule_retry_interval_ms: 250\n  exploration_reserve_ratio: 1.0",
        ))
        .unwrap();
        assert!(bad_ratio.validate_unified().is_err());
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
