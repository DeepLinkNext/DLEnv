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
    components: uenv_common::catalog_loader::ComponentSelection,
    hub: Option<uenv_common::catalog_loader::HubSource>,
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

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    if matches!(args.len(), 3 | 4) && args[1] == "--control-resources" {
        let capacity = args[2].parse()?;
        let control = if args.len() == 4 {
            uenv_worker::bootstrap::control_resources_with_workspace(capacity, args[3].parse()?)?
        } else {
            uenv_worker::bootstrap::control_resources(capacity)?
        };
        println!("{control}");
        return Ok(());
    }
    let prune = args.get(3).is_some_and(|v| v == "--prune-checkpoints");
    let apply = prune && args.get(4).is_some_and(|v| v == "--apply");
    if prune && (args.len() != 4 + usize::from(apply) || args[1] != "--config") {
        return Err("Usage: uenv-worker --config <file> --prune-checkpoints [--apply]".into());
    }
    let args = if prune { &args[..3] } else { &args[..] };
    let cleanup_episode = if args.len() >= 5 && args[args.len() - 2] == "--recover-cleanup" {
        Some(args.last().unwrap().clone())
    } else {
        None
    };
    let args = if cleanup_episode.is_some() {
        &args[..args.len() - 2]
    } else {
        &args[..]
    };
    let check_config = args.last().is_some_and(|arg| arg == "--check-config");
    let probe = args.last().is_some_and(|arg| arg == "--probe-runtime");
    let health_check = args.last().is_some_and(|arg| arg == "--check-health");
    let args = if probe || health_check || check_config {
        &args[..args.len() - 1]
    } else {
        &args[..]
    };
    if !matches!(args.len(), 3 | 4 | 5)
        || ((health_check || check_config || cleanup_episode.is_some()) && args.len() != 3)
        || (cleanup_episode.is_some() && (health_check || probe || check_config))
        || args[1] != "--config"
        || (args.len() >= 4 && args[3] != "--delegate-cgroup")
    {
        eprintln!(
            "Usage: uenv-worker --config <deployment.yaml|-> [--delegate-cgroup] [--probe-runtime | --check-health | --check-config | --recover-cleanup <episode-id> | --prune-checkpoints [--apply]]"
        );
        std::process::exit(2);
    }
    let bytes = if args[2] == "-" {
        use std::io::Read;
        let mut bytes = Vec::new();
        std::io::stdin()
            .take(16 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() > 16 * 1024 * 1024 {
            return Err("Worker configuration exceeds 16 MiB".into());
        }
        bytes
    } else {
        std::fs::read(&args[2])?
    };
    let mut raw_config: Value = serde_yaml::from_slice(&bytes)?;
    let capacity = raw_config["capacity"]
        .as_u64()
        .ok_or("Worker capacity must be positive")?;
    let disk_bytes = raw_config["resource_capacity"]["disk_bytes"]
        .as_u64()
        .ok_or("Worker disk capacity must be positive")?;
    let control = uenv_worker::bootstrap::control_resources_with_workspace(capacity, disk_bytes)?;
    if args.len() >= 4 {
        // Older installed launchers supply a JSON budget. Keep accepting the
        // argument for upgrades; configuration capacity is the current owner.
        if args.len() == 5 {
            let _: Value = serde_json::from_str(&args[4])?;
        }
        // Only the deployment launcher provides this bootstrap argument.
        // All execution thereafter uses the ordinary validated Worker config.
        let root = uenv_worker::bootstrap::current()?;
        let tasks =
            uenv_worker::bootstrap::initialize(&root, &control, &raw_config["resource_capacity"])?;
        uenv_worker::bootstrap::bind_runtime(&mut raw_config, &tasks)?;
    }
    let mut config: Config = serde_json::from_value(raw_config)?;
    if let Some(root) = uenv_common::configuration::installation_root()? {
        use uenv_common::configuration::resolve;
        for path in [&mut config.database, &mut config.files] {
            resolve(&root, path);
        }
        if let Some(tls) = &mut config.tls {
            resolve(&root, &mut tls.certificate);
            resolve(&root, &mut tls.private_key);
        }
        config.runtime.resolve_paths(&root);
    }
    if prune {
        let report = uenv_worker::application::checkpoint::prune_checkpoints(
            &config.database,
            &config.files,
            apply,
        )?;
        println!("{report}");
        return Ok(());
    }
    if let Some(episode_id) = cleanup_episode {
        // Administrative cleanup does not serve, install packages or take the
        // daemon's database ownership lock. Only terminal, exhausted attempts
        // may be recovered; the live coordinator confirms them to Server.
        // Serialize operator commands separately from the serving Worker.
        let lock = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(config.database.with_extension("cleanup.lock"))?;
        lock.try_lock()
            .map_err(|_| "Worker cleanup recovery is already in progress")?;
        config.runtime.dataset_selections = config.components.datasets;
        let executor = ManagedExecutor {
            settings: config.runtime,
            schema: Arc::new(uenv_contracts::ContractSchema::bundled()),
            capabilities: config.capabilities,
            files: config.files,
            model_admission: Arc::new(std::sync::RwLock::new(None)),
            checkpoints: None,
        };
        let mut ledger = WorkerLedger::open(&config.database)?;
        let receipt = uenv_worker::application::recovery::recover_exhausted_cleanup(
            &mut ledger,
            &episode_id,
            |plan| executor.recover(plan),
        )?;
        println!("{receipt}");
        return Ok(());
    }
    // Build the runtime after cgroup delegation, using the daemon CPU budget
    // instead of creating one Tokio thread per physical host CPU.
    let threads = control["cpu_cores"].as_u64().unwrap() as usize;
    // Leave process slots for RPC/control threads and short-lived helpers.
    // Bound the pool by the enforced daemon budget, not legacy episode slots.
    let blocking_threads = control["process_limit"]
        .as_u64()
        .unwrap()
        .saturating_sub(64 + threads as u64)
        .clamp(1, 512) as usize;
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(threads)
        // Blocking execution is admitted by Server resources, independently of
        // the optional legacy slot capacity. Tokio's bounded execution pool
        // remains a control-plane thread safeguard, not a workload slot gate.
        .max_blocking_threads(blocking_threads)
        .enable_all()
        .build()?
        .block_on(serve(config, health_check, check_config, probe))
}

async fn serve(
    mut config: Config,
    health_check: bool,
    check_config: bool,
    probe: bool,
) -> Result<(), Box<dyn std::error::Error>> {
    if health_check {
        let endpoint = uenv_common::configuration::grpc_endpoint(config.endpoint.clone())
            .map_err(|e| std::io::Error::other(e.to_string()))?
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(5));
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
    if !config.runtime.process_profiles.is_empty()
        || config.runtime.default_process_profile.is_some()
    {
        config.runtime.default_process()?;
    }
    let mut names = vec![];
    if !config.runtime.process_profiles.is_empty() {
        names.push("process");
    }
    if config.runtime.docker.is_some() {
        names.push("docker");
    }
    if config.runtime.podman.is_some() {
        names.push("podman");
    }
    // Local instance sessions reuse the Docker engine; the legacy remote
    // env-gateway adapter is only probed when explicitly selected.
    if uenv_worker::application::episode_service::env_gateway_capability_enabled() {
        names.push("env-gateway");
    }
    for dataset in &config.components.datasets {
        if !dataset
            .process_profiles
            .iter()
            .all(|id| config.runtime.process_profiles.contains_key(id))
        {
            return Err("Dataset selects an undefined Process profile".into());
        }
    }
    config.runtime.dataset_selections = config.components.datasets.clone();
    if check_config {
        if config.capacity == 0 {
            return Err("Worker capacity must be positive".into());
        }
        println!("{{\"configuration\":\"valid\"}}");
        return Ok(());
    }
    let backend = InstalledCatalog::builtin_backends(&names)?;
    let _storage_access = if probe {
        None
    } else {
        Some(uenv_common::storage::StorageAccess::service(&config.files)?)
    };
    // Own the node before preparing components; a second process cannot mutate
    // this Worker's package cache while an existing process still runs tasks.
    let _database_lock = if probe {
        None
    } else {
        let file = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(config.database.with_extension("lock"))?;
        file.try_lock()
            .map_err(|_| "Worker database is already owned by another process")?;
        Some(file)
    };
    uenv_worker::bootstrap::recover_probes(&config.runtime)?;
    let metadata = if probe {
        uenv_common::catalog_loader::metadata_request(
            &config.runtime.python,
            &json!({
                "operation":"installed", "components":config.components,
                "rootfs":config.runtime.platform_rootfs, "backend":backend, "hub":config.hub,
            }),
        )?
    } else {
        json!({"metadata":backend,"packages":[],"images":[]})
    };
    let installation: InstalledCatalog = serde_json::from_value(metadata["metadata"].clone())?;
    config.runtime.component_packages = serde_json::from_value(metadata["packages"].clone())?;
    let images: Vec<uenv_runtime::images::PreparedImage> =
        serde_json::from_value(metadata["images"].clone())?;
    for image in images {
        if let Some(existing) = config
            .runtime
            .prepared_images
            .iter_mut()
            .find(|entry| entry.backend_id == image.backend_id && entry.image == image.image)
        {
            if existing.registry_image.is_some() && existing.registry_image != image.registry_image
            {
                return Err("Conflicting configured and published Registry image sources".into());
            }
            existing.registry_image = image.registry_image;
        } else {
            config.runtime.prepared_images.push(image);
        }
    }
    if probe {
        uenv_worker::bootstrap::probe_runtime(&config.runtime)?;
        println!(
            "{}",
            json!({
                "backend_isolation":"passed", "role_imports":"passed", "network":"passed",
                "components": config.runtime.component_packages.iter().map(|package| json!({
                    "component":package.component, "package_installed":true, "role_load_checked":true,
                })).collect::<Vec<_>>(),
                "registration_components":installation.components.iter().map(|item| &item.component).collect::<Vec<_>>(),
            })
        );
        return Ok(());
    }
    uenv_worker::bootstrap::probe_components(&config.runtime)?;
    let termination = uenv_common::termination_signal::signal()?;
    let (schema, components) = installation.resolve()?;
    let datasets = installation.dataset_catalog(&schema, &components)?;
    let schema = Arc::new(schema);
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
                // EnvGateway is an execution-plane adapter.  It deliberately
                // has no local container/cgroup driver; instance sessions are
                // admitted by the instance supervisor and use the gateway
                // credential store instead of ManagedExecutor.
                Some("backends/env-gateway") => {}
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
    // Instance placement capabilities are derived from the actual provider
    // configuration, never from the free-form deployment capability list.
    // Server instance plans require `local_instance.v1` (local Docker).
    let mut advertised_capabilities = config.capabilities.clone();
    advertised_capabilities.insert("resource_admission.v1".to_owned());
    advertised_capabilities.insert("resource_admission.v2".to_owned());
    advertised_capabilities.insert("resource_observation.v1".to_owned());
    advertised_capabilities.insert("phase_memory.v1".to_owned());
    // Portable checkpoint v2 and attempt/lease-fenced PauseEpisode wire format.
    advertised_capabilities.insert("checkpoint.v2".to_owned());
    advertised_capabilities.insert("checkpoint_pressure.v1".to_owned());
    if uenv_worker::application::episode_service::local_instance_capability_enabled(
        config.runtime.docker.is_some(),
    ) {
        advertised_capabilities.insert("local_instance.v1".to_owned());
    }
    if uenv_worker::application::episode_service::env_gateway_capability_enabled() {
        advertised_capabilities.insert("env_gateway.v1".to_owned());
    }
    let instance_id = format!(
        "{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    );
    let registration = json!({"workspace_memory_accounting":"task_cgroup_v1","instance_id":instance_id,"preparation_slots":config.runtime.preparation.concurrency,"worker_id":config.worker_id,"endpoint":config.endpoint,"capacity":config.capacity,"capabilities":advertised_capabilities,"components":installation.components.iter().map(|c|c.component.clone()).collect::<Vec<_>>(),"resource_capacity":config.resource_capacity,"datasets":datasets.identities()?});
    let mut ledger = WorkerLedger::open(&config.database)?;
    if let Some(access) = &_storage_access {
        uenv_worker::infrastructure::storage_binding::bind_worker(
            access,
            &ledger.storage_identity()?,
        )?;
    }
    let preparation = Arc::new(uenv_worker::application::prewarm::PrewarmManager::new(
        config.runtime.clone(),
        config.hub.clone(),
        backend,
        &config.database,
    )?);
    preparation.restore_native_bindings(&ledger.native_bindings()?)?;
    let checkpoints = uenv_worker::application::checkpoint::CheckpointStore::open(
        &config.database.with_file_name("checkpoints.db"),
        &config.files,
    )?;
    let executor = Arc::new(ManagedExecutor {
        settings: config.runtime,
        schema: schema.clone(),
        capabilities: config.capabilities,
        files: config.files.clone(),
        model_admission: Arc::new(std::sync::RwLock::new(None)),
        checkpoints: Some(checkpoints.clone()),
    });
    // Partition interrupted attempts: resumable checkpoints restore their
    // owned workspace into a clean backend after the
    // coordinator is up; unknown-operation attempts are closed out with an
    // explicit non-retryable code instead of blindly re-running side effects;
    // everything else keeps the existing restart recovery.
    let mut resumable: Vec<(Value, Value)> = Vec::new();
    let mut blocked: Vec<(Value, uenv_contracts::ControlError)> = Vec::new();
    let mut remaining: Vec<Value> = Vec::new();
    for dispatch in ledger.unfinished()? {
        if dispatch["plan"]["execution_kind"] == "instance_interaction" {
            remaining.push(dispatch);
            continue;
        }
        let episode_id = dispatch["plan"]["episode_id"]
            .as_str()
            .unwrap_or_default()
            .to_owned();
        match checkpoints.resume_candidate(&episode_id) {
            Ok(Some(candidate))
                if checkpoints
                    .unknown_operations(&episode_id, &candidate.epoch)?
                    .is_empty() =>
            {
                // A checkpoint contains a consistent workspace snapshot.
                // Reap the old owned processes/mounts before opening the same
                // stable attempt identity; never leave the old writers alive.
                executor.recover(&dispatch["plan"])?;
                resumable.push((
                    dispatch,
                    json!({"manifest": candidate.manifest, "state": candidate.state}),
                ));
            }
            Ok(Some(_)) => blocked.push((
                dispatch,
                uenv_contracts::ControlError::new("CHECKPOINT_OPERATION_UNKNOWN"),
            )),
            Err(error) => blocked.push((dispatch, error)),
            Ok(None) => remaining.push(dispatch),
        }
    }
    for dispatch in &remaining {
        // Instance sessions are reconciled by recover_interrupted (orphan /
        // WORKER_RESTART). ManagedExecutor.recover expects dataset/agent plans.
        if dispatch["plan"]["execution_kind"] == "instance_interaction" {
            continue;
        }
        executor.recover(&dispatch["plan"])?;
    }
    let mut files = uenv_common::storage::LocalFileStore::open(&config.files)?;
    use uenv_common::ports::Clock;
    let now = uenv_common::ports::SystemClock.unix_time_ms();
    for (dispatch, failure) in &blocked {
        let selected_schema = ledger.execution_schema(&dispatch["plan"], &schema)?;
        let result = uenv_worker::application::recovery::recover_claimed_attempt(
            &selected_schema,
            &mut files,
            &uenv_worker::application::recovery::spool_directory(&config.files)?,
            dispatch,
            now,
            uenv_contracts::ControlError::new(&failure.code),
            |plan| executor.recover(plan),
        )?;
        ledger.finish(&result, &selected_schema)?;
        eprintln!(
            "Checkpoint resume blocked for {}: {}",
            dispatch["plan"]["episode_id"], failure.code
        );
    }
    let skip_episodes: std::collections::BTreeSet<String> = resumable
        .iter()
        .map(|(dispatch, _)| {
            dispatch["plan"]["episode_id"]
                .as_str()
                .unwrap_or_default()
                .to_owned()
        })
        .collect();
    let recovered = uenv_worker::application::recovery::recover_interrupted(
        &mut ledger,
        &schema,
        &mut files,
        &uenv_worker::application::recovery::spool_directory(&config.files)?,
        now,
        &skip_episodes,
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
    let mut episode_service = WorkerEpisodeService::new(
        schema.clone(),
        registration,
        config.epoch,
        ledger,
        config.files.clone(),
    )?
    .with_checkpoint_store(checkpoints.clone())
    .with_memory_observer(Arc::new(
        uenv_worker::application::available_resources::MemoryObserver::new(
            executor.settings.clone(),
        ),
    ));
    if let Some(docker) = &executor.settings.docker {
        episode_service =
            episode_service.with_local_docker(uenv_runtime::local_instance::LocalDockerConfig {
                executable: docker.executable.clone(),
                socket: docker.socket.clone(),
                isolation: uenv_runtime::backends::HostIsolation {
                    bubblewrap: docker.bubblewrap.clone(),
                    cgroup_parent: docker.cgroup_parent.clone(),
                },
                session_directory: executor.settings.session_directory.clone(),
                internet_network: docker
                    .internet_network
                    .clone()
                    .unwrap_or_default(),
            });
    }
    let service = Arc::new(episode_service);

    let (health, health_service) = tonic_health::server::health_reporter();
    let control_plane = Arc::new(ControlPlaneClient::new(
        config.server_endpoint.clone(),
        config.worker_id.clone(),
        schema.clone(),
    ));
    *executor
        .model_admission
        .write()
        .unwrap_or_else(|e| e.into_inner()) = Some(control_plane.clone());
    let coordinator = Arc::new(WorkerCoordinator::new(
        service,
        executor.clone(),
        control_plane.clone(),
        preparation.clone(),
    ));
    // Resume checkpointed attempts interrupted by the previous process. The
    // Server still holds their original lease; results are fenced by it.
    coordinator.recover_interrupted(resumable)?;
    let rpc = WorkerGrpc::new(coordinator.clone(), schema).with_health(health.clone());
    health
        .set_service_status(
            "uenv.v1.WorkerService",
            tonic_health::ServingStatus::NotServing,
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
                        // New completions must not bypass the retry backoff.
                        tokio::time::sleep(Duration::from_secs(2)).await;
                    } else {
                        tokio::select! {
                            _ = reporter.wait_for_results() => {},
                            // Also replay recovered outbox rows without a live notification.
                            _ = tokio::time::sleep(Duration::from_secs(2)) => {},
                        }
                    }
                } => {}
            }
        }
    });
    let startup_manager = preparation.clone();
    let startup_coordinator = coordinator.clone();
    let startup_stop = preparation_stop.clone();
    let startup_components = config.components.clone();
    let startup_worker = config.worker_id.clone();
    let startup_instance = instance_id.clone();
    let startup_task = tokio::spawn(async move {
        while !startup_stop.load(std::sync::atomic::Ordering::SeqCst) {
            if startup_coordinator.is_serving().unwrap_or(false) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        let stop = startup_stop.clone();
        let selections = tokio::task::spawn_blocking(move || {
            startup_manager.startup_selections(&startup_components, &stop)
        })
        .await;
        let selections = match selections {
            Ok(Ok(items)) => items,
            _ => {
                eprintln!("Startup warmup metadata unavailable; task demand remains enabled");
                return;
            }
        };
        for batch in selections.chunks(128) {
            let request = json!({"intent_id":format!("startup-{}-{}",startup_instance,&uenv_contracts::digest(&json!(batch)).unwrap()[7..]),"worker_ids":[startup_worker],"selections":batch});
            while !startup_stop.load(std::sync::atomic::Ordering::SeqCst) {
                match control_plane.warm_resources(&request).await {
                    Ok(()) => break,
                    Err(error) => eprintln!("Startup warmup submission deferred: {}", error.code),
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        }
    });
    let task = tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(1));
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
    uenv_common::service_auth::validate()?;
    if std::env::var_os("UENV_SERVICE_AUTH_FILE").is_some()
        && config.tls.is_none()
        && !config.listen.ip().is_loopback()
    {
        return Err("SERVICE_AUTH_REQUIRES_TLS".into());
    }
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
            if let Err(error) = monitor.verify(&stop_preparing) {
                eprintln!("Platform readiness: {}", error.code);
            }
            if let Err(error) = monitor.maintain_cache() {
                // Resource pressure does not withdraw unrelated ready work.
                eprintln!("Preparation cache: {}", error.code);
            }
        }
    });
    let drain = coordinator.clone();
    let (grace_started, mut grace) = tokio::sync::oneshot::channel();
    let result = {
        let mut serving = Box::pin(
            server
                .add_service(health_service)
                .add_service(tonic::service::interceptor::InterceptedService::new(
                    pb::worker_service_server::WorkerServiceServer::new(rpc)
                        // Capsule toolchain uploads exceed the historical 2 MiB
                        // cap. tonic needs a finite usize; 4 GiB is the open
                        // operational ceiling shared with Server/local_instance.
                        .max_decoding_message_size(4 * 1024 * 1024 * 1024)
                        .max_encoding_message_size(4 * 1024 * 1024 * 1024),
                    uenv_common::service_auth::Incoming("worker.dispatch"),
                ))
                .serve_with_shutdown(config.listen, async {
                    termination.await;
                    drain.begin_drain();
                    for name in ["", "uenv.v1.WorkerService"] {
                        health
                            .set_service_status(name, tonic_health::ServingStatus::NotServing)
                            .await;
                    }
                    // Keep heartbeats and result delivery alive while draining.
                    // Bound the wait: stuck orphans/cleanups must not block exit.
                    let drain_deadline =
                        tokio::time::Instant::now() + Duration::from_secs(120);
                    let mut ticks = 0u64;
                    let mut cancelled = false;
                    loop {
                        match drain.is_drained() {
                            Ok(true) => break,
                            Ok(false) => {}
                            Err(error) => eprintln!("Worker drain check: {error}"),
                        }
                        if tokio::time::Instant::now() >= drain_deadline {
                            eprintln!(
                                "Worker drain deadline reached; cancelling active work and exiting"
                            );
                            if let Err(error) = drain.cancel_active() {
                                eprintln!("Worker drain cancel deferred: {error}");
                            }
                            break;
                        }
                        // After 30s still not drained, start cancelling actives
                        // so cleanup/outbox can finish within the remaining budget.
                        if !cancelled
                            && tokio::time::Instant::now()
                                >= drain_deadline - Duration::from_secs(90)
                        {
                            if let Err(error) = drain.cancel_active() {
                                eprintln!("Worker drain cancel deferred: {error}");
                            } else {
                                cancelled = true;
                            }
                        }
                        if ticks % 300 == 0 {
                            eprintln!(
                                "Worker restart waiting for tasks, cleanup and result delivery"
                            );
                        }
                        ticks += 1;
                        tokio::time::sleep(Duration::from_millis(100)).await;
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
    startup_task.await?;
    drain.begin_drain();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(60);
    if result.is_err() {
        // Unexpected RPC failure still needs bounded cancellation and recovery.
        while !drain.is_drained()? && tokio::time::Instant::now() < deadline {
            drain.cancel_active()?;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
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
    fn deployment_paths_do_not_rewrite_sandbox_paths() {
        let root = tempfile::tempdir().unwrap();
        // Identity and addresses are supplied by the cluster installer.
        let yaml = format!(
            "worker_id: test-worker\nendpoint: http://127.0.0.1:19110\nserver_endpoint: http://127.0.0.1:19100\n{}",
            include_str!("../../../deploy/config/worker.yaml")
        );
        let mut config: Config = serde_yaml::from_str(&yaml).unwrap();
        config.runtime.resolve_paths(root.path());
        assert_eq!(
            config.runtime.python,
            root.path().join("current/venv/bin/python")
        );
        assert_eq!(config.runtime.role_python, "/opt/uenv/runtime/bin/python3");
        assert_eq!(config.components.agents[0].id, "agents/plain");
        assert!(config.runtime.component_packages.is_empty());
    }
    #[test]
    fn yaml_and_legacy_json_use_the_same_typed_config() {
        let yaml = "# Worker deployment\nworker_id: '001'\nlisten: '127.0.0.1:19110'\nendpoint: http://127.0.0.1:19110\nserver_endpoint: http://127.0.0.1:19100\ndatabase: /tmp/worker.db\nfiles: /tmp/files\ncomponents: {}\nepoch: 1\ncapacity: 2\ncapabilities: [exec.v1]\nresource_capacity: {cpu_cores: 2}\ntls: null\nruntime:\n  python: /usr/bin/python3\n  role_python: /usr/bin/python3\n  platform_rootfs: /rootfs\n  session_directory: /sessions\n  process_profiles: {}\n";
        let value: Value = serde_yaml::from_str(yaml).unwrap();
        let json = serde_json::to_string(&value).unwrap();
        for input in [yaml, json.as_str()] {
            let raw: Value = serde_yaml::from_str(input).unwrap();
            let config: Config = serde_json::from_value(raw).unwrap();
            assert_eq!(config.worker_id, "001");
            assert_eq!(config.capacity, 2);
            assert!(config.tls.is_none());
        }
        for input in [
            format!("{yaml}typo: true\n"),
            yaml.replace("capacity: 2", "capacity: -1"),
        ] {
            let raw: Value = serde_yaml::from_str(&input).unwrap();
            assert!(serde_json::from_value::<Config>(raw).is_err());
        }
    }
    #[test]
    fn delegated_template_becomes_a_valid_worker_config() {
        let mut config = json!({
            "worker_id":"delegated-test", "listen":"0.0.0.0:19100", "endpoint":"https://worker:19100",
            "server_endpoint":"https://server:19100", "database":"/data/worker.db", "files":"/data/files",
            "components":{},
            "epoch":1,"capacity":1,"capabilities":[],"resource_capacity":{},
            "runtime":{"python":"/usr/bin/python3", "role_python":"/usr/bin/python3", "platform_rootfs":"/runtime",
                "session_directory":"/data/sessions", "default_process_profile":"default", "process_profiles":{"default":{"rootfs":"/task","bubblewrap":"/usr/bin/bwrap"}},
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
