//! Default Server executable: only the unified uenv.v1 services are registered.
use crate::application::episode_service::EpisodeApplication;
use crate::infrastructure::sqlite_repository::SqliteEpisodeRepository;
use crate::interfaces::control_grpc::ControlGrpc;
use crate::interfaces::control_grpc::ControlPlane;
use crate::interfaces::episode_grpc::EpisodeGrpc;
use std::sync::Arc;
use std::time::Duration;
use tonic::transport::Identity;
use tonic::transport::Server;
use tonic::transport::ServerTlsConfig;
use uenv_common::catalog_loader::InstalledCatalog;
use uenv_contracts::protocol as pb;

pub async fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    let maintenance = args
        .get(3)
        .is_some_and(|s| matches!(s.as_str(), "--prune-expired-trajectories" | "--prune-expired-results"));
    let apply = args.get(4).is_some_and(|s| s == "--apply");
    let check = args.len() == 4 && args[3] == "--check-config";
    if args.get(1).is_none_or(|s| s != "--config")
        || !(args.len() == 3
            || check
            || (maintenance && (args.len() == 4 || (apply && args.len() == 5))))
    {
        eprintln!(
            "Usage: uenv-server --config <deployment.yaml> [--check-config | --prune-expired-trajectories [--apply] | --prune-expired-results [--apply]]\nThis executable serves only the unified uenv.v1 protocol."
        );
        std::process::exit(2);
    }
    let mut config: crate::config::DeploymentSettings =
        serde_yaml::from_slice(&std::fs::read(&args[2])?)?;
    if let Some(root) = uenv_common::configuration::installation_root()? {
        config.resolve_paths(&root);
    }
    config.validate_unified()?;
    if check {
        println!(
            "Configuration types and deployment constraints valid; files, credentials, runtime and cluster readiness not checked"
        );
        return Ok(());
    }
    let repository = SqliteEpisodeRepository::open(&config.database, config.queue_capacity)?;
    if maintenance {
        use uenv_common::ports::Clock;
        let prune = if args[3] == "--prune-expired-results" { crate::application::trajectory_retention::prune_results } else { crate::application::trajectory_retention::prune };
        let summary = prune(
            &repository,
            &config.files,
            uenv_common::ports::SystemClock.unix_time_ms(),
            apply,
        )?;
        println!("{summary}");
        return Ok(());
    }
    let _storage_access = uenv_common::storage::StorageAccess::service(&config.files)?;
    use crate::domain::ports::EpisodeRepository;
    crate::infrastructure::storage_binding::bind_server(
        &_storage_access,
        &repository.storage_identity()?,
    )?;
    let termination = uenv_common::termination_signal::signal()?;
    if config.queue_capacity == 0 {
        return Err("queue_capacity must be positive".into());
    }
    let installed = InstalledCatalog::default();
    let (schema, catalog) = installed.resolve()?;
    let datasets = installed.dataset_catalog(&schema, &catalog)?;
    let app = Arc::new(
        EpisodeApplication::new(
            Arc::new(schema),
            catalog,
            datasets,
            installed.agent_profiles,
            repository,
            config.files,
        )?
        .with_metadata(config.metadata.clone()),
    );
    let control = Arc::new(ControlPlane::new(
        app.clone(),
        config.epoch,
        config.scheduler.strategy,
    )?);
    let management = Arc::new(
        crate::application::run_management::RunManagementApplication::new(
            app.schema.clone(),
            app.repository.clone(),
        ),
    );
    // Bind before starting background work so startup failures are explicit.
    let metrics = if let Some(settings) = config.metrics {
        Some((
            tokio::net::TcpListener::bind(settings.listen).await?,
            crate::interfaces::metrics_http::router(app.repository.clone()),
        ))
    } else {
        None
    };
    let (shutdown, signal) = tokio::sync::watch::channel(false);
    let mut metrics_stop = signal.clone();
    let mut metrics_task = tokio::spawn(async move {
        if let Some((listener, router)) = metrics {
            axum::serve(listener, router)
                .with_graceful_shutdown(async move {
                    let _ = metrics_stop.changed().await;
                })
                .await
        } else {
            Ok(())
        }
    });
    let scheduler = control.clone();
    let changed = app.changed.clone();
    let fallback_ms = config.scheduler.schedule_retry_interval_ms;
    let mut stop = signal.clone();
    let pump = tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_millis(fallback_ms));
        loop {
            let delay = scheduler
                .next_wakeup_delay()
                .unwrap_or(Duration::from_millis(fallback_ms));
            tokio::select! {
                _=tokio::time::sleep(delay)=>if let Err(error)=scheduler.tick().await{eprintln!("Scheduler deadline: {}",error.code());},
                _=stop.changed()=>break,
                _=interval.tick()=>if let Err(error)=scheduler.tick().await{eprintln!("Scheduler: {}",error.code());},
                _=changed.notified()=>if let Err(error)=scheduler.tick().await{eprintln!("Scheduler: {}",error.code());}
            }
        }
    });
    uenv_common::service_auth::validate()?;
    if std::env::var_os("UENV_SERVICE_AUTH_FILE").is_some() && config.tls.is_none() && !config.listen.ip().is_loopback() { return Err("SERVICE_AUTH_REQUIRES_TLS".into()); }
    let mut server = Server::builder();
    if let Some(tls) = config.tls {
        server = server.tls_config(ServerTlsConfig::new().identity(Identity::from_pem(
            std::fs::read(tls.certificate)?,
            std::fs::read(tls.private_key)?,
        )))?;
    }
    let (health, health_service) = tonic_health::server::health_reporter();
    for name in [
        "uenv.v1.EpisodeService",
        "uenv.v1.ControlPlaneService",
        "uenv.v1.RunManagementService",
    ] {
        health
            .set_service_status(name, tonic_health::ServingStatus::Serving)
            .await;
    }
    let (grace_started, mut grace) = tokio::sync::oneshot::channel();
    let result = {
        let mut serving = Box::pin(
            server
                .add_service(health_service)
                .add_service(
                    pb::run_management_service_server::RunManagementServiceServer::with_interceptor(
                        crate::interfaces::management_grpc::ManagementGrpc(management),
                        uenv_common::service_auth::Incoming("server.management"),
                    ),
                )
                .add_service(EpisodeGrpc::new(app).into_service())
                .add_service(
                    ControlGrpc(control).into_service(),
                )
                .serve_with_shutdown(config.listen, async {
                    termination.await;
                    for name in [
                        "",
                        "uenv.v1.EpisodeService",
                        "uenv.v1.ControlPlaneService",
                        "uenv.v1.RunManagementService",
                    ] {
                        health
                            .set_service_status(name, tonic_health::ServingStatus::NotServing)
                            .await;
                    }
                    let _ = shutdown.send(true);
                    let _ = grace_started.send(());
                }),
        );
        tokio::select! {
            result = &mut serving => result,
            _ = &mut grace => match tokio::time::timeout(Duration::from_secs(5), &mut serving).await {
                Ok(result) => result,
                Err(_) => {
                    // Health Watch is long-lived. Its client cannot postpone shutdown forever.
                    eprintln!("Server RPC drain deadline reached; persisted work remains recoverable");
                    Ok(())
                }
            }
        }
    };
    let _ = shutdown.send(true);
    let _ = pump.await;
    match tokio::time::timeout(Duration::from_secs(5), &mut metrics_task).await {
        Ok(result) => result??,
        Err(_) => {
            metrics_task.abort();
            let _ = metrics_task.await;
        }
    }
    result?;
    Ok(())
}
