//! Coordinates durable admission, attempt lifetime, cleanup and outbox delivery.
use crate::application::episode_service::WorkerEpisodeService;
use crate::application::ports::{AttemptExecutor, WorkerServer};
use futures::{StreamExt, stream};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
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

/// Both initial execution and same-attempt resume publish their cancellation
/// token under the same lock used by AbortDispatch. The durable cancellation
/// check must happen inside that lock, before publication, so neither side can
/// miss the other's update. Callers enter after releasing the Worker ledger.
fn activate_attempt(
    active: &Mutex<BTreeMap<String, Active>>,
    id: &str,
    attempt: u64,
    cancelled: impl FnOnce() -> Result<bool>,
) -> Result<RpcCancellation> {
    let mut active = active
        .lock()
        .map_err(|_| ControlError::new("WORKER_ACTIVE_LOCK_POISONED"))?;
    let cancel = RpcCancellation::default();
    if cancelled()? {
        cancel.cancel();
    }
    active.insert(
        id.to_owned(),
        Active {
            attempt,
            cancel: cancel.clone(),
        },
    );
    Ok(cancel)
}

struct PreparationJob {
    generation: u64,
    stop: Arc<AtomicBool>,
    deadline: Arc<AtomicU64>,
}

fn permanent_result_reject(error: &ControlError) -> bool {
    matches!(
        error.code.as_str(),
        "INVALID_EPISODE_STATE" | "STALE_RESULT_LEASE" | "RESULT_ALREADY_ACCEPTED"
    )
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
    preparations: Arc<Mutex<BTreeMap<String, PreparationJob>>>,
    draining: Arc<AtomicBool>,
    synchronized: Arc<AtomicBool>,
    admission: Arc<Mutex<()>>,
    inflight: Arc<AtomicUsize>,
    recovering: Arc<AtomicUsize>,
    recovery_serial: Arc<tokio::sync::Mutex<()>>,
}
impl WorkerCoordinator {
    pub fn new(
        service: Arc<WorkerEpisodeService>,
        executor: Arc<dyn AttemptExecutor>,
        server: Arc<dyn WorkerServer>,
        preparation: Arc<super::prewarm::PrewarmManager>,
    ) -> Self {
        let recovering = service.recovering.clone();
        Self {
            service,
            preparation,
            executor,
            server,
            reporting: Default::default(),
            results_ready: Default::default(),
            active: Default::default(),
            preparations: Default::default(),
            draining: Default::default(),
            synchronized: Default::default(),
            admission: Default::default(),
            inflight: Default::default(),
            recovering,
            recovery_serial: Default::default(),
        }
    }
    pub async fn prepare_resources(&self, request: Value) -> Result<()> {
        use uenv_contracts::{string, u64_field};
        self.service
            .schema()
            .validate("PreparationRequest", &request)?;
        let registration = self.service.registration();
        if request["worker_id"] != registration["worker_id"]
            || request["worker_instance"] != registration["instance_id"]
        {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        if self.draining.load(Ordering::SeqCst) {
            return Err(ControlError::new("WORKER_DRAINING"));
        }
        if self.recovering.load(Ordering::SeqCst) != 0 {
            return Err(ControlError::new("WORKER_RECOVERING"));
        }
        let id = string(&request, "preparation_id")?.to_owned();
        if id != uenv_common::preparation::key(&request["selection"])? {
            return Err(ControlError::new("PREPARATION_SELECTION_MISMATCH"));
        }
        let generation = u64_field(&request, "generation")?;
        let stop = Arc::new(AtomicBool::new(false));
        let deadline = Arc::new(AtomicU64::new(u64_field(&request, "deadline_at_ms")?));
        {
            let mut active = self
                .preparations
                .lock()
                .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
            if let Some(old) = active.get(&id) {
                if old.generation >= generation {
                    if old.generation == generation {
                        old.deadline
                            .fetch_max(deadline.load(Ordering::SeqCst), Ordering::SeqCst);
                    }
                    return Ok(());
                }
                old.stop.store(true, Ordering::SeqCst);
                return Err(ControlError::new(
                    "PREPARATION_PREVIOUS_GENERATION_STOPPING",
                ));
            }
            if self.service.replay_preparation(&request)? {
                self.results_ready.notify_one();
                return Ok(());
            }
            self.service.preparation_pressure_check()?;
            if active.len() >= self.preparation.queue_capacity() {
                return Err(ControlError::new("PREPARATION_QUEUE_FULL"));
            }
            active.insert(
                id.clone(),
                PreparationJob {
                    generation,
                    stop: stop.clone(),
                    deadline: deadline.clone(),
                },
            );
        }
        let mut report = request.clone();
        report.as_object_mut().unwrap().remove("selection");
        report.as_object_mut().unwrap().remove("deadline_at_ms");
        report["state"] = serde_json::json!("preparing");
        if let Err(error) = self.service.save_preparation(&request, &report) {
            let mut active = self.preparations.lock().unwrap_or_else(|e| e.into_inner());
            if active
                .get(&id)
                .is_some_and(|current| current.generation == generation)
            {
                active.remove(&id);
            }
            return Err(error);
        }
        let this = self.clone();
        tokio::spawn(async move {
            let acquire = this.preparation.slots.clone().acquire_owned();
            use uenv_common::ports::{Clock, SystemClock};
            let cancelled = async {
                while !stop.load(Ordering::SeqCst)
                    && SystemClock.unix_time_ms() < deadline.load(Ordering::SeqCst)
                {
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            };
            let acquired = tokio::select! {
                result = acquire => result.ok(),
                _ = cancelled => None,
            };
            let result = match acquired {
                Some(permit) => {
                    let prep = this.preparation.clone();
                    let selection = request["selection"].clone();
                    let stop = stop.clone();
                    tokio::task::spawn_blocking(move || {
                        let _permit = permit;
                        prep.prepare_selection(
                            &selection,
                            || deadline.load(Ordering::SeqCst),
                            &stop,
                        )
                        .map(|_| ())
                    })
                    .await
                    .unwrap_or_else(|_| Err(ControlError::new("PREPARATION_TASK_FAILED")))
                }
                _ => Err(ControlError::new("PREPARATION_TIMEOUT")),
            };
            match result {
                Ok(()) => {
                    report["state"] = serde_json::json!(if stop.load(Ordering::SeqCst) {
                        "cancelled"
                    } else {
                        "ready"
                    })
                }
                Err(error) => {
                    report["state"] = serde_json::json!(if stop.load(Ordering::SeqCst) {
                        "cancelled"
                    } else {
                        "failed"
                    });
                    report["error_code"] = serde_json::json!(error.code);
                }
            }
            if let Err(error) = this.service.save_preparation(&request, &report) {
                eprintln!("Preparation persistence: {}", error.code);
            }
            if let Ok(mut active) = this.preparations.lock() {
                if active
                    .get(&id)
                    .is_some_and(|current| current.generation == generation)
                {
                    active.remove(&id);
                }
            }
            this.results_ready.notify_one();
        });
        Ok(())
    }
    pub fn cancel_preparation(&self, request: &Value) -> Result<()> {
        self.service
            .schema()
            .validate("PreparationCancellation", request)?;
        if request["worker_id"] != self.service.registration()["worker_id"]
            || request["worker_instance"] != self.service.registration()["instance_id"]
        {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        if let Some(job) = self
            .preparations
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .get(request["preparation_id"].as_str().unwrap())
        {
            if job.generation == request["generation"].as_u64().unwrap() {
                job.stop.store(true, Ordering::SeqCst);
                return Ok(());
            }
        }
        // Also acknowledge cancellation after completion or process recovery.
        // Active jobs acknowledge only after their subprocess and leases exit.
        let mut report = request.clone();
        report["state"] = serde_json::json!("cancelled");
        self.service.save_preparation(request, &report)?;
        self.results_ready.notify_one();
        Ok(())
    }

    pub fn is_serving(&self) -> Result<bool> {
        Ok(self.synchronized.load(Ordering::SeqCst)
            && self.preparation.is_ready()
            && !self.draining.load(Ordering::SeqCst)
            && self.recovering.load(Ordering::SeqCst) == 0
            && !self.service.has_pending_cleanup()?)
    }

    /// Public projection; the service's session handle is private backend
    /// state required by exec/close and must never cross the RPC boundary.
    pub fn instance_state(&self, episode_id: &str, attempt_id: u64) -> Result<Option<Value>> {
        Ok(self
            .service
            .instance_state(episode_id, attempt_id)?
            .map(|session| {
                let mut state = json!({
                    "episode_id": episode_id,
                    "state": session["state"],
                    "updated_at_ms": session["updated_at_ms"],
                });
                if let Some(error) = session.get("error") {
                    state["error"] = error.clone();
                }
                state
            }))
    }

    pub fn instance_operation(
        &self,
        episode_id: &str,
        attempt_id: u64,
        operation_id: &str,
    ) -> Result<Option<Value>> {
        Ok(self
            .service
            .instance_operation(episode_id, attempt_id, operation_id)?
            .map(|operation| {
                // The ledger's payload digest is private idempotency state;
                // both Server transports consume the same public RPC shape.
                json!({
                    "operation_id": operation_id,
                    "state": operation["state"],
                    "response": operation["response"],
                    "updated_at_ms": operation["updated_at_ms"],
                })
            }))
    }
    pub fn proxy_instance(&self, request: &Value) -> Result<Value> {
        let result = self.service.proxy_instance(request);
        self.results_ready.notify_one();
        result
    }
    pub fn close_instance(&self, request: &Value) -> Result<Value> {
        let result = self.service.close_instance(request);
        self.results_ready.notify_one();
        result
    }
    pub fn drain(&self, worker_id: &Value) -> Result<bool> {
        if worker_id != &self.service.registration()["worker_id"] {
            return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
        }
        self.begin_drain();
        self.is_drained()
    }
    pub fn is_drained(&self) -> Result<bool> {
        Ok(self.inflight.load(Ordering::SeqCst) == 0
            && self
                .preparations
                .lock()
                .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
                .is_empty()
            && self.service.ready_to_stop()?)
    }
    pub fn begin_drain(&self) {
        let _gate = self.admission.lock().unwrap_or_else(|e| e.into_inner());
        self.draining.store(true, Ordering::SeqCst);
        for job in self
            .preparations
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .values()
        {
            job.stop.store(true, Ordering::SeqCst);
        }
    }
    pub fn cancel_active(&self) -> Result<()> {
        self.service.cancel_instances()?;
        if !self.service.pending_reports()?.is_empty() {
            self.results_ready.notify_one();
        }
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
        use uenv_common::ports::{Clock, SystemClock};
        // Instance expiry closes containers and can block for the bounded
        // docker timeouts; run it on the blocking pool so it never occupies a
        // runtime thread (small Workers have exactly one). Failures must not
        // stop the whole outbox.
        let service = self.service.clone();
        let now = SystemClock.unix_time_ms();
        match tokio::task::spawn_blocking(move || service.expire_instances(now)).await {
            Ok(Ok(())) => {}
            Ok(Err(error)) => {
                eprintln!("Worker instance expiry deferred: {} {}", error.code, error)
            }
            Err(error) => eprintln!("Worker instance expiry task failed: {error}"),
        }
        if let Err(error) = self
            .preparation
            .flush_invalidations(|key| self.service.invalidate_preparation(key))
        {
            eprintln!(
                "Worker preparation invalidation deferred: {} {}",
                error.code, error
            );
        }
        // A failing preparation row keeps its outbox entry for the next cycle;
        // it must not starve the result reports below.
        let preparations = match self.service.preparation_reports() {
            Ok(preparations) => preparations,
            Err(error) => {
                eprintln!(
                    "Worker preparation reports deferred: {} {}",
                    error.code, error
                );
                Vec::new()
            }
        };
        for report in preparations {
            if self.server.report_preparation(&report).await.is_ok() {
                if let Err(error) = self.service.acknowledge_preparation(&report) {
                    eprintln!("Worker preparation ack deferred: {} {}", error.code, error);
                }
            }
        }

        let _guard = self.reporting.lock().await;
        let mut first_error = None;
        // Keep one outbox snapshot in flight, but let independent attempts
        // upload concurrently. Bound the number of open streams and buffers;
        // a slow or rejected report must not serialize every completed task.
        let reports = self.service.pending_reports()?;
        let mut deliveries = stream::iter(reports)
            .map(|report| async move {
                let outcome = async {
                    self.service.reporting(&report);
                    if !self
                        .server
                        .report_result(
                            &report,
                            self.service.files_directory(),
                            self.service.execution_schema(&report["result"])?,
                        )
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
            match outcome {
                Ok(()) => {}
                Err(error) if permanent_result_reject(&error) => {
                    // Server already closed this attempt (cancel/timeout race or
                    // foreign lease). Keep retrying only for transport/transient
                    // failures; otherwise the outbox wedges Worker forever.
                    eprintln!(
                        "Result report discarded for {} attempt {}: {}",
                        report["result"]["episode_id"], report["result"]["attempt_id"], error
                    );
                    if let Err(ack_error) = self.service.acknowledge_delivery(&report, false) {
                        first_error.get_or_insert(ack_error);
                    }
                }
                Err(error) => {
                    eprintln!(
                        "Result report deferred for {} attempt {}: {}",
                        report["result"]["episode_id"], report["result"]["attempt_id"], error
                    );
                    first_error.get_or_insert(error);
                }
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
        // Heartbeat first: cleanup/orphan retries must never silence the Worker
        // from the control plane (seen_at_ms > 15s skips all dispatch).
        let mut heartbeat = self.service.heartbeat()?;
        if let Some(memory) = heartbeat
            .pointer("/resource_observation/available_bytes")
            .cloned()
        {
            heartbeat["available_resources"] = json!({"memory_bytes": memory});
        } else if let Some(available) = self
            .executor
            .available_resources(self.service.registration())
        {
            heartbeat["available_resources"] = available;
        }
        heartbeat["ready_preparations"] = serde_json::json!(self.preparation.advisory_keys());
        heartbeat["preparation_ready"] = Value::Bool(self.preparation.is_ready());
        let pending_cleanup = self.service.has_pending_cleanup().unwrap_or(true);
        heartbeat["draining"] = Value::Bool(
            self.draining.load(Ordering::SeqCst)
                || self.recovering.load(Ordering::SeqCst) != 0
                || pending_cleanup,
        );
        self.server
            .heartbeat(self.service.registration(), &heartbeat)
            .await?;

        let service = self.service.clone();
        let executor = self.executor.clone();
        if let Err(error) = tokio::task::spawn_blocking(move || {
            if let Err(error) = service.retry_cleanup(|plan| executor.recover(plan)) {
                eprintln!(
                    "Worker cleanup retry deferred: {} {}",
                    error.code, error
                );
            }
            if let Err(error) = service.retry_instance_orphans() {
                eprintln!(
                    "Worker instance orphan retry deferred: {} {}",
                    error.code, error
                );
            }
        })
        .await
        {
            eprintln!("Worker cleanup retry task failed: {error}");
        }

        match self.service.pending_cleanups() {
            Ok(confirmations) => {
                for confirmation in confirmations {
                    match self.server.confirm_cleanup(&confirmation).await {
                        Ok(true) => {
                            if let Err(error) = self.service.acknowledge_cleanup(&confirmation) {
                                eprintln!(
                                    "Worker cleanup ack deferred: {} {}",
                                    error.code, error
                                );
                            }
                        }
                        Ok(false) => {}
                        Err(error) => {
                            eprintln!(
                                "Worker cleanup confirm deferred: {} {}",
                                error.code, error
                            );
                        }
                    }
                }
            }
            Err(error) => {
                eprintln!(
                    "Worker pending cleanup listing deferred: {} {}",
                    error.code, error
                );
            }
        }
        Ok(())
    }
    pub fn abort_dispatch(&self, dispatch: &Value) -> Result<()> {
        if self.service.abort_dispatch(dispatch)? {
            // An unclaimed dispatch or an interactive session has already
            // persisted its terminal result; no Agent runner will notify us.
            self.results_ready.notify_one();
        } else {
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
    fn prepared_snapshot(
        &self,
        plan: &Value,
    ) -> Result<Option<Arc<super::preparation_snapshot::PreparedSnapshot>>> {
        match self.preparation.admit(plan) {
            Err(error) if error.code == "RESOURCES_NOT_PREPARED" => {
                if let Some(selection) = uenv_common::preparation::selection(plan)? {
                    self.service
                        .invalidate_preparation(&uenv_common::preparation::key(&selection)?)?;
                    self.results_ready.notify_one();
                }
                Err(error)
            }
            outcome => outcome,
        }
    }
    pub async fn dispatch(&self, dispatch: Value) -> Result<()> {
        let snapshot = self.prepared_snapshot(&dispatch["plan"])?;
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
                snapshot.as_ref().map(|s| s.schema.as_ref()).unwrap_or(this.service.schema()),
                |files| {
                    let cancel = activate_attempt(&this.active, &id, attempt, || {
                        Ok(this.draining.load(Ordering::SeqCst)
                            || this.service.is_attempt_cancelled(&id, attempt)?)
                    })?;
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
                        this.executor.execute(&prepared, snapshot.as_deref(), files, &cancel)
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
                        // InstanceStateReport.error is a string code.
                        report["error"] = match error {
                            Value::String(code) => json!(code),
                            Value::Object(object) => object
                                .get("code")
                                .or_else(|| object.get("error"))
                                .cloned()
                                .unwrap_or_else(|| json!("INSTANCE_ERROR")),
                            _ => json!("INSTANCE_ERROR"),
                        };
                    }
                    let _ = tokio::runtime::Handle::current()
                        .block_on(this.server.report_instance_state(&report));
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
    pub async fn pause_episode(&self, dispatch: Value) -> Result<()> {
        uenv_common::validation::validate_checkpoint_execution(&dispatch["plan"])?;
        // Pause can overtake the first Dispatch delivery. Reuse its admission,
        // duplicate detection and activation before recording the pause intent.
        self.dispatch(dispatch.clone()).await?;
        self.service.request_pause(&dispatch)
    }

    /// Register the entire startup batch before exposing RPC or heartbeats.
    /// Original leases stay reserved; reporting and cancellation keep running.
    pub fn recover_interrupted(&self, attempts: Vec<(Value, Value)>) -> Result<()> {
        if attempts.is_empty() {
            return Ok(());
        }
        let recovery = self.recovery_guard()?;
        self.inflight.fetch_add(1, Ordering::SeqCst);
        let inflight = Inflight(self.inflight.clone());
        let this = self.clone();
        tokio::spawn(async move {
            let (_recovery, _inflight) = (recovery, inflight);
            for (dispatch, resume) in attempts {
                if let Err(error) = this.dispatch_resume(dispatch, resume).await {
                    eprintln!("Checkpoint resume failed: {} {}", error.code, error);
                }
            }
        });
        Ok(())
    }

    fn recovery_guard(&self) -> Result<Inflight> {
        let _gate = self
            .admission
            .lock()
            .map_err(|_| ControlError::new("WORKER_ADMISSION_LOCK_POISONED"))?;
        self.recovering.fetch_add(1, Ordering::SeqCst);
        Ok(Inflight(self.recovering.clone()))
    }

    /// Re-execute an interrupted attempt from its committed checkpoint after
    /// a Worker restart. Mirrors `dispatch` admission, but the durable claim
    /// already exists, so the service resumes instead of claiming.
    pub async fn dispatch_resume(&self, dispatch: Value, resume: Value) -> Result<()> {
        let _recovery = self.recovery_guard()?;
        let _serial = self.recovery_serial.lock().await;
        match self.dispatch_resume_inner(dispatch.clone(), resume).await {
            Ok(()) => Ok(()),
            Err(error) => {
                // Preparation/deadline failures must complete the existing
                // claim through the same cleanup/outbox path as run failures.
                let this = self.clone();
                tokio::task::spawn_blocking(move || {
                    this.service.execute_resumed(
                        &dispatch,
                        this.service.schema(),
                        |_| Err(error),
                        |plan| this.executor.recover(plan),
                    )?;
                    this.results_ready.notify_one();
                    Ok(())
                })
                .await
                .map_err(|_| ControlError::new("WORKER_RESUME_TASK_FAILED"))?
            }
        }
    }

    async fn dispatch_resume_inner(&self, dispatch: Value, resume: Value) -> Result<()> {
        // Recovery uses the same fixed-selection preparation before resuming an
        // existing ledger claim; it never creates another execution attempt.
        if let Some(selection) = uenv_common::preparation::selection(&dispatch["plan"])? {
            let deadline = dispatch["plan"]["deadline_at_ms"].as_u64().unwrap();
            let preparation = self.preparation.clone();
            let stop = self.draining.clone();
            self.inflight.fetch_add(1, Ordering::SeqCst);
            let preparing = Inflight(self.inflight.clone());
            use uenv_common::ports::{Clock, SystemClock};
            let permit = tokio::time::timeout(
                Duration::from_millis(deadline.saturating_sub(SystemClock.unix_time_ms())),
                preparation.slots.clone().acquire_owned(),
            )
            .await
            .map_err(|_| ControlError::new("PREPARATION_TIMEOUT"))?
            .map_err(|_| ControlError::new("PREPARATION_CANCELLED"))?;
            tokio::task::spawn_blocking(move || {
                let (_permit, _preparing) = (permit, preparing);
                preparation.prepare_selection(&selection, || deadline, &stop)
            })
            .await
            .map_err(|_| ControlError::new("PREPARATION_TASK_FAILED"))??;
        }
        let snapshot = self.prepared_snapshot(&dispatch["plan"])?;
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
                snapshot.as_ref().map(|s| s.schema.as_ref()).unwrap_or(this.service.schema()),
                |files| {
                    let cancel = activate_attempt(&this.active, &id, attempt, || {
                        Ok(this.draining.load(Ordering::SeqCst)
                            || this.service.is_attempt_cancelled(&id, attempt)?)
                    })?;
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
                        this.executor.execute(&prepared, snapshot.as_deref(), files, &cancel)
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
        // Interactive cancellation finishes synchronously. Agent cancellation
        // only signals its runner, which notifies after persisting the result.
        if self
            .service
            .pending_reports()?
            .iter()
            .any(|report| report["result"]["episode_id"] == id)
        {
            self.results_ready.notify_one();
        }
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

#[cfg(test)]
mod cancellation_tests {
    use super::*;
    use uenv_common::ports::Cancellation;

    #[test]
    fn cancellation_cannot_fall_between_durable_check_and_active_publication() {
        let active = Mutex::new(BTreeMap::new());
        let requested = AtomicBool::new(false);
        let (checked_tx, checked_rx) = std::sync::mpsc::channel();
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let (aborting_tx, aborting_rx) = std::sync::mpsc::channel();
        std::thread::scope(|scope| {
            let active_ref = &active;
            let requested_ref = &requested;
            let registering = scope.spawn(move || {
                activate_attempt(active_ref, "episode", 1, || {
                    let cancelled = requested_ref.load(Ordering::SeqCst);
                    checked_tx.send(()).unwrap();
                    release_rx.recv_timeout(Duration::from_secs(2)).unwrap();
                    Ok(cancelled)
                })
            });
            checked_rx.recv_timeout(Duration::from_secs(2)).unwrap();
            let aborting = scope.spawn(|| {
                // AbortDispatch first persists its cancellation, releases the
                // ledger, then looks up the matching published runner token.
                requested.store(true, Ordering::SeqCst);
                let runners = match active.try_lock() {
                    Ok(runners) => {
                        aborting_tx.send(()).unwrap();
                        runners
                    }
                    Err(std::sync::TryLockError::WouldBlock) => {
                        aborting_tx.send(()).unwrap();
                        active.lock().unwrap()
                    }
                    Err(error) => panic!("active lock poisoned: {error}"),
                };
                if let Some(runner) = runners.get("episode")
                    && runner.attempt == 1
                {
                    runner.cancel.cancel();
                }
            });
            aborting_rx.recv_timeout(Duration::from_secs(2)).unwrap();
            release_tx.send(()).unwrap();
            let cancel = registering.join().unwrap().unwrap();
            aborting.join().unwrap();
            assert!(cancel.is_cancelled());
        });
    }
}
