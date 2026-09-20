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
use uenv_common::catalog_loader::InstalledCatalog;
use uenv_contracts::protocol as pb;
use uenv_worker::application::coordinator::WorkerCoordinator;
use uenv_worker::application::episode_service::WorkerEpisodeService;
use uenv_worker::application::managed_executor::ManagedExecutor;
use uenv_worker::application::managed_executor::RuntimeSettings;
use uenv_worker::infrastructure::control_plane::ControlPlaneClient;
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
    if args.len() >= 2 && args[1] == "--backend-index" {
        let names = args[2..].iter().map(String::as_str).collect::<Vec<_>>();
        println!(
            "{}",
            uenv_worker::bootstrap::backend_index(&std::env::current_exe()?, &names)?
        );
        return Ok(());
    }
    let probe = args.last().is_some_and(|arg| arg == "--probe-runtime");
    let health_check = args.last().is_some_and(|arg| arg == "--check-health");
    let args = if probe || health_check {
        &args[..args.len() - 1]
    } else {
        &args[..]
    };
    if !matches!(args.len(), 3 | 5)
        || (health_check && args.len() != 3)
        || args[1] != "--config"
        || (args.len() == 5 && args[3] != "--delegate-cgroup")
    {
        eprintln!(
            "Usage: uenv-worker --backend-index [process docker podman] | --config <deployment.json> [--delegate-cgroup <control-resources-json>] [--probe-runtime]"
        );
        std::process::exit(2);
    }
    let mut raw_config: Value = serde_json::from_slice(&std::fs::read(&args[2])?)?;
    if args.len() == 5 {
        // Only the deployment launcher provides this bootstrap argument.
        // All execution thereafter uses the ordinary validated Worker config.
        let control: Value = serde_json::from_str(&args[4])?;
        let root = uenv_worker::bootstrap::current()?;
        let tasks =
            uenv_worker::bootstrap::initialize(&root, &control, &raw_config["resource_capacity"])?;
        uenv_worker::bootstrap::bind_runtime(&mut raw_config, &tasks)?;
    }
    let mut config: Config = serde_json::from_value(raw_config)?;
    if health_check {
        let mut endpoint = tonic::transport::Endpoint::from_shared(config.endpoint.clone())?
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(5));
        if config.endpoint.starts_with("https://") {
            endpoint = endpoint
                .tls_config(tonic::transport::ClientTlsConfig::new().with_native_roots())?;
        }
        let mut client =
            tonic_health::pb::health_client::HealthClient::new(endpoint.connect().await?);
        let status = client
            .check(tonic_health::pb::HealthCheckRequest {
                service: "uenv.v1.WorkerService".into(),
            })
            .await?
            .into_inner();
        if status.status != tonic_health::pb::health_check_response::ServingStatus::Serving as i32 {
            return Err("Worker is not serving; registration/recovery/drain is incomplete".into());
        }
        println!("{{\"worker_health\":\"serving\"}}");
        return Ok(());
    }
    if probe {
        uenv_worker::bootstrap::probe_runtime(&config.runtime)?;
        println!(
            "{{\"backend_isolation\":\"passed\",\"role_imports\":\"passed\",\"network\":\"passed\"}}"
        );
        return Ok(());
    }
    let _storage_access = uenv_common::storage::StorageAccess::service(&config.files)?;
    let termination = uenv_common::termination_signal::signal()?;
    if !config.listen.ip().is_loopback() && config.tls.is_none() {
        return Err("Non-loopback Worker listeners require TLS".into());
    }
    let installation = InstalledCatalog::load(&config.catalog)?;
    let (schema, _) = installation.resolve()?;
    let datasets = installation.dataset_catalog()?;
    for release in datasets.releases() {
        let component = &release.manifest["dataset_package"];
        if !config
            .runtime
            .component_packages
            .iter()
            .any(|p| &p.component == component)
        {
            config.runtime.component_packages.push(
                uenv_worker::application::package_installation::InstalledPackage {
                    component: component.clone(),
                    directory: PathBuf::from(format!(
                        "/opt/uenv/packages/{}",
                        component["digest"]
                            .as_str()
                            .unwrap()
                            .trim_start_matches("sha256:")
                    )),
                    native_profiles: Default::default(),
                },
            );
        }
    }
    for component in installation
        .components
        .iter()
        .filter(|c| c.roles.contains("environment"))
    {
        if !datasets
            .releases()
            .any(|d| d.manifest["dataset_package"] == component.component)
        {
            return Err("Dataset package requires its one-to-one data publication".into());
        }
    }
    let schema = Arc::new(schema);
    uenv_worker::application::package_installation::prepare_packages(
        &config.runtime.python,
        &config.runtime.platform_rootfs,
        &config.runtime.component_packages,
        config.runtime.hub.as_ref(),
    )
    .await?;
    let packages = uenv_worker::application::package_installation::verified_packages(
        &config.runtime.platform_rootfs,
        &config.runtime.component_packages,
    )?;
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
        if component.roles.contains("tool")
            && !packages.iter().any(|p| {
                p.tools
                    .iter()
                    .any(|t| t.implementation == component.component)
            })
        {
            return Err("Advertised tool package missing".into());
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
    let registration = json!({"worker_id":config.worker_id,"endpoint":config.endpoint,"capacity":config.capacity,"capabilities":config.capabilities,"components":installation.components.iter().map(|c|c.component.clone()).collect::<Vec<_>>(),"resource_capacity":config.resource_capacity,"datasets":datasets.identities()?});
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
    let backends = installation
        .components
        .iter()
        .filter(|c| c.roles.contains("backend"))
        .map(|c| c.component["id"].as_str().unwrap().to_owned())
        .collect::<Vec<_>>();
    let preparation = Arc::new(uenv_worker::application::prewarm::PrewarmManager::new(
        config.runtime.clone(),
        &datasets,
        &packages,
        &backends,
    )?);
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
        &uenv_worker::application::recovery::spool_directory(&config.files)?,
        uenv_common::ports::SystemClock.unix_time_ms(),
        |_| Ok(()),
    )?;
    if recovered > 0 {
        eprintln!("Recovered {recovered} interrupted attempts without model execution");
    }
    let preparation_stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let prepare = preparation.clone();
    let stop_preparing = preparation_stop.clone();
    let mut initial_preparation =
        tokio::task::spawn_blocking(move || prepare.prepare(&stop_preparing));
    tokio::pin!(termination);
    tokio::select! {
        result = &mut initial_preparation => { result??; }
        _ = &mut termination => {
            preparation_stop.store(true, std::sync::atomic::Ordering::SeqCst);
            let _ = initial_preparation.await;
            return Ok(());
        }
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
    let token = std::fs::read_to_string(config.token_file)?
        .trim()
        .to_owned();
    let control_plane = Arc::new(ControlPlaneClient::new(
        config.server_endpoint.clone(),
        token.clone(),
        schema.clone(),
    ));
    let coordinator = Arc::new(WorkerCoordinator::new(
        service,
        executor.clone(),
        control_plane,
        preparation.clone(),
    ));
    let rpc = WorkerGrpc::new(coordinator.clone(), schema, token)?.with_health(health.clone());
    health
        .set_service_status(
            "uenv.v1.WorkerService",
            tonic_health::ServingStatus::Serving,
        )
        .await;
    let (shutdown, mut stop) = tokio::sync::watch::channel(false);
    let synchronizer = coordinator.clone();
    let health_adapter = rpc.clone();
    let reporter = coordinator.clone();
    let mut report_stop = stop.clone();
    let report_task = tokio::spawn(async move {
        loop {
            tokio::select! {
                _ = report_stop.changed() => break,
                _ = async {
                    if let Err(error) = reporter.report_results().await {
                        eprintln!("Result delivery deferred: {} {}", error.code, error);
                    }
                    tokio::time::sleep(Duration::from_secs(2)).await;
                } => {}
            }
        }
    });
    let task = tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(2));
        loop {
            tokio::select! {
                _=stop.changed()=>break,
                _=interval.tick()=> {
                    if let Err(error)=synchronizer.synchronize().await { eprintln!("Worker synchronization: {} {}",error.code,error); }
                    if let Err(error)=health_adapter.update_health().await { eprintln!("Worker health: {}",error); }
                }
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
    let monitor = preparation.clone();
    let stop_preparing = preparation_stop.clone();
    let preparation_task = tokio::task::spawn_blocking(move || {
        while !stop_preparing.load(std::sync::atomic::Ordering::SeqCst) {
            for _ in 0..300 {
                if stop_preparing.load(std::sync::atomic::Ordering::SeqCst) {
                    return;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            if monitor.verify(&stop_preparing).is_err() {
                if let Err(error) = monitor.prepare(&stop_preparing) {
                    eprintln!("Resource repair failed: {}", error.code);
                    if !matches!(
                        error.code.as_str(),
                        "IMAGE_PREPARATION_FAILED" | "IMAGE_PREPARATION_TIMEOUT"
                    ) {
                        // Fixed-content, archive, platform and profile failures
                        // require operator repair. Leave admission withdrawn.
                        break;
                    }
                }
            }
        }
    });
    let drain = coordinator.clone();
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
    preparation_task.await?;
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
    if let Err(error) = tokio::time::timeout_at(deadline, async {
        drain.report_results().await?;
        drain.synchronize().await
    })
    .await
    .unwrap_or_else(|_| {
        Err(uenv_contracts::ControlError::new(
            "RESULT_DELIVERY_DEFERRED",
        ))
    }) {
        eprintln!(
            "Final report transmission deferred to restart: {}",
            error.code
        );
    }
    let _ = shutdown.send(true);
    let _ = task.await;
    let _ = report_task.await;
    result?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn delegated_template_becomes_a_valid_worker_config() {
        let mut config = json!({
            "worker_id":"managed-test", "listen":"0.0.0.0:19100", "endpoint":"https://worker:19100",
            "server_endpoint":"https://server:19100", "database":"/data/worker.db", "files":"/data/files",
            "catalog":"/etc/catalog.json", "token_file":"/secret/token", "dispatch_key_file":"/secret/dispatch",
            "epoch":1,"capacity":1,"capabilities":[],"resource_capacity":{},
            "runtime":{"python":"/usr/bin/python3", "role_python":"/usr/bin/python3", "platform_rootfs":"/runtime",
                "session_directory":"/data/sessions", "process_profiles":{"default":{"rootfs":"/task","bubblewrap":"/usr/bin/bwrap"}},
                "docker":{"executable":"/bin/docker","socket":"/run/docker.sock","bubblewrap":"/usr/bin/bwrap"},
                "podman":{"executable":"/bin/podman","bubblewrap":"/usr/bin/bwrap"}}
        });
        assert!(serde_json::from_value::<Config>(config.clone()).is_err());
        uenv_worker::bootstrap::bind_runtime(&mut config, std::path::Path::new("/delegated/tasks"))
            .unwrap();
        let config: Config = serde_json::from_value(config).unwrap();
        assert_eq!(
            config.runtime.process_profiles["default"].cgroup_parent,
            PathBuf::from("/delegated/tasks")
        );
        assert_eq!(
            config.runtime.docker.unwrap().cgroup_parent,
            PathBuf::from("/delegated/tasks")
        );
        assert_eq!(
            config.runtime.podman.unwrap().cgroup_parent,
            PathBuf::from("/delegated/tasks")
        );
    }
}
