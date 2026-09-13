//! One reconciliation use case, invoked by bootstrap. No SQL or remote commands.
use crate::application::deployment_manager::DeploymentManager;
use crate::domain::deployment::*;
use serde_json::Value;
use std::sync::Arc;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

pub struct Autoscaler {
    owner: String,
    settings: AutoscalingSettings,
    config: DeploymentConfiguration,
    registration: Value,
    manager: Arc<DeploymentManager>,
}
impl Autoscaler {
    pub fn new(
        settings: AutoscalingSettings,
        config: DeploymentConfiguration,
        registration: Value,
        manager: Arc<DeploymentManager>,
    ) -> Self {
        Self {
            owner: uuid::Uuid::new_v4().to_string(),
            settings,
            config,
            registration,
            manager,
        }
    }
    pub async fn reconcile(&self) -> Result<()> {
        if !self.settings.enabled {
            return Ok(());
        }
        let now = self.manager.clock.unix_time_ms();
        if !self
            .manager
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .acquire(&self.owner, now)?
        {
            return Ok(());
        }
        let result = self.reconcile_owned().await;
        self.manager
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .release(&self.owner)?;
        result
    }
    async fn reconcile_owned(&self) -> Result<()> {
        self.manager.reconcile(&self.owner).await?;
        let now = self.manager.clock.unix_time_ms();
        let (plans, snapshots) = {
            let repo = self
                .manager
                .episodes
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?;
            (repo.queued_plans(now)?, repo.workers()?)
        };
        let instances = self.manager.instances()?;
        let active = instances
            .iter()
            .filter(|i| matches!(i.state, InstanceState::Starting | InstanceState::Running))
            .count();
        let starting = instances
            .iter()
            .filter(|i| i.state == InstanceState::Starting)
            .count();
        let needed = additional_workers(&plans, &snapshots, &instances, &self.registration, now)?;
        let since = self
            .manager
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .demand_since(&self.owner, needed > 0, now)?;
        let matured =
            since.is_some_and(|t| now.saturating_sub(t) >= self.settings.scale_up_delay_ms);
        let count = scale_up_count(&self.settings, active, starting, needed, matured);
        if count > 0 {
            let launched = self
                .manager
                .launch(
                    &self.owner,
                    count,
                    &self.settings,
                    &self.config,
                    &self.registration,
                )
                .await?;
            if launched < count {
                eprintln!(
                    "Managed Worker capacity unavailable: requested {count}, reserved {launched}"
                );
            }
        }
        // Do not remove useful capacity while compatible work waits, including tasks
        // too large for the fixed template; unrelated incompatible tasks do not block.
        let mut removable = instances
            .iter()
            .filter(|i| i.state == InstanceState::Running)
            .filter(|i| {
                i.idle_since_ms
                    .is_some_and(|t| now.saturating_sub(t) >= self.settings.scale_down_idle_ms)
                    && !plans
                        .iter()
                        .any(|p| crate::domain::resource_fit::compatible(&i.registration, p))
            })
            .collect::<Vec<_>>();
        removable.sort_by_key(|worker| (worker.idle_since_ms, worker.worker_id.as_str()));
        let removal_count = scale_down_count(&self.settings, active, removable.len());
        for i in removable.into_iter().take(removal_count) {
            self.manager
                .renew(&self.owner, self.manager.clock.unix_time_ms())?;
            self.manager
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .begin_drain(
                    &self.owner,
                    &i.worker_id,
                    self.settings.min_workers,
                    self.manager.clock.unix_time_ms(),
                )?;
        }
        Ok(())
    }
}
