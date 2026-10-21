//! Coordinates durable admission, attempt lifetime, cleanup and outbox delivery.
use crate::application::episode_service::WorkerEpisodeService;
use crate::application::ports::{AttemptExecutor, WorkerServer};
use futures::{StreamExt, stream};
use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use uenv_contracts::{ControlError, Result};
use uenv_runtime::rpc::RpcCancellation;

struct Inflight(Arc<AtomicUsize>);
impl Drop for Inflight {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}
struct Active {
    attempt: u64,
    cancel: RpcCancellation,
}
#[derive(Clone)]
pub struct WorkerCoordinator {
    service: Arc<WorkerEpisodeService>,
    preparation: Arc<super::prewarm::PrewarmManager>,
    reporting: Arc<tokio::sync::Mutex<()>>,
    results_ready: Arc<tokio::sync::Notify>,
    executor: Arc<dyn AttemptExecutor>,
    server: Arc<dyn WorkerServer>,
    active: Arc<Mutex<BTreeMap<String, Active>>>,
    draining: Arc<AtomicBool>,
    synchronized: Arc<AtomicBool>,
    admission: Arc<Mutex<()>>,
    inflight: Arc<AtomicUsize>,
}
impl WorkerCoordinator {
    pub fn new(
        service: Arc<WorkerEpisodeService>,
        executor: Arc<dyn AttemptExecutor>,
        server: Arc<dyn WorkerServer>,
        preparation: Arc<super::prewarm::PrewarmManager>,
    ) -> Self {
        Self {
            service,
            preparation,
            executor,
            server,
            reporting: Default::default(),
            results_ready: Default::default(),
            active: Default::default(),
            draining: Default::default(),
            synchronized: Default::default(),
            admission: Default::default(),
            inflight: Default::default(),
        }
    }
    pub fn is_serving(&self) -> Result<bool> {
        Ok(self.synchronized.load(Ordering::SeqCst)
            && self.preparation.is_ready()
            && !self.draining.load(Ordering::SeqCst)
            && !self.service.has_pending_cleanup()?)
    }

    pub fn instance_state(&self, episode_id: &str, attempt_id: u64) -> Result<Option<Value>> {
        self.service.instance_state(episode_id, attempt_id)
    }

    pub fn instance_operation(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
    ) -> Result<Option<Value>> {
        self.service
            .instance_operation(episode_id, attempt_id, operation_id)
    }
    pub fn proxy_instance(&self, request: &Value) -> Result<Value> {
        self.service.proxy_instance(request)
    }
    pub fn close_instance(&self, request: &Value) -> Result<Value> {
        self.service.close_instance(request)
    }
    pub fn drain(&self, worker_id: &Value) -> Result<bool> {
        if worker_id != &self.service.registration()["worker_id"] {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        self.begin_drain();
        self.is_drained()
    }
    pub fn is_drained(&self) -> Result<bool> {
        Ok(self.inflight.load(Ordering::SeqCst) == 0 && self.service.ready_to_stop()?)
    }
    pub fn begin_drain(&self) {
        let _gate = self.admission.lock().unwrap_or_else(|e| e.into_inner());
        self.draining.store(true, Ordering::SeqCst);
    }
    pub fn cancel_active(&self) -> Result<()> {
        let active = self
            .active
            .lock()
            .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?;
        for (id, attempt) in active.iter() {
            self.service.request_cancel(id)?;
            attempt.cancel.cancel();
        }
        Ok(())
    }
    /// Wake the single outbox reporter after a completed result is durable.
    /// Notify retains one permit if completion happens between delivery and waiting.
    pub async fn wait_for_results(&self) {
        self.results_ready.notified().await;
    }
    /// Failed reports retain their immutable outbox row without starving later rows.
    pub async fn report_results(&self) -> Result<()> {
        let _guard = self.reporting.lock().await;
        let mut first_error = None;
        // Keep one outbox snapshot in flight, but let independent attempts
        // upload concurrently. Bound the number of open streams and buffers;
        // a slow or rejected report must not serialize every completed task.
        let reports = self.service.pending_reports()?;
        let mut deliveries = stream::iter(reports)
            .map(|report| async move {
                let outcome = async {
                    if !self
                        .server
                        .report_result(&report, self.service.files_directory())
                        .await?
                    {
                        return Err(ControlError::new("RESULT_NOT_ACCEPTED"));
                    }
                    self.service.acknowledge(&report)
                }
                .await;
                (report, outcome)
            })
            .buffer_unordered(4);
        while let Some((report, outcome)) = deliveries.next().await {
            if let Err(error) = outcome {
                eprintln!(
                    "Result report deferred for {} attempt {}: {}",
                    report["result"]["episode_id"], report["result"]["attempt_id"], error
                );
                first_error.get_or_insert(error);
            }
        }
        first_error.map_or(Ok(()), Err)
    }
    pub async fn synchronize(&self) -> Result<()> {
        let result = self.synchronize_once().await;
        self.synchronized.store(result.is_ok(), Ordering::SeqCst);
        result
    }
    async fn synchronize_once(&self) -> Result<()> {
        let service = self.service.clone();
        let executor = self.executor.clone();
        tokio::task::spawn_blocking(move || service.retry_cleanup(|plan| executor.recover(plan)))
            .await
            .map_err(|_| ControlError::new("CLEANUP_RETRY_TASK_FAILED"))??;
        self.service.retry_instance_orphans()?;
        let mut heartbeat = self.service.heartbeat()?;
        if let Some(available) = self
            .executor
            .available_resources(self.service.registration())
        {
            heartbeat["available_resources"] = available;
        }
        heartbeat["ready_preparations"] = serde_json::json!(self.preparation.advisory_keys());
        heartbeat["preparation_ready"] = Value::Bool(self.preparation.is_ready());
        heartbeat["draining"] = Value::Bool(
            self.draining.load(Ordering::SeqCst) || self.service.has_pending_cleanup()?,
        );
        self.server
            .heartbeat(self.service.registration(), &heartbeat)
            .await?;
        for confirmation in self.service.pending_cleanups()? {
            if self.server.confirm_cleanup(&confirmation).await? {
                self.service.acknowledge_cleanup(&confirmation)?;
            }
        }
        Ok(())
    }
    pub fn abort_dispatch(&self, dispatch: &Value) -> Result<()> {
        if !self.service.abort_unclaimed(&dispatch)? {
            let id = dispatch["plan"]["episode_id"].as_str().unwrap();
            if let Some(active) = self
                .active
                .lock()
                .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?
                .get(id)
                && active.attempt == dispatch["plan"]["attempt_id"].as_u64().unwrap()
            {
                active.cancel.cancel();
            }
        }
        Ok(())
    }
    pub async fn dispatch(&self, dispatch: Value) -> Result<()> {
        let inflight = {
            let _gate = self
                .admission
                .lock()
                .map_err(|_| ControlError::new("WORKER_ADMISSION_LOCK_POISONED"))?;
            if self.draining.load(Ordering::SeqCst) {
                return Err(ControlError::new("WORKER_DRAINING"));
            }
            if !self.preparation.is_ready() {
                return Err(ControlError::new("WORKER_NOT_PREPARED"));
            }
            self.preparation.admit(&dispatch["plan"])?;
            self.inflight.fetch_add(1, Ordering::SeqCst);
            Inflight(self.inflight.clone())
        };
        let this = self.clone();
        let (tx, rx) = tokio::sync::oneshot::channel();
        tokio::task::spawn_blocking(move || {
            let _inflight = inflight;
            let mut tx = Some(tx);
            let id = dispatch["plan"]["episode_id"].as_str().unwrap().to_owned();
            let attempt = dispatch["plan"]["attempt_id"].as_u64().unwrap();
            let result = this.service.execute(
                &dispatch,
                |files| {
                    let cancel = RpcCancellation::default();
                    if this.draining.load(Ordering::SeqCst)
                        || this.service.is_attempt_cancelled(&id, attempt)?
                    {
                        cancel.cancel();
                    }
                    this.active
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?
                        .insert(
                            id.clone(),
                            Active {
                                attempt,
                                cancel: cancel.clone(),
                            },
                        );
                    if let Some(tx) = tx.take() {
                        let _ = tx.send(Ok(()));
                    }
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        use uenv_common::ports::{Cancellation, Clock, SystemClock};
                        let started = std::time::Instant::now();
                        let remaining = dispatch["remaining_timeout_ms"].as_u64().unwrap().min(
                            dispatch["plan"]["deadline_at_ms"].as_u64().unwrap().saturating_sub(SystemClock.unix_time_ms())
                        );
                        tokio::runtime::Handle::current().block_on(async {
                            let transfer = this.server.download_inputs(&dispatch, this.service.files_directory());
                            tokio::select! {
                                result = tokio::time::timeout(Duration::from_millis(remaining), transfer) => {
                                    result.map_err(|_| ControlError::new("INPUT_TRANSFER_TIMEOUT").in_phase("prepare"))?
                                        ?;
                                    Ok::<_, ControlError>(())
                                },
                                _ = async { while !cancel.is_cancelled() { tokio::time::sleep(Duration::from_millis(25)).await; } } => Err(ControlError::new("EPISODE_CANCELLED").in_phase("prepare")),
                            }
                        })?;
                        let remaining = remaining.saturating_sub(started.elapsed().as_millis() as u64);
                        if remaining == 0 { return Err(ControlError::new("INPUT_TRANSFER_TIMEOUT").in_phase("prepare")); }
                        let mut prepared = dispatch.clone();
                        prepared["remaining_timeout_ms"] = serde_json::json!(remaining);
                        this.executor.execute(&prepared, files, &cancel)
                    }))
                    .unwrap_or_else(|_| Err(ControlError::new("EXECUTOR_PANICKED")));
                    if let Ok(mut active) = this.active.lock()
                        && active.get(&id).is_some_and(|v| v.attempt == attempt)
                    {
                        active.remove(&id);
                    }
                    result
                },
                |plan| this.executor.recover(plan),
            );
            if dispatch["plan"]["execution_kind"] == "instance_interaction" {
                if let Ok(Some(state)) = this.service.instance_state(&id, attempt) {
                    let mut report = serde_json::json!({
                        "episode_id": id,
                        "attempt_id": attempt,
                        "lease": dispatch["lease"].clone(),
                        "state": state["state"].clone(),
                        "updated_at_ms": state["updated_at_ms"].clone(),
                    });
                    if let Some(error) = state.get("error") {
                        report["error"] = error.clone();
                    }
                    let _ = tokio::runtime::Handle::current().block_on(
                        this.server.report_instance_state(&report),
                    );
                }
            }
            if matches!(&result, Ok(Some(_))) {
                this.results_ready.notify_one();
            }
            if let Some(tx) = tx.take() {
                let _ = tx.send(result.map(|_| ()));
            } else if let Err(error) = result {
                eprintln!("Worker attempt completion failed: {} {}", error.code, error);
            }
        });
        rx.await
            .map_err(|_| ControlError::new("WORKER_ADMISSION_TASK_FAILED"))??;
        Ok(())
    }
    /// Record a pause request; the running attempt finishes its current
    /// operation, commits a checkpoint, and reports a `paused` result.
    pub fn pause_episode(&self, id: &str) -> Result<()> {
        self.service.request_pause(id)
    }

    /// Re-execute an interrupted attempt from its committed checkpoint after
    /// a Worker restart. Mirrors `dispatch` admission, but the durable claim
    /// already exists, so the service resumes instead of claiming.
    pub async fn dispatch_resume(&self, dispatch: Value, resume: Value) -> Result<()> {
        let inflight = {
            let _gate = self
                .admission
                .lock()
                .map_err(|_| ControlError::new("WORKER_ADMISSION_LOCK_POISONED"))?;
            if self.draining.load(Ordering::SeqCst) {
                return Err(ControlError::new("WORKER_DRAINING"));
            }
            if !self.preparation.is_ready() {
                return Err(ControlError::new("WORKER_NOT_PREPARED"));
            }
            self.preparation.admit(&dispatch["plan"])?;
            self.inflight.fetch_add(1, Ordering::SeqCst);
            Inflight(self.inflight.clone())
        };
        let this = self.clone();
        tokio::task::spawn_blocking(move || {
            let _inflight = inflight;
            let id = dispatch["plan"]["episode_id"].as_str().unwrap().to_owned();
            let attempt = dispatch["plan"]["attempt_id"].as_u64().unwrap();
            let mut resumed = dispatch.clone();
            // plan_digest intentionally excludes checkpoint_resume (see
            // seal_plan), so the original seal stays valid for this
            // same-attempt resume; no re-sealing here.
            resumed["plan"]["checkpoint_resume"] = resume;
            let result = this.service.execute_resumed(
                &dispatch,
                |files| {
                    let cancel = RpcCancellation::default();
                    if this.draining.load(Ordering::SeqCst)
                        || this.service.is_attempt_cancelled(&id, attempt)?
                    {
                        cancel.cancel();
                    }
                    this.active
                        .lock()
                        .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?
                        .insert(
                            id.clone(),
                            Active {
                                attempt,
                                cancel: cancel.clone(),
                            },
                        );
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        use uenv_common::ports::{Cancellation, Clock, SystemClock};
                        let started = std::time::Instant::now();
                        let remaining = resumed["remaining_timeout_ms"].as_u64().unwrap().min(
                            resumed["plan"]["deadline_at_ms"].as_u64().unwrap().saturating_sub(SystemClock.unix_time_ms())
                        );
                        tokio::runtime::Handle::current().block_on(async {
                            let transfer = this.server.download_inputs(&resumed, this.service.files_directory());
                            tokio::select! {
                                result = tokio::time::timeout(Duration::from_millis(remaining), transfer) => {
                                    result.map_err(|_| ControlError::new("INPUT_TRANSFER_TIMEOUT").in_phase("prepare"))?
                                        ?;
                                    Ok::<_, ControlError>(())
                                },
                                _ = async { while !cancel.is_cancelled() { tokio::time::sleep(Duration::from_millis(25)).await; } } => Err(ControlError::new("EPISODE_CANCELLED").in_phase("prepare")),
                            }
                        })?;
                        let remaining = remaining.saturating_sub(started.elapsed().as_millis() as u64);
                        if remaining == 0 { return Err(ControlError::new("INPUT_TRANSFER_TIMEOUT").in_phase("prepare")); }
                        let mut prepared = resumed.clone();
                        prepared["remaining_timeout_ms"] = serde_json::json!(remaining);
                        this.executor.execute(&prepared, files, &cancel)
                    }))
                    .unwrap_or_else(|_| Err(ControlError::new("EXECUTOR_PANICKED")));
                    if let Ok(mut active) = this.active.lock()
                        && active.get(&id).is_some_and(|v| v.attempt == attempt)
                    {
                        active.remove(&id);
                    }
                    result
                },
                |plan| this.executor.recover(plan),
            );
            if matches!(&result, Ok(Some(_))) {
                this.results_ready.notify_one();
            } else if let Err(error) = result {
                eprintln!("Worker resume completion failed: {} {}", error.code, error);
            }
        })
        .await
        .map_err(|_| ControlError::new("WORKER_RESUME_TASK_FAILED"))?;
        Ok(())
    }

    pub fn cancel_episode(&self, id: &str) -> Result<()> {
        self.service.request_cancel(id)?;
        if let Some(active) = self
            .active
            .lock()
            .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?
            .get(id)
        {
            active.cancel.cancel();
        }
        Ok(())
    }
}
