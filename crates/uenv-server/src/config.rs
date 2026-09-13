//! Strict deployment settings for the unified Server entrypoint.

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentSettings {
    pub image_resolver: Option<crate::infrastructure::image_resolver::ImageResolverSettings>,
    pub metrics: Option<MetricsSettings>,
    pub listen: std::net::SocketAddr,
    pub database: std::path::PathBuf,
    pub files: std::path::PathBuf,
    pub catalog: std::path::PathBuf,
    pub clients: std::collections::BTreeMap<String, String>,
    pub workers: std::collections::BTreeMap<String, String>,
    pub dispatch_key_file: std::path::PathBuf,
    pub epoch: u64,
    pub queue_capacity: usize,
    pub tls: Option<DeploymentTls>,
    #[serde(default)]
    pub scheduler: PlacementSettings,
    #[serde(default)]
    pub autoscaling: crate::domain::deployment::AutoscalingSettings,
    pub deployment: Option<crate::domain::deployment::DeploymentConfiguration>,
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
}
fn default_schedule_retry_interval() -> u64 {
    500
}
impl Default for PlacementSettings {
    fn default() -> Self {
        Self {
            strategy: Default::default(),
            schedule_retry_interval_ms: 500,
        }
    }
}
impl DeploymentSettings {
    pub fn validate_unified(&self) -> Result<(), String> {
        if let Some(settings) = &self.image_resolver {
            settings.validate().map_err(|e| e.code.to_string())?;
        }
        if let Some(metrics) = &self.metrics
            && (!metrics.listen.ip().is_loopback() || metrics.listen == self.listen)
        {
            return Err("metrics.listen must be a separate loopback listener".into());
        }
        crate::domain::deployment::validate(&self.autoscaling, self.deployment.as_ref())
            .map_err(|e| e.code.to_string())?;
        if self.scheduler.schedule_retry_interval_ms == 0 {
            return Err("scheduler.schedule_retry_interval_ms must be positive".into());
        }
        Ok(())
    }
}

/// Optional administrator endpoint; only a separate loopback listener is allowed.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MetricsSettings {
    pub listen: std::net::SocketAddr,
    pub token_file: std::path::PathBuf,
}
