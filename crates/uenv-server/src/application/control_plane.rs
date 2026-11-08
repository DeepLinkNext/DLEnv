//! Coordinates scheduling and replay; rules and network transport remain separate.
use crate::application::episode_service::EpisodeApplication;
use crate::application::placement_scheduler::PlacementScheduler;
use crate::application::worker_registry::WorkerRegistry;
use crate::domain::placement_policy::PlacementStrategy;
use crate::infrastructure::worker_client;
use futures::StreamExt;
use futures::stream;
use std::sync::Arc;
use tonic::Status;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
pub struct ControlPlane {
    pub application: Arc<EpisodeApplication>,
    pub registry: WorkerRegistry,
    placement: PlacementScheduler,
    pressure_pause: bool,
}
impl ControlPlane {
    pub fn new(
        application: Arc<EpisodeApplication>,
        epoch: u64,
        strategy: PlacementStrategy,
        resource_estimate: bool,
        resource_shadow: bool,
        exploration_reserve_ratio: f64,
    ) -> Result<Self, Status> {
        if epoch == 0 {
            return Err(Status::invalid_argument("INVALID_SERVER_EPOCH"));
        }
        let registry = WorkerRegistry::new(
            application.repository.clone(),
            application.schema.clone(),
            application.changed.clone(),
        );
        let placement = PlacementScheduler::new(
            application.repository.clone(),
            strategy,
            resource_estimate,
            resource_shadow,
            exploration_reserve_ratio,
            epoch,
        );
        Ok(Self {
            application,
            registry,
            placement,
            pressure_pause: false,
        })
    }
    pub fn with_pressure_pause(mut self, enabled: bool) -> Self {
        self.pressure_pause = enabled;
        self
    }
    /// Node identity is declared by the caller; it is not an authentication credential.
    pub fn worker_id(&self, metadata: &tonic::metadata::MetadataMap) -> Result<String, Status> {
        metadata
            .get_bin("x-uenv-worker-id-bin")
            .and_then(|value| value.to_bytes().ok())
            .and_then(|value| String::from_utf8(value.to_vec()).ok())
            .filter(|id| !id.is_empty() && id.chars().count() <= 256)
            .ok_or_else(|| Status::invalid_argument("WORKER_ID_REQUIRED"))
    }
    pub fn next_wakeup_delay(&self) -> Result<std::time::Duration, Status> {
        let now = SystemClock.unix_time_ms();
        let next = self
            .application
            .repository
            .lock()
            .map_err(|_| Status::internal("DATABASE_LOCK_POISONED"))?
            .next_scheduling_wakeup(now)
            .map_err(status)?;
        Ok(std::time::Duration::from_millis(
            next.map_or(3600000, |at| at.saturating_sub(now)),
        ))
    }
    pub async fn tick(&self) -> Result<(), Status> {
        let now = SystemClock.unix_time_ms();
        self.application.expire_deadlines(now).map_err(status)?;
        self.application
            .repository
            .lock()
            .map_err(|_| Status::internal("DATABASE_LOCK_POISONED"))?
            .prepare_waiting(now)
            .map_err(status)?;
        if self.pressure_pause {
            let files = uenv_common::storage::LocalFileStore::open(&self.application.files)
                .map_err(status)?;
            if let Err(error) = self
                .placement
                .pressure_tick(&files, &self.application.schema, now)
            {
                eprintln!("Pressure policy deferred: {}", error.code);
            }
        }
        self.placement.schedule_waiting(now).map_err(status)?;
        let mut deliveries = Vec::new();
        for snapshot in self.registry.snapshots().map_err(status)? {
            if now.saturating_sub(snapshot["seen_at_ms"].as_u64().unwrap_or(0)) > 15000 {
                continue;
            }
            let w = &snapshot["registration"];
            let id = w["worker_id"].as_str().unwrap();
            let commands = self.application.assigned(id).map_err(status)?;
            let preparations = self
                .application
                .repository
                .lock()
                .map_err(|_| Status::internal("DATABASE_LOCK_POISONED"))?
                .preparation_commands(id)
                .map_err(status)?;
            deliveries.push((
                w["endpoint"].as_str().unwrap().to_owned(),
                crate::domain::worker_capacity::checkpoint_supported(w),
                commands,
                preparations,
            ));
        }
        stream::iter(deliveries)
            .map(
                |(endpoint, checkpoint_supported, commands, preparations)| async move {
                    let preparation_result = worker_client::deliver_preparations(
                        &endpoint,
                        preparations,
                        &self.application.schema,
                    )
                    .await;
                    let app = self.application.clone();
                    let schema_commands = commands.clone();
                    let schema =
                        tokio::task::spawn_blocking(move || app.dispatch_schema(&schema_commands))
                            .await
                            .map_err(|_| Status::internal("METADATA_TASK_FAILED"))?
                            .map_err(status)?;
                    let command_result = worker_client::deliver(
                        &endpoint,
                        checkpoint_supported,
                        commands,
                        &schema,
                        now,
                    )
                    .await;
                    preparation_result.and(command_result)
                },
            )
            .buffer_unordered(32)
            .for_each(|result| async {
                if let Err(error) = result {
                    eprintln!(
                        "Worker command delivery deferred: {} {}",
                        error.code(),
                        error.message()
                    );
                }
            })
            .await;
        Ok(())
    }
}
fn status(error: uenv_contracts::ControlError) -> Status {
    Status::failed_precondition(error.code)
}
