//! Default Server executable: only the unified uenv.v1 services are registered.
use crate::application::episode_service::EpisodeApplication;
use crate::infrastructure::sqlite_repository::SqliteEpisodeRepository;
use crate::interfaces::control_grpc::ControlGrpc;
use crate::interfaces::control_grpc::ControlPlane;
use crate::interfaces::episode_grpc::EpisodeGrpc;
use crate::interfaces::episode_grpc::PrincipalResolver;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::sync::Arc;
use std::time::Duration;
use tonic::Status;
use tonic::metadata::MetadataMap;
use tonic::transport::Identity;
use tonic::transport::Server;
use tonic::transport::ServerTlsConfig;
use uenv_common::catalog_loader::InstalledCatalog;
use uenv_contracts::auth;
use uenv_contracts::protocol as pb;

struct Clients(BTreeMap<String, String>);
impl PrincipalResolver for Clients {
    fn resolve(&self, metadata: &MetadataMap) -> Result<String, Status> {
        self.0
            .iter()
            .find_map(|(id, token)| auth::authenticate(metadata, token).ok().map(|_| id.clone()))
            .ok_or_else(|| Status::unauthenticated("CLIENT_IDENTITY_REQUIRED"))
    }
}
pub async fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    let maintenance = args
        .get(3)
        .is_some_and(|s| s == "--prune-expired-trajectories");
    let apply = args.get(4).is_some_and(|s| s == "--apply");
    let check = args.len() == 4 && args[3] == "--check-config";
    if args.get(1).is_none_or(|s| s != "--config")
        || !(args.len() == 3 || check || (maintenance && (args.len() == 4 || (apply && args.len() == 5))))
    {
        eprintln!(
            "Usage: uenv-server --config <deployment.json> [--check-config | --prune-expired-trajectories [--apply]]\nThis executable serves only the unified uenv.v1 protocol."
        );
        std::process::exit(2);
    }
    let config: crate::config::DeploymentSettings =
        serde_json::from_slice(&std::fs::read(&args[2])?)?;
    config.validate_unified()?;
    if check {
        println!("Configuration types and deployment constraints valid; files, credentials, runtime and cluster readiness not checked");
        return Ok(());
    }
    let repository = SqliteEpisodeRepository::open(&config.database, config.queue_capacity)?;
    if maintenance {
        use uenv_common::ports::Clock;
        let summary = crate::application::trajectory_retention::prune(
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
    let tokens: Vec<_> = config
        .clients
        .values()
        .chain(config.workers.values())
        .collect();
    if tokens.iter().any(|t| t.len() < 32)
        || tokens.iter().collect::<BTreeSet<_>>().len() != tokens.len()
    {
        return Err("Tokens must be distinct and at least 32 bytes".into());
    }
    let metrics_token = if let Some(settings) = &config.metrics {
        let token = std::fs::read_to_string(&settings.token_file)?
            .trim()
            .to_owned();
        if token.len() < 32 || tokens.contains(&&token) {
            return Err("Metrics token must be distinct and at least 32 bytes".into());
        }
        Some(token)
    } else {
        None
    };
    if config.queue_capacity == 0 {
        return Err("queue_capacity must be positive".into());
    }
    if !config.listen.ip().is_loopback() && config.tls.is_none() {
        return Err("Non-loopback listeners require TLS".into());
    }
    let installed = InstalledCatalog::load(&config.catalog)?;
    let (schema, catalog) = installed.resolve()?;
    let app = Arc::new(EpisodeApplication::new(
        Arc::new(schema),
        catalog,
        installed.dataset_catalog()?,
        installed.agent_profiles,
        repository,
        config.files,
    )?);
    let deployments: crate::domain::ports::SharedDeploymentRepository =
        Arc::new(std::sync::Mutex::new(Box::new(
            crate::infrastructure::sqlite_deployment_repository::SqliteDeploymentRepository::open(
                &config.database,
            )?,
        )));
    let control = Arc::new(
        ControlPlane::new(
            app.clone(),
            config.workers,
            std::fs::read(&config.dispatch_key_file)?,
            config.epoch,
            config.scheduler.strategy,
        )?
        .with_managed(deployments.clone()),
    );
    let autoscaler = if config.autoscaling.enabled {
        let deployment = config.deployment.clone().ok_or("deployment required")?;
        if deployments
            .lock()
            .map_err(|_| "deployment repository lock poisoned")?
            .instances()?
            .iter()
            .any(|worker| {
                worker.state != crate::domain::deployment::InstanceState::Stopped
                    && !worker.matches_provider(&deployment)
            })
        {
            return Err("active managed Workers use another deployment provider".into());
        }
        let worker = deployment.worker();
        let worker_catalog = InstalledCatalog::load(std::path::Path::new(
            worker.config["catalog"]
                .as_str()
                .ok_or("Worker catalog required")?,
        ))?;
        worker_catalog.resolve()?;
        let registration = serde_json::json!({"worker_id":"managed-template","endpoint":"http://127.0.0.1:1",
            "capacity":worker.config["capacity"],"capabilities":worker.config["capabilities"],
            "components":worker_catalog.components.iter().map(|c|c.component.clone()).collect::<Vec<_>>(),
            "datasets":worker_catalog.dataset_catalog()?.identities()?,
            "resource_capacity":worker.config["resource_capacity"]});
        app.schema.validate("WorkerRegistration", &registration)?;
        let provisioner: Arc<dyn crate::domain::ports::WorkerProvisioner> = match &deployment {
            crate::domain::deployment::DeploymentConfiguration::Systemd { .. } => Arc::new(
                crate::infrastructure::deployment::systemd_provisioner::SystemdWorkerProvisioner::new(&deployment)?,
            ),
            crate::domain::deployment::DeploymentConfiguration::Kubernetes { .. } => Arc::new(
                crate::infrastructure::deployment::kubernetes::KubernetesWorkerProvisioner::new(&deployment)?,
            ),
        };
        let manager = Arc::new(
            crate::application::deployment_manager::DeploymentManager::new(
                deployments,
                app.repository.clone(),
                provisioner,
                Arc::new(crate::infrastructure::worker_client::GrpcWorkerControl),
                app.changed.clone(),
                Arc::new(uenv_common::ports::SystemClock),
            ),
        );
        Some(crate::application::autoscaler::Autoscaler::new(
            config.autoscaling.clone(),
            deployment,
            registration,
            manager,
        ))
    } else {
        None
    };
    // Bind before starting background work so startup failures are explicit.
    let metrics = if let Some(settings) = config.metrics {
        Some((
            tokio::net::TcpListener::bind(settings.listen).await?,
            crate::interfaces::metrics_http::router(app.repository.clone(), metrics_token.unwrap()),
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
    let mut scaling_stop = signal.clone();
    let scaling = tokio::spawn(async move {
        let Some(autoscaler) = autoscaler else { return };
        let mut interval = tokio::time::interval(Duration::from_secs(1));
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                _=scaling_stop.changed()=>break,
                _=interval.tick()=>if let Err(error)=autoscaler.reconcile().await{eprintln!("Autoscaler: {}",error.code);}
            }
        }
    });
    let mut server = Server::builder();
    if let Some(tls) = config.tls {
        server = server.tls_config(ServerTlsConfig::new().identity(Identity::from_pem(
            std::fs::read(tls.certificate)?,
            std::fs::read(tls.private_key)?,
        )))?;
    }
    let (health, health_service) = tonic_health::server::health_reporter();
    for name in ["uenv.v1.EpisodeService", "uenv.v1.ControlPlaneService"] {
        health
            .set_service_status(name, tonic_health::ServingStatus::Serving)
            .await;
    }
    let (grace_started, mut grace) = tokio::sync::oneshot::channel();
    let result = {
        let mut serving = Box::pin(
            server
                .add_service(health_service)
                .add_service(pb::episode_service_server::EpisodeServiceServer::new(
                    EpisodeGrpc::new(app, Arc::new(Clients(config.clients))),
                ))
                .add_service(
                    pb::control_plane_service_server::ControlPlaneServiceServer::new(ControlGrpc(
                        control,
                    )),
                )
                .serve_with_shutdown(config.listen, async {
                    termination.await;
                    for name in ["", "uenv.v1.EpisodeService", "uenv.v1.ControlPlaneService"] {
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
    let _ = scaling.await;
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
