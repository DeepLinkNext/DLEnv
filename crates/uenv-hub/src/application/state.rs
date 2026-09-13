//! Shared application state handed to every handler.

use crate::SqliteStore;
use crate::config::Config;
use crate::infrastructure::sysinfo::CpuMeter;
use crate::interfaces::ratelimit::RateLimiter;
use metrics_exporter_prometheus::PrometheusHandle;
use std::sync::Arc;

#[derive(Clone)]
pub struct AppState {
    pub registry: Arc<crate::application::registry::Registry>,
    pub store: Arc<SqliteStore>,
    pub config: Arc<Config>,
    pub metrics: Arc<PrometheusHandle>,
    pub rate_limiter: Arc<RateLimiter>,
    /// Unix epoch seconds at which this process finished starting up, used to
    /// report uptime in the overview.
    pub started_at: i64,
    /// Carries the previous `/proc/stat` reading between overview requests.
    pub cpu_meter: Arc<CpuMeter>,
}
