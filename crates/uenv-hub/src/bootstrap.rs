//! Unified Hub application bootstrap.

use crate::SqliteStore;
use crate::application::state::AppState;
use crate::config::Config;
use crate::domain::models::NewToken;
use crate::infrastructure::db::DbConfig;
use crate::infrastructure::db::connect;
use crate::interfaces::ratelimit::RateLimiter;
use metrics_exporter_prometheus::PrometheusBuilder;
use metrics_exporter_prometheus::PrometheusHandle;
use std::sync::Arc;
use std::sync::OnceLock;
use uenv_contracts::hub_http::Role;

static METRICS_HANDLE: OnceLock<PrometheusHandle> = OnceLock::new();

/// Install the global Prometheus recorder exactly once and return its handle.
fn metrics_handle() -> PrometheusHandle {
    METRICS_HANDLE
        .get_or_init(|| {
            let builder = PrometheusBuilder::new();
            // `install_recorder` builds the recorder, sets it as global and
            // returns the render handle. If a recorder is already installed
            // (e.g. multiple test apps), fall back to a detached recorder.
            match builder.install_recorder() {
                Ok(handle) => handle,
                Err(_) => PrometheusBuilder::new().build_recorder().handle(),
            }
        })
        .clone()
}

/// Build the single authenticated registry, preserving its database and audit history.
pub async fn build_unified_state(config: Config) -> Result<AppState, Box<dyn std::error::Error>> {
    if !config.auth.require_token {
        return Err("Unified Hub requires token authentication".into());
    }
    // Resolve and validate secret files before opening/mutating the Hub store.
    let bootstrap_secret = config.auth.bootstrap_secret()?;
    let store = SqliteStore::new(
        connect(&DbConfig {
            url: config.database.url.clone(),
            max_connections: config.database.max_connections,
            create_if_missing: true,
        })
        .await?,
    );

    // Bootstrap: if requested and no tokens exist, create the admin token.
    if let Some(secret) = bootstrap_secret
        && store.token_count().await? == 0
    {
        store
            .create_token_with_secret(
                NewToken {
                    name: "bootstrap-admin".into(),
                    owner: Some("bootstrap".into()),
                    role: Role::Admin,
                    namespaces: vec!["*".into()],
                    expires_at: None,
                },
                &secret,
            )
            .await?;
        tracing::info!("bootstrapped admin token from configured secret source");
    }

    let rate_limiter = RateLimiter::new(
        config.rate_limit.enabled,
        config.rate_limit.requests_per_second,
        config.rate_limit.burst,
    );

    let registry = crate::application::registry::Registry::open(
        &store,
        &std::path::Path::new(&config.packages.artifact_dir).join("unified"),
    )
    .await?;
    Ok(AppState {
        registry: Arc::new(registry),
        store: Arc::new(store),
        config: Arc::new(config),
        metrics: Arc::new(metrics_handle()),
        rate_limiter: Arc::new(rate_limiter),
        started_at: crate::domain::models::now(),
        cpu_meter: Arc::new(crate::infrastructure::sysinfo::CpuMeter::new()),
    })
}
