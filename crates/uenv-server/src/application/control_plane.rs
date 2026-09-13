//! Coordinates scheduling and replay; rules and network transport remain separate.
use crate::application::episode_service::EpisodeApplication;
use crate::application::placement_scheduler::PlacementScheduler;
use crate::application::worker_registry::WorkerRegistry;
use crate::domain::placement_policy::PlacementStrategy;
use crate::infrastructure::worker_client;
use futures::StreamExt;
use futures::stream;
use std::collections::BTreeMap;
use std::sync::Arc;
use tonic::Status;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
use uenv_contracts::auth;
pub struct ControlPlane {
    pub application: Arc<EpisodeApplication>,
    pub registry: WorkerRegistry,
    placement: PlacementScheduler,
    tokens: BTreeMap<String, String>,
    managed: Option<crate::domain::ports::SharedDeploymentRepository>,
}
impl ControlPlane {
    pub fn new(
        application: Arc<EpisodeApplication>,
        tokens: BTreeMap<String, String>,
        key: Vec<u8>,
        epoch: u64,
        strategy: PlacementStrategy,
    ) -> Result<Self, Status> {
        if key.len() < 32 || epoch == 0 || tokens.values().any(|t| t.len() < 32) {
            return Err(Status::invalid_argument("INVALID_CONTROL_CREDENTIALS"));
        }
        let registry = WorkerRegistry::new(
            application.repository.clone(),
            application.schema.clone(),
            application.changed.clone(),
        );
        let placement =
            PlacementScheduler::new(application.repository.clone(), strategy, key, epoch);
        Ok(Self {
            application,
            registry,
            placement,
            tokens,
            managed: None,
        })
    }
    pub fn with_managed(
        mut self,
        repository: crate::domain::ports::SharedDeploymentRepository,
    ) -> Self {
        self.registry = self.registry.with_managed(repository.clone());
        self.managed = Some(repository);
        self
    }
    fn credentials(&self) -> Result<BTreeMap<String, String>, Status> {
        let mut tokens = self.tokens.clone();
        if let Some(repo) = &self.managed {
            for i in repo
                .lock()
                .map_err(|_| Status::internal("DATABASE_LOCK_POISONED"))?
                .instances()
                .map_err(status)?
            {
                if i.state != crate::domain::deployment::InstanceState::Stopped {
                    tokens.insert(i.worker_id, i.token);
                }
            }
        }
        Ok(tokens)
    }
    pub fn identify(&self, metadata: &tonic::metadata::MetadataMap) -> Result<String, Status> {
        self.credentials()?
            .iter()
            .find_map(|(id, token)| auth::authenticate(metadata, token).ok().map(|_| id.clone()))
            .ok_or_else(|| Status::unauthenticated("WORKER_IDENTITY_REQUIRED"))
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
        self.placement.schedule_waiting(now).map_err(status)?;
        let mut deliveries = Vec::new();
        let tokens = self.credentials()?;
        for snapshot in self.registry.snapshots().map_err(status)? {
            if now.saturating_sub(snapshot["seen_at_ms"].as_u64().unwrap_or(0)) > 15000 {
                continue;
            }
            let w = &snapshot["registration"];
            let id = w["worker_id"].as_str().unwrap();
            let Some(token) = tokens.get(id) else {
                continue;
            };
            let commands = self.application.assigned(id).map_err(status)?;
            deliveries.push((
                w["endpoint"].as_str().unwrap().to_owned(),
                token.clone(),
                commands,
            ));
        }
        stream::iter(deliveries)
            .map(|(endpoint, token, commands)| async move {
                worker_client::deliver(&endpoint, &token, commands, &self.application.schema, now)
                    .await
            })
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
