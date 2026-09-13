//! Applies persisted instance intentions. External timeouts retain machine quota.
use crate::domain::deployment::*;
use crate::domain::ports::*;
use serde_json::Value;
use std::sync::Arc;
use uenv_common::ports::Clock;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::same_json;
pub struct DeploymentManager {
    pub repository: SharedDeploymentRepository,
    pub episodes: SharedEpisodeRepository,
    client: Arc<dyn DeploymentClient>,
    workers: Arc<dyn WorkerControl>,
    changed: Arc<tokio::sync::Notify>,
    pub(crate) clock: Arc<dyn Clock + Send + Sync>,
}
impl DeploymentManager {
    pub fn new(
        repository: SharedDeploymentRepository,
        episodes: SharedEpisodeRepository,
        client: Arc<dyn DeploymentClient>,
        workers: Arc<dyn WorkerControl>,
        changed: Arc<tokio::sync::Notify>,
        clock: Arc<dyn Clock + Send + Sync>,
    ) -> Self {
        Self {
            repository,
            episodes,
            client,
            workers,
            changed,
            clock,
        }
    }
    pub fn instances(&self) -> Result<Vec<ManagedWorker>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .instances()
    }
    pub fn renew(&self, owner: &str, now: u64) -> Result<()> {
        if self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .acquire(owner, now)?
        {
            Ok(())
        } else {
            Err(ControlError::new("DEPLOYMENT_COORDINATOR_CHANGED"))
        }
    }
    fn update(&self, owner: &str, i: &ManagedWorker, now: u64) -> Result<()> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .update(owner, i, now)
    }
    pub async fn reconcile(&self, owner: &str) -> Result<()> {
        // Inspect saved intents before any new capacity decision, including after restart.
        for mut i in self
            .instances()?
            .into_iter()
            .filter(|i| i.state != InstanceState::Stopped)
        {
            let now = self.clock.unix_time_ms();
            self.renew(owner, now)?;
            if now < i.retry_after_ms {
                continue;
            }
            let observed = match self.client.inspect(&i).await {
                Ok(v) => v,
                Err(e) => {
                    i.last_error = Some(e.code);
                    i.retry_after_ms = now + 5000;
                    self.update(owner, &i, self.clock.unix_time_ms())?;
                    continue;
                }
            };
            let snapshots = self
                .episodes
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .workers()?;
            let snapshot = snapshots
                .iter()
                .find(|s| s["registration"]["worker_id"] == i.worker_id);
            let ready = snapshot.is_some_and(|s| {
                now.saturating_sub(s["seen_at_ms"].as_u64().unwrap_or(0)) <= 15000
                    && !s["heartbeat"].is_null()
            });
            if let Some(s) = snapshot
                && !same_json(&s["registration"], &i.registration)?
            {
                return Err(ControlError::new("MANAGED_WORKER_REGISTRATION_MISMATCH"));
            }
            if i.state == InstanceState::Draining {
                // begin_drain() excludes new task reservations atomically; unresolved old
                // reservations, cleanup and outbox reports still block physical stop.
                let idle = snapshot
                    .is_some_and(|s| s["reservations"].as_array().is_some_and(|a| a.is_empty()));
                if observed == ProcessState::Stopped {
                    i.state = InstanceState::Stopped;
                    i.last_error = None;
                    self.update(owner, &i, self.clock.unix_time_ms())?;
                    self.changed.notify_one();
                    continue;
                }
                if idle && ready && observed == ProcessState::Running {
                    match self
                        .workers
                        .drain(
                            &i.worker_id,
                            i.registration["endpoint"].as_str().unwrap(),
                            &i.token,
                        )
                        .await
                    {
                        Ok(true) => {
                            self.renew(owner, self.clock.unix_time_ms())?;
                            match self.client.stop(&i).await {
                                Ok(ProcessState::Stopped) => {
                                    i.state = InstanceState::Stopped;
                                    i.last_error = None;
                                    self.changed.notify_one();
                                }
                                Ok(_) => i.last_error = Some("WORKER_STOP_UNCONFIRMED".into()),
                                Err(e) => i.last_error = Some(e.code),
                            }
                        }
                        Ok(false) => {}
                        Err(e) => i.last_error = Some(e.code),
                    }
                } else if observed == ProcessState::Absent {
                    // Same identity/database resumes recovery; never create a replacement
                    // or release allocation merely because a process died.
                    let result = self.client.start(&i).await;
                    i.last_error = result.err().map(|e| e.code);
                }
            } else if observed == ProcessState::Running && ready {
                i.state = InstanceState::Running;
                i.last_error = None;
                let s = snapshot.unwrap();
                let idle = s["reservations"].as_array().unwrap().is_empty()
                    && s["heartbeat"]["active_leases"]
                        .as_array()
                        .unwrap()
                        .is_empty()
                    && s["heartbeat"]["available_slots"] == i.registration["capacity"];
                i.idle_since_ms = if idle {
                    i.idle_since_ms.or(Some(now))
                } else {
                    None
                };
            } else if observed == ProcessState::Absent {
                self.renew(owner, self.clock.unix_time_ms())?;
                i.idle_since_ms = None;
                i.state = InstanceState::Starting;
                i.last_error = match self.client.start(&i).await {
                    Ok(ProcessState::Running) => None,
                    Ok(_) => Some("WORKER_START_UNCONFIRMED".into()),
                    Err(e) => Some(e.code),
                };
            } else {
                i.idle_since_ms = None;
                i.last_error = Some("WORKER_STATE_UNCONFIRMED".into());
            }
            i.retry_after_ms =
                self.clock.unix_time_ms() + if i.last_error.is_some() { 5000 } else { 1000 };
            self.update(owner, &i, self.clock.unix_time_ms())?;
        }
        Ok(())
    }
    pub async fn launch(
        &self,
        owner: &str,
        count: usize,
        settings: &AutoscalingSettings,
        config: &DeploymentConfiguration,
        registration: &Value,
    ) -> Result<usize> {
        let mut probes = Vec::new();
        for m in &config.machines {
            self.renew(owner, self.clock.unix_time_ms())?;
            match self.client.probe(m).await {
                Ok(p) => probes.push((m.id.clone(), p)),
                Err(e) => eprintln!("Machine {} unavailable for new Workers: {}", m.id, e.code),
            }
        }
        let mut launched = 0;
        for _ in 0..count {
            let now = self.clock.unix_time_ms();
            self.renew(owner, now)?;
            let instance = self
                .repository
                .lock()
                .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
                .reserve_launch(owner, settings, config, &probes, registration, now)?;
            let Some(mut i) = instance else { break };
            launched += 1; // Persisted before any external operation.
            if let Err(e) = self.client.start(&i).await {
                i.last_error = Some(e.code);
            }
            i.retry_after_ms = self.clock.unix_time_ms() + 5000;
            self.update(owner, &i, self.clock.unix_time_ms())?;
        }
        Ok(launched)
    }
}
