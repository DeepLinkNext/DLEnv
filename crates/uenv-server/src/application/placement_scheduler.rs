//! One candidate-selection/reservation entry; never performs network I/O.
use crate::domain::placement_policy::PlacementStrategy;
use crate::domain::ports::SharedEpisodeRepository;
use serde_json::Value;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;
pub struct PlacementScheduler {
    repository: SharedEpisodeRepository,
    strategy: PlacementStrategy,
    key: Vec<u8>,
    epoch: u64,
}
impl PlacementScheduler {
    pub fn new(
        repository: SharedEpisodeRepository,
        strategy: PlacementStrategy,
        key: Vec<u8>,
        epoch: u64,
    ) -> Self {
        Self {
            repository,
            strategy,
            key,
            epoch,
        }
    }
    pub fn reserve(&self, episode_id: &str, now: u64) -> Result<Option<Value>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .reserve(
                episode_id,
                self.strategy,
                &self.key,
                self.epoch,
                now,
                u64::MAX,
            )
    }
    pub fn schedule_waiting(&self, now: u64) -> Result<()> {
        let plans = self
            .repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .queued_plans(now)?;
        for plan in plans {
            match self.reserve(string(&plan, "episode_id")?, now) {
                Ok(_) => (),
                Err(e)
                    if matches!(
                        e.code.as_str(),
                        "EPISODE_NOT_QUEUED" | "RETRY_BACKOFF_ACTIVE" | "EPISODE_TIMEOUT"
                    ) => {}
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }
}
