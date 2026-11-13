//! One candidate-selection/reservation entry; never performs network I/O.
use crate::domain::placement_policy::PlacementStrategy;
use crate::domain::ports::SharedEpisodeRepository;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
pub struct PlacementScheduler {
    repository: SharedEpisodeRepository,
    strategy: PlacementStrategy,
    resource_estimate: bool,
    resource_shadow: bool,
    exploration_reserve_ratio: f64,
    epoch: u64,
}
impl PlacementScheduler {
    pub fn new(
        repository: SharedEpisodeRepository,
        strategy: PlacementStrategy,
        resource_estimate: bool,
        resource_shadow: bool,
        exploration_reserve_ratio: f64,
        epoch: u64,
    ) -> Self {
        Self {
            repository,
            strategy,
            resource_estimate,
            resource_shadow,
            exploration_reserve_ratio,
            epoch,
        }
    }
    pub fn pressure_tick(
        &self,
        files: &dyn uenv_common::ports::FileStore,
        schema: &uenv_contracts::ContractSchema,
        now: u64,
    ) -> Result<()> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .pressure_tick(
                files,
                schema,
                now,
                self.epoch,
                self.strategy,
                self.exploration_reserve_ratio,
                self.resource_shadow,
            )
    }
    pub fn schedule_waiting(&self, now: u64) -> Result<()> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .reserve_waiting(
                self.strategy,
                self.resource_estimate,
                self.resource_shadow,
                self.exploration_reserve_ratio,
                self.epoch,
                now,
                u64::MAX,
            )
    }
}
