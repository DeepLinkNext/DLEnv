//! `uenv-hub` entrypoint (S1): config loading, startup, graceful
//! shutdown.

use clap::Parser;
use std::net::SocketAddr;
use tracing_subscriber::EnvFilter;
use uenv_hub::build_unified_state;
use uenv_hub::config::Config;
use uenv_hub::interfaces::registry_http;

#[derive(Parser, Debug)]
#[command(name = "uenv-hub", version, about = "UEnvHub HTTP registry server")]
struct Cli {
    /// Path to a YAML config file (env vars with prefix UENV_HUB_ override it).
    #[arg(short, long, env = "UENV_HUB_CONFIG")]
    config: Option<String>,

    /// Override the listen address, e.g. 127.0.0.1:8080.
    #[arg(long)]
    bind: Option<String>,

    /// Parse configuration without opening storage or starting a listener.
    #[arg(long)]
    check_config: bool,

    /// Preview expired, unpublished managed images. Requires the Hub stopped.
    #[arg(long, conflicts_with="check_config")]
    prune_expired_images: bool,

    /// Apply the preview; Registry blob garbage collection remains Registry-owned.
    #[arg(long, requires="prune_expired_images")]
    apply: bool,
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();

    uenv_common::service_auth::validate()?;
    let cli = Cli::parse();
    let mut config = Config::load(cli.config.as_deref())?;
    if let Some(bind) = cli.bind
        && let Some((host, port)) = bind.rsplit_once(':')
    {
        config.server.host = host.to_string();
        if let Ok(p) = port.parse() {
            config.server.port = p;
        }
    }

    let addr: SocketAddr = config.bind_addr().parse()?;
    if std::env::var_os("UENV_SERVICE_AUTH_FILE").is_some() && config.tls.is_none() && !addr.ip().is_loopback() { return Err("SERVICE_AUTH_REQUIRES_TLS".into()); }
    if cli.check_config {
        println!("{{\"configuration\":\"valid\"}}");
        return Ok(());
    }
    if cli.prune_expired_images {
        println!("{}",uenv_hub::application::image_retention::prune(&config,cli.apply).await?);
        return Ok(());
    }
    let _ = rustls::crypto::ring::default_provider().install_default();
    let tls = if let Some(files) = &config.tls {
        Some(
            axum_server::tls_rustls::RustlsConfig::from_pem_file(
                &files.certificate,
                &files.private_key,
            )
            .await?,
        )
    } else {
        None
    };
    let state = build_unified_state(config).await?;
    let app = registry_http::router(state);

    if let Some(tls) = tls {
        let handle = axum_server::Handle::new();
        let shutdown = handle.clone();
        tokio::spawn(async move {
            shutdown_signal().await;
            shutdown.graceful_shutdown(Some(std::time::Duration::from_secs(30)));
        });
        tracing::info!(%addr, "uenv-hub HTTPS listening");
        axum_server::bind_rustls(addr, tls)
            .handle(handle)
            .serve(app.into_make_service_with_connect_info::<SocketAddr>())
            .await?;
        return Ok(());
    }
    let listener = tokio::net::TcpListener::bind(addr).await?;
    tracing::info!(%addr, "uenv-hub listening");

    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await?;

    tracing::info!("uenv-hub shut down");
    Ok(())
}

/// Wait for Ctrl-C or SIGTERM for graceful shutdown.
async fn shutdown_signal() {
    let ctrl_c = async {
        tokio::signal::ctrl_c()
            .await
            .expect("failed to install Ctrl-C handler");
    };

    #[cfg(unix)]
    let terminate = async {
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("failed to install SIGTERM handler")
            .recv()
            .await;
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}
