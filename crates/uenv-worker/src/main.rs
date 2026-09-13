//! Worker serves only the unified WorkerService and runs installed components.
use serde::Deserialize;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeSet;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tonic::transport::Identity;
use tonic::transport::Server;
use tonic::transport::ServerTlsConfig;
use uenv_common::installation::InstalledCatalog;
use uenv_contracts::protocol as pb;
use uenv_worker::application::episode_service::WorkerEpisodeService;
use uenv_worker::application::managed_executor::ManagedExecutor;
use uenv_worker::application::managed_executor::RuntimeSettings;
use uenv_worker::infrastructure::repository::WorkerLedger;
use uenv_worker::interfaces::worker_grpc::WorkerGrpc;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    worker_id: String,
    listen: std::net::SocketAddr,
    endpoint: String,
    server_endpoint: String,
    database: PathBuf,
    files: PathBuf,
    catalog: PathBuf,
    token_file: PathBuf,
    dispatch_key_file: PathBuf,
    epoch: u64,
    capacity: u64,
    capabilities: BTreeSet<String>,
    resource_capacity: Value,
    runtime: RuntimeSettings,
    tls: Option<Tls>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Tls {
    certificate: PathBuf,
    private_key: PathBuf,
}
#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    if args.len() == 3 && args[1] == "--check-drained" {
        WorkerLedger::check_drained(std::path::Path::new(&args[2]))?;
        return Ok(());
    }
    if args.len() != 3 || args[1] != "--config" {
        eprintln!("Usage: uenv-worker --config <deployment.json>");
        std::process::exit(2);
    }
    let config: Config = serde_json::from_slice(&std::fs::read(&args[2])?)?;
    let _storage_access = uenv_common::storage::StorageAccess::service(&config.files)?;
    let termination = uenv_common::shutdown::signal()?;
    if !config.listen.ip().is_loopback() && config.tls.is_none() {
        return Err("Non-loopback Worker listeners require TLS".into());
    }
    let installation = InstalledCatalog::load(&config.catalog)?;
    let (schema, _) = installation.resolve()?;
    let schema = Arc::new(schema);
    config.runtime.prepare_packages().await?;
    let packages = config.runtime.verified_packages()?;
    // Never advertise a component the selected runtime cannot execute.
    for component in &installation.components {
        if component.roles.contains("backend") {
            match component.component["id"].as_str() {
                Some("backends/process") if !config.runtime.process_profiles.is_empty() => {}
                Some("backends/docker") if config.runtime.docker.is_some() => {}
                Some("backends/podman") if config.runtime.podman.is_some() => {}
                _ => return Err("Advertised backend has no installed role driver".into()),
            }
        }
        if component.roles.contains("environment")
            && !packages.iter().any(|p| {
                p.location.component == component.component
                    && p.manifest["entrypoints"].get("environment").is_some()
            })
        {
            return Err("Dataset installation path missing".into());
        }
        if component.roles.contains("agent")
            && !packages.iter().any(|p| {
                p.location.component == component.component
                    && p.manifest["entrypoints"].get("agent").is_some()
            })
        {
            return Err("Agent package missing".into());
        }
    }
    let registration = json!({"worker_id":config.worker_id,"endpoint":config.endpoint,"capacity":config.capacity,"capabilities":config.capabilities,"components":installation.components.iter().map(|c|c.component.clone()).collect::<Vec<_>>(),"resource_capacity":config.resource_capacity});
    let database_lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(config.database.with_extension("lock"))?;
    database_lock
        .try_lock()
        .map_err(|_| "Worker database is already owned by another process")?;
    let mut ledger = WorkerLedger::open(&config.database)?;
    let executor = Arc::new(ManagedExecutor {
        settings: config.runtime,
        schema: schema.clone(),
        schemas: installation.schemas,
        capabilities: config.capabilities,
        files: config.files.clone(),
    });
    for dispatch in ledger.unfinished()? {
        executor.recover(&dispatch["plan"])?;
    }
    let mut files = uenv_common::storage::LocalFileStore::open(&config.files)?;
    use uenv_common::ports::Clock;
    let recovered = uenv_worker::application::recovery::recover_interrupted(
        &mut ledger,
        &schema,
        &mut files,
        uenv_common::ports::SystemClock.unix_time_ms(),
        |_| Ok(()),
    )?;
    if recovered > 0 {
        eprintln!("Recovered {recovered} interrupted attempts without model execution");
    }
    let service = Arc::new(WorkerEpisodeService::new(
        schema.clone(),
        registration,
        config.epoch,
        std::fs::read(config.dispatch_key_file)?,
        ledger,
        config.files.clone(),
    )?);

    let (health, health_service) = tonic_health::server::health_reporter();
    let rpc = WorkerGrpc::new(
        service,
        schema,
        std::fs::read_to_string(config.token_file)?
            .trim()
            .to_owned(),
        executor.clone(),
    )?
    .with_health(health.clone());
    health
        .set_service_status(
            "uenv.v1.WorkerService",
            tonic_health::ServingStatus::Serving,
        )
        .await;
    let (shutdown, mut stop) = tokio::sync::watch::channel(false);
    let synchronizer = rpc.clone();
    let server_endpoint = config.server_endpoint.clone();
    let task = tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(2));
        loop {
            tokio::select! {
                _=stop.changed()=>break,
                _=interval.tick()=>if let Err(error)=synchronizer.synchronize(&config.server_endpoint).await{eprintln!("Worker synchronization: {} {}",error.code(),error.message());}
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
    let preparation_stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let prepare = executor.clone();
    let stop_preparing = preparation_stop.clone();
    let preparation = tokio::task::spawn_blocking(move || {
        if let Err(error) = prepare.prepare_resources(&stop_preparing) {
            eprintln!("Resource prewarm stopped: {}", error.code);
        }
    });
    let drain = rpc.clone();
    let (grace_started, mut grace) = tokio::sync::oneshot::channel();
    let result = {
        let mut serving = Box::pin(
            server
                .add_service(health_service)
                .add_service(pb::worker_service_server::WorkerServiceServer::new(rpc))
                .serve_with_shutdown(config.listen, async {
                    termination.await;
                    drain.begin_drain();
                    for name in ["", "uenv.v1.WorkerService"] {
                        health
                            .set_service_status(name, tonic_health::ServingStatus::NotServing)
                            .await;
                    }
                    let _ = grace_started.send(());
                }),
        );
        tokio::select! {
            result = &mut serving => result,
            _ = &mut grace => match tokio::time::timeout(Duration::from_secs(5), &mut serving).await {
                Ok(result) => result,
                Err(_) => {
                    eprintln!("Worker RPC drain deadline reached; continuing attempt cleanup and outbox reporting");
                    Ok(())
                }
            }
        }
    };
    preparation_stop.store(true, std::sync::atomic::Ordering::SeqCst);
    preparation.await?;
    drain.begin_drain();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(60);
    loop {
        drain.cancel_active()?;
        if !drain.has_unfinished()? {
            break;
        }
        if tokio::time::Instant::now() >= deadline {
            eprintln!("Worker drain timed out; unfinished records remain for recovery");
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    if let Err(error) = drain.synchronize(&server_endpoint).await {
        eprintln!(
            "Final report transmission deferred to restart: {}",
            error.code()
        );
    }
    let _ = shutdown.send(true);
    let _ = task.await;
    result?;
    Ok(())
}
