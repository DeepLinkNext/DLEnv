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

#[derive(Debug, PartialEq)]
enum CommandOptions<'a> {
    Serve,
    CheckConfig,
    PruneTrajectories {
        apply: bool,
    },
    PruneResults {
        apply: bool,
    },
    ThawResourceProfile {
        profile_key: &'a str,
        reason: &'a str,
    },
}

fn parse_command_options(options: &[String]) -> Option<CommandOptions<'_>> {
    match options {
        [] => Some(CommandOptions::Serve),
        [flag] if flag == "--check-config" => Some(CommandOptions::CheckConfig),
        [flag] if flag == "--prune-expired-trajectories" => {
            Some(CommandOptions::PruneTrajectories { apply: false })
        }
        [flag, apply] if flag == "--prune-expired-trajectories" && apply == "--apply" => {
            Some(CommandOptions::PruneTrajectories { apply: true })
        }
        [flag] if flag == "--prune-expired-results" => {
            Some(CommandOptions::PruneResults { apply: false })
        }
        [flag, apply] if flag == "--prune-expired-results" && apply == "--apply" => {
            Some(CommandOptions::PruneResults { apply: true })
        }
        [flag, profile_key, reason_flag, reason]
            if flag == "--thaw-resource-profile"
                && !profile_key.trim().is_empty()
                && reason_flag == "--reason"
                && !reason.trim().is_empty() =>
        {
            Some(CommandOptions::ThawResourceProfile {
                profile_key,
                reason,
            })
        }
        _ => None,
    }
}

pub async fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().collect();
    let options = args.get(3..).unwrap_or_default();
    let command = parse_command_options(options);
    if args.get(1).is_none_or(|s| s != "--config") || command.is_none() {
        eprintln!(
            "Usage: uenv-server --config <deployment.yaml> [--check-config | --prune-expired-trajectories [--apply] | --prune-expired-results [--apply] | --thaw-resource-profile <profile_key> --reason <review-reason>]\nThis executable serves only the unified uenv.v1 protocol. Profile thaw uses the invoking Unix effective UID as the audited operator."
        );
        std::process::exit(2);
    }
    let mut config: crate::config::DeploymentSettings =
        serde_yaml::from_slice(&std::fs::read(&args[2])?)?;
    if let Some(root) = uenv_common::configuration::installation_root()? {
        config.resolve_paths(&root);
    }
    config.validate_unified()?;
    if command == Some(CommandOptions::CheckConfig) {
        println!(
            "Configuration types and deployment constraints valid; files, credentials, runtime and cluster readiness not checked"
        );
        return Ok(());
    }
    let mut repository = SqliteEpisodeRepository::open_with_instance_capacity(
        &config.database,
        config.queue_capacity,
        config.instance_interaction_queue_capacity.unwrap_or(0),
    )?;
    if let Some(CommandOptions::PruneTrajectories { apply }) = &command {
        use uenv_common::ports::Clock;
        let summary = crate::application::trajectory_retention::prune(
            &repository,
            &config.files,
            uenv_common::ports::SystemClock.unix_time_ms(),
            *apply,
        )?;
        println!("{summary}");
        return Ok(());
    }
    if let Some(CommandOptions::PruneResults { apply }) = &command {
        use uenv_common::ports::Clock;
        let summary = crate::application::trajectory_retention::prune_results(
            &repository,
            &config.files,
            uenv_common::ports::SystemClock.unix_time_ms(),
            *apply,
        )?;
        println!("{summary}");
        return Ok(());
    }
    if let Some(CommandOptions::ThawResourceProfile {
        profile_key,
        reason,
    }) = &command
    {
        use crate::domain::ports::EpisodeRepository;
        use uenv_common::ports::Clock;
        let actor = current_operator_actor()?;
        let version = repository.thaw_resource_profile(
            profile_key,
            &actor,
            reason,
            uenv_common::ports::SystemClock.unix_time_ms(),
        )?;
        println!(
            "Thawed resource profile {} as {} (version {}).",
            profile_key, actor, version
        );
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
    if let Some(instance_capacity) = config.instance_interaction_queue_capacity {
        if instance_capacity == 0 {
            return Err("instance_interaction_queue_capacity must be positive".into());
        }
        if instance_capacity >= config.queue_capacity {
            return Err(
                "instance_interaction_queue_capacity must be less than queue_capacity".into(),
            );
        }
    }
    let installed = InstalledCatalog::default();
    let (schema, catalog) = installed.resolve()?;
    let datasets = installed.dataset_catalog(&schema, &catalog)?;
    let instance_image_map = match config
        .rest
        .as_ref()
        .and_then(|rest| rest.instance_image_map.clone())
    {
        Some(settings) if settings.enabled => {
            let on_miss = crate::domain::instance_image_map::OnMiss::parse(
                settings.on_miss.as_deref().unwrap_or("reject"),
            )
            .ok_or("rest.instance_image_map.on_miss must be \"official\" or \"reject\"")?;
            let mut map = crate::domain::instance_image_map::InstanceImageMapConfig {
                enabled: true,
                match_prefixes: settings.match_prefixes,
                tag_pattern: settings.tag_pattern.unwrap_or_else(|| {
                    crate::domain::instance_image_map::DEFAULT_TAG_PATTERN.to_owned()
                }),
                official_image_template: settings.official_image_template.unwrap_or_else(|| {
                    "swebench/sweb.eval.x86_64.{left}_1776_{right}:latest".to_owned()
                }),
                require_digest: settings.require_digest,
                on_miss,
                hub_resolve_url: None,
                hub_ensure_url: None,
                hub_platform: "linux/amd64".to_owned(),
                hub_bearer_token: None,
                hub_ca_pem: None,
                catalog_path: settings.catalog_path,
            };
            if let Some(hub) = settings.hub {
                map.hub_resolve_url = hub.resolve_url.clone();
                map.hub_ensure_url = hub.ensure_url.or_else(|| {
                    hub.resolve_url.as_ref().and_then(|resolve| {
                        resolve
                            .strip_suffix("/images/resolve")
                            .map(|base| format!("{base}/images/ensure"))
                    })
                });
                if let Some(platform) = hub.platform {
                    map.hub_platform = platform;
                }
                if let Some(token_file) = hub.token_file {
                    map.hub_bearer_token = Some(
                        std::fs::read_to_string(&token_file)
                            .map_err(|error| format!("instance_image_map hub.token_file: {error}"))?
                            .trim()
                            .to_owned(),
                    );
                }
                if let Some(ca_file) = hub.ca_file {
                    map.hub_ca_pem = Some(
                        std::fs::read(&ca_file)
                            .map_err(|error| format!("instance_image_map hub.ca_file: {error}"))?,
                    );
                }
            }
            Some(crate::domain::instance_image_map::InstanceImageMapper::from_config(map)?)
        }
        _ => None,
    };
    let app = Arc::new(
        EpisodeApplication::new(
            Arc::new(schema),
            catalog,
            datasets,
            installed.agent_profiles,
            repository,
            config.files,
        )?
        .with_metadata(config.metadata.clone())
        .with_model_services(config.model_services.clone())?
        .with_instance_image_map(instance_image_map),
    );
    let control = Arc::new(
        ControlPlane::new(
            app.clone(),
            config.epoch,
            config.scheduler.strategy,
            config.scheduler.resource_estimate,
            config.scheduler.resource_shadow,
            config.scheduler.exploration_reserve_ratio,
        )?
        .with_pressure_pause(config.scheduler.pressure_pause),
    );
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
    let rest = if let Some(settings) = &config.rest {
        if std::env::var_os("UENV_SERVICE_AUTH_FILE").is_some()
            && !settings.tls
            && !settings.listen.ip().is_loopback()
        {
            return Err("SERVICE_AUTH_REQUIRES_TLS".into());
        }
        let tls_config = if settings.tls {
            let tls = config
                .tls
                .as_ref()
                .ok_or_else(|| "rest.tls requires the deployment tls certificate".to_string())?;
            Some(crate::interfaces::rest_facade::tls_server_config(
                &tls.certificate,
                &tls.private_key,
            )?)
        } else {
            None
        };
        let auth_required = std::env::var_os("UENV_SERVICE_AUTH_FILE").is_some();
        Some((
            tokio::net::TcpListener::bind(settings.listen).await?,
            crate::interfaces::rest_facade::router(app.clone(), settings, auth_required),
            tls_config,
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
    let rest_stop = signal.clone();
    let mut rest_task = tokio::spawn(async move {
        if let Some((listener, router, tls_config)) = rest {
            crate::interfaces::rest_facade::serve(listener, router, tls_config, rest_stop).await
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
                _=interval.tick()=>if let Err(error)=scheduler.tick().await{eprintln!("Scheduler: {}: {}",error.code(),error.message());},
                _=changed.notified()=>if let Err(error)=scheduler.tick().await{eprintln!("Scheduler: {}: {}",error.code(),error.message());}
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
                .add_service(ControlGrpc(control).into_service())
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
    match tokio::time::timeout(Duration::from_secs(5), &mut rest_task).await {
        Ok(result) => result??,
        Err(_) => {
            rest_task.abort();
            let _ = rest_task.await;
        }
    }
    result?;
    Ok(())
}

#[cfg(unix)]
fn current_operator_actor() -> Result<String, std::io::Error> {
    // SAFETY: geteuid has no preconditions and returns the effective UID of this process.
    Ok(format!("unix:uid={}", unsafe { libc::geteuid() }))
}

#[cfg(test)]
mod command_option_tests {
    use super::*;

    #[test]
    fn parser_accepts_existing_maintenance_and_profile_thaw_forms() {
        let values = |parts: &[&str]| {
            parts
                .iter()
                .map(|part| part.to_string())
                .collect::<Vec<_>>()
        };
        assert_eq!(
            parse_command_options(&values(&[])),
            Some(CommandOptions::Serve)
        );
        assert_eq!(
            parse_command_options(&values(&["--check-config"])),
            Some(CommandOptions::CheckConfig)
        );
        assert_eq!(
            parse_command_options(&values(&["--prune-expired-trajectories"])),
            Some(CommandOptions::PruneTrajectories { apply: false })
        );
        assert_eq!(
            parse_command_options(&values(&["--prune-expired-trajectories", "--apply"])),
            Some(CommandOptions::PruneTrajectories { apply: true })
        );
        assert_eq!(
            parse_command_options(&values(&[
                "--thaw-resource-profile",
                "profile-key",
                "--reason",
                "reviewed after incident"
            ])),
            Some(CommandOptions::ThawResourceProfile {
                profile_key: "profile-key",
                reason: "reviewed after incident"
            })
        );
        assert!(
            parse_command_options(&values(&[
                "--thaw-resource-profile",
                "profile-key",
                "--reason",
                " "
            ]))
            .is_none()
        );
        assert!(
            parse_command_options(&values(&[
                "--thaw-resource-profile",
                "profile-key",
                "--reason",
                "review",
                "--apply"
            ]))
            .is_none()
        );
        assert!(
            parse_command_options(&values(&[
                "--prune-expired-trajectories",
                "--apply",
                "--thaw-resource-profile"
            ]))
            .is_none()
        );
    }
}

#[cfg(not(unix))]
fn current_operator_actor() -> Result<String, std::io::Error> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "PROFILE_THAW_UNSUPPORTED_PLATFORM",
    ))
}
