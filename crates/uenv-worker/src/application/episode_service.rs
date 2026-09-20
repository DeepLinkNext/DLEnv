//! Durable attempt admission is separate from the model decision loop.
use crate::application::recovery::{recover_claimed_attempt, spool_directory};
use crate::infrastructure::repository::WorkerLedger;
use serde_json::Value;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;
use uenv_contracts::u64_field;
use uenv_runtime::event_spool::EventSpool;

pub struct WorkerEpisodeService {
    schema: Arc<ContractSchema>,
    registration: Value,
    epoch: u64,
    key: Vec<u8>,
    ledger: Mutex<WorkerLedger>,
    files: PathBuf,
    cleanup_gate: Mutex<()>,
}
impl WorkerEpisodeService {
    pub fn new(
        schema: Arc<ContractSchema>,
        registration: Value,
        epoch: u64,
        key: Vec<u8>,
        ledger: WorkerLedger,
        files: PathBuf,
    ) -> Result<Self> {
        schema.validate("WorkerRegistration", &registration)?;
        if key.len() < 32 {
            return Err(ControlError::new("DISPATCH_KEY_TOO_SHORT"));
        }
        Ok(Self {
            schema,
            registration,
            epoch,
            key,
            ledger: Mutex::new(ledger),
            files,
            cleanup_gate: Mutex::new(()),
        })
    }
    /// `run` assembles the selected ports and invokes EpisodeSupervisor. It may
    /// not choose a different Agent, Backend or dataset after admission.
    pub fn execute(
        &self,
        dispatch: &Value,
        run: impl FnOnce(&mut LocalFileStore) -> Result<Value>,
        cleanup: impl FnMut(&Value) -> Result<()>,
    ) -> Result<Option<Value>> {
        self.schema.validate("DispatchRequest", dispatch)?;
        let plan = &dispatch["plan"];
        if !self.registration["datasets"]
            .as_array()
            .is_some_and(|ds| ds.contains(&plan["resolved_dataset"]))
        {
            return Err(ControlError::new("WORKER_DATASET_UNAVAILABLE"));
        }
        let components = self.registration["components"]
            .as_array()
            .ok_or_else(|| ControlError::new("WORKER_COMPONENTS_INVALID"))?;
        for selected in [
            &plan["dataset_package"],
            &plan["agent"]["implementation"],
            &plan["backend"]["implementation"],
        ]
        .into_iter()
        .chain(
            plan["tools"]
                .as_array()
                .unwrap()
                .iter()
                .map(|t| &t["implementation"]),
        ) {
            if !components.contains(selected) {
                return Err(ControlError::new("WORKER_COMPONENT_UNAVAILABLE"));
            }
        }
        for capability in plan["required_capabilities"].as_array().unwrap() {
            if !self.registration["capabilities"]
                .as_array()
                .unwrap()
                .contains(capability)
            {
                return Err(ControlError::new("WORKER_CAPABILITY_MISMATCH"));
            }
        }
        let mut files = LocalFileStore::open(&self.files)?;
        let mut ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        if !ledger.claim(
            dispatch,
            &self.schema,
            &self.key,
            string(&self.registration, "worker_id")?,
            self.epoch,
            SystemClock.unix_time_ms(),
            u64_field(&self.registration, "capacity")?,
        )? {
            return Ok(None);
        }
        drop(ledger); // Never hold a database lock across model or tool I/O.
        let execution = run(&mut files);
        let result = match execution {
            Ok(result) => result,
            Err(error) => recover_claimed_attempt(
                &self.schema,
                &mut files,
                &spool_directory(&self.files)?,
                dispatch,
                SystemClock.unix_time_ms(),
                error,
                cleanup,
            )?,
        };
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .finish(&result, &self.schema)?;
        Ok(Some(result))
    }
    pub fn abort_unclaimed(&self, dispatch: &Value) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .abort_unclaimed(
                dispatch,
                &self.schema,
                &self.key,
                string(&self.registration, "worker_id")?,
                self.epoch,
                SystemClock.unix_time_ms(),
            )
    }
    pub fn has_pending_cleanup(&self) -> Result<bool> {
        Ok(!self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unresolved_cleanup()?
            .is_empty())
    }
    pub fn retry_cleanup(&self, mut cleanup: impl FnMut(&Value) -> Result<()>) -> Result<()> {
        let _guard = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        let pending = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unresolved_cleanup()?;
        for (dispatch, attempts) in pending {
            if attempts >= 3 {
                continue;
            }
            let plan = &dispatch["plan"];
            if !self.registration["datasets"]
                .as_array()
                .is_some_and(|ds| ds.contains(&plan["resolved_dataset"]))
            {
                return Err(ControlError::new("WORKER_DATASET_UNAVAILABLE"));
            }
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .begin_cleanup(plan)?;
            // Reserve the retry durably, then release the DB lock before I/O.
            match cleanup(plan) {
                Ok(()) => self
                    .ledger
                    .lock()
                    .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                    .complete_cleanup(plan)?,
                Err(error) => eprintln!("Attempt resource cleanup deferred: {}", error.code),
            }
        }
        // Durable resource cleanup must proceed even if a spool cannot be removed.
        self.cleanup_confirmed_spools_inner()
    }
    pub fn pending_cleanups(&self) -> Result<Vec<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_cleanups()
    }
    pub fn acknowledge_cleanup(&self, c: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .acknowledge_cleanup(c)
    }
    pub fn ready_to_stop(&self) -> Result<bool> {
        let ledger = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?;
        ledger.ready_to_stop()
    }
    pub fn pending_reports(&self) -> Result<Vec<Value>> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_reports()
    }
    /// The caller invokes this only after the matching report RPC succeeded.
    pub fn acknowledge(&self, report: &Value) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .acknowledge(report)?;
        let _guard = self
            .cleanup_gate
            .lock()
            .map_err(|_| ControlError::new("WORKER_CLEANUP_LOCK_POISONED"))?;
        self.cleanup_confirmed_spools_inner()
    }
    fn cleanup_confirmed_spools_inner(&self) -> Result<()> {
        let plans = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .pending_spool_cleanup(32)?;
        let _files = LocalFileStore::open(&self.files)?;
        let root = spool_directory(&self.files)?;
        let mut first_error = None;
        for plan in plans {
            if let Err(error) = EventSpool::clear_acknowledged(&root, &plan) {
                eprintln!("Acknowledged spool cleanup deferred: {}", error.code);
                if first_error.is_none() {
                    first_error = Some(error);
                }
                continue;
            }
            self.ledger
                .lock()
                .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
                .mark_spool_cleared(&plan)?;
        }
        // This is housekeeping for already acknowledged results. Keep failed
        // rows pending, without stopping heartbeats or unrelated result reports.
        if let Some(error) = first_error {
            eprintln!("Spool housekeeping will retry: {}", error.code);
        }
        Ok(())
    }
    pub fn files_directory(&self) -> &std::path::Path {
        &self.files
    }
    pub fn registration(&self) -> &Value {
        &self.registration
    }
    pub fn request_cancel(&self, id: &str) -> Result<()> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .request_cancel(id)
    }
    pub fn is_attempt_cancelled(&self, id: &str, attempt: u64) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .is_attempt_cancelled(id, attempt)
    }
    pub fn is_cancelled(&self, id: &str) -> Result<bool> {
        self.ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .is_cancelled(id)
    }
    pub fn heartbeat(&self) -> Result<Value> {
        let unfinished = self
            .ledger
            .lock()
            .map_err(|_| ControlError::new("WORKER_LEDGER_LOCK_POISONED"))?
            .unfinished()?;
        Ok(
            serde_json::json!({"worker_id":self.registration["worker_id"],"timestamp_ms":SystemClock.unix_time_ms(),"active_leases":unfinished.iter().map(|d|d["lease"]["lease_id"].clone()).collect::<Vec<_>>(),"available_slots":u64_field(&self.registration,"capacity")?.saturating_sub(unfinished.len() as u64),"draining":false,"preparation_ready":true}),
        )
    }
}
