//! Admission acknowledgement follows the durable Worker claim, never precedes it.
use crate::application::episode_service::WorkerEpisodeService;
use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::Mutex;
use std::sync::atomic::AtomicBool;
use std::sync::atomic::AtomicUsize;
use std::sync::atomic::Ordering;
use std::time::Duration;
use tonic::Request;
use tonic::Response;
use tonic::Status;
use uenv_common::storage::LocalFileStore;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::auth;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;
use uenv_runtime::rpc::RpcCancellation;

pub trait AttemptExecutor: Send + Sync + 'static {
    fn ready_preparations(&self) -> Vec<Value> {
        Vec::new()
    }
    fn recover(&self, _plan: &Value) -> Result<()> {
        Err(ControlError::new("CLEANUP_NOT_CONFIRMED"))
    }
    fn execute(
        &self,
        dispatch: &Value,
        files: &mut LocalFileStore,
        cancellation: &RpcCancellation,
    ) -> Result<Value>;
}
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
pub struct WorkerGrpc {
    service: Arc<WorkerEpisodeService>,
    schema: Arc<ContractSchema>,
    token: String,
    server_endpoint: String,
    reporting: Arc<tokio::sync::Mutex<()>>,
    executor: Arc<dyn AttemptExecutor>,
    active: Arc<Mutex<BTreeMap<String, Active>>>,
    draining: Arc<AtomicBool>,
    admission: Arc<Mutex<()>>,
    inflight: Arc<AtomicUsize>,
    health: Option<tonic_health::server::HealthReporter>,
}
impl WorkerGrpc {
    pub fn new(
        service: Arc<WorkerEpisodeService>,
        schema: Arc<ContractSchema>,
        token: String,
        executor: Arc<dyn AttemptExecutor>,
        server_endpoint: String,
    ) -> Result<Self> {
        if token.len() < 32 {
            return Err(ControlError::new("WORKER_TOKEN_TOO_SHORT"));
        }
        Ok(Self {
            service,
            schema,
            token,
            server_endpoint,
            reporting: Default::default(),
            executor,
            active: Default::default(),
            draining: Default::default(),
            admission: Default::default(),
            inflight: Default::default(),
            health: None,
        })
    }
    pub fn with_health(mut self, health: tonic_health::server::HealthReporter) -> Self {
        self.health = Some(health);
        self
    }
    async fn update_health(&self) -> Result<()> {
        if let Some(health) = &self.health {
            let status =
                if self.draining.load(Ordering::SeqCst) || self.service.has_pending_cleanup()? {
                    tonic_health::ServingStatus::NotServing
                } else {
                    tonic_health::ServingStatus::Serving
                };
            for name in ["", "uenv.v1.WorkerService"] {
                health.set_service_status(name, status).await;
            }
        }
        Ok(())
    }
    pub fn begin_drain(&self) {
        let _gate = self.admission.lock().unwrap_or_else(|e| e.into_inner());
        self.draining.store(true, Ordering::SeqCst);
    }
    pub fn has_unfinished(&self) -> Result<bool> {
        Ok(self.inflight.load(Ordering::SeqCst) > 0
            || !self.service.heartbeat()?["active_leases"]
                .as_array()
                .unwrap()
                .is_empty())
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
    fn request<T>(&self, message: T) -> std::result::Result<Request<T>, Status> {
        let mut request = Request::new(message);
        request.metadata_mut().insert(
            "authorization",
            format!("Bearer {}", self.token)
                .parse()
                .map_err(|_| Status::internal("INVALID_WORKER_TOKEN"))?,
        );
        Ok(request)
    }
    /// Failed report transmissions retain the immutable outbox for retry.
    pub async fn report_results(&self) -> std::result::Result<(), Status> {
        let _guard = self.reporting.lock().await;
        let reports = self.service.pending_reports().map_err(status)?;
        if reports.is_empty() {
            return Ok(());
        }
        let mut client = crate::infrastructure::file_client::connect(&self.server_endpoint).await?;
        let mut first_error = None;
        for report in reports {
            let outcome = async {
                crate::infrastructure::file_client::upload_result_files(
                    &mut client,
                    &self.token,
                    self.service.files_directory().to_path_buf(),
                    &report,
                    self.schema.clone(),
                )
                .await?;
                let message =
                    wire::from_json("ResultReport", &report, &self.schema).map_err(status)?;
                let ack = client
                    .report_result(self.request(message)?)
                    .await?
                    .into_inner();
                if ack.accepted == Some(true) {
                    self.service.acknowledge(&report).map_err(status)?;
                } else {
                    return Err(Status::failed_precondition("RESULT_NOT_ACCEPTED"));
                }
                Ok::<(), Status>(())
            }
            .await;
            if let Err(error) = outcome {
                // Keep this row in the durable outbox, but do not starve other attempts.
                eprintln!(
                    "Result report deferred for {} attempt {}: {}",
                    report["result"]["episode_id"], report["result"]["attempt_id"], error
                );
                first_error.get_or_insert(error);
            }
        }
        first_error.map_or(Ok(()), Err)
    }
    pub async fn synchronize(&self) -> std::result::Result<(), Status> {
        let service = self.service.clone();
        let executor = self.executor.clone();
        tokio::task::spawn_blocking(move || service.retry_cleanup(|plan| executor.recover(plan)))
            .await
            .map_err(|_| Status::internal("CLEANUP_RETRY_TASK_FAILED"))?
            .map_err(status)?;
        self.update_health().await.map_err(status)?;
        let channel = tonic::transport::Endpoint::from_shared(self.server_endpoint.clone())
            .map_err(|_| Status::invalid_argument("INVALID_SERVER_ENDPOINT"))?
            .connect_timeout(Duration::from_secs(2))
            .timeout(Duration::from_secs(5))
            .connect()
            .await
            .map_err(|_| Status::unavailable("SERVER_UNAVAILABLE"))?;
        let mut client = pb::control_plane_service_client::ControlPlaneServiceClient::new(channel);
        let registration = wire::from_json(
            "WorkerRegistration",
            self.service.registration(),
            &self.schema,
        )
        .map_err(status)?;
        client.register_worker(self.request(registration)?).await?;
        let mut heartbeat_value = self.service.heartbeat().map_err(status)?;
        let executor = self.executor.clone();
        heartbeat_value["ready_preparations"] = serde_json::json!(
            tokio::task::spawn_blocking(move || executor.ready_preparations())
                .await
                .unwrap_or_default()
        );

        heartbeat_value["draining"] = Value::Bool(
            self.draining.load(Ordering::SeqCst)
                || self.service.has_pending_cleanup().map_err(status)?,
        );
        let heartbeat =
            wire::from_json("Heartbeat", &heartbeat_value, &self.schema).map_err(status)?;
        client.worker_heartbeat(self.request(heartbeat)?).await?;
        for confirmation in self.service.pending_cleanups().map_err(status)? {
            let message = wire::from_json("CleanupConfirmation", &confirmation, &self.schema)
                .map_err(status)?;
            if client
                .confirm_cleanup(self.request(message)?)
                .await?
                .into_inner()
                .accepted
                == Some(true)
            {
                self.service
                    .acknowledge_cleanup(&confirmation)
                    .map_err(status)?;
            }
        }
        Ok(())
    }
}
fn status(error: ControlError) -> Status {
    Status::failed_precondition(error.code)
}
fn ack() -> Response<pb::Ack> {
    Response::new(pb::Ack {
        accepted: Some(true),
        code: Some("OK".into()),
        message: Some(String::new()),
    })
}
#[tonic::async_trait]
impl pb::worker_service_server::WorkerService for WorkerGrpc {
    async fn abort_dispatch(
        &self,
        request: Request<pb::DispatchRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        let dispatch =
            wire::to_json("DispatchRequest", request.get_ref(), &self.schema).map_err(status)?;
        if !self.service.abort_unclaimed(&dispatch).map_err(status)? {
            let id = dispatch["plan"]["episode_id"].as_str().unwrap();
            if let Some(active) = self
                .active
                .lock()
                .map_err(|_| Status::internal("WORKER_ACTIVE_LOCK_POISONED"))?
                .get(id)
                && active.attempt == dispatch["plan"]["attempt_id"].as_u64().unwrap()
            {
                active.cancel.cancel();
            }
        }
        Ok(ack())
    }
    async fn drain_worker(
        &self,
        request: Request<pb::WorkerDrainRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        let value =
            wire::to_json("WorkerDrainRequest", request.get_ref(), &self.schema).map_err(status)?;
        if value["worker_id"] != self.service.registration()["worker_id"] {
            return Err(Status::permission_denied("WORKER_IDENTITY_MISMATCH"));
        }
        self.begin_drain();
        self.update_health().await.map_err(status)?;
        let ready = self.inflight.load(Ordering::SeqCst) == 0
            && self.service.ready_to_stop().map_err(status)?;
        Ok(Response::new(pb::Ack {
            accepted: Some(ready),
            code: Some(if ready { "DRAINED" } else { "DRAINING" }.into()),
            message: Some(String::new()),
        }))
    }
    async fn dispatch(
        &self,
        request: Request<pb::DispatchRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        if self.draining.load(Ordering::SeqCst) {
            return Err(Status::unavailable("WORKER_DRAINING"));
        }
        let dispatch =
            wire::to_json("DispatchRequest", request.get_ref(), &self.schema).map_err(status)?;
        let inflight = {
            let _gate = self
                .admission
                .lock()
                .map_err(|_| Status::internal("WORKER_ADMISSION_LOCK_POISONED"))?;
            if self.draining.load(Ordering::SeqCst) {
                return Err(Status::unavailable("WORKER_DRAINING"));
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
                            let transfer = crate::infrastructure::file_client::download_inputs(
                                &this.server_endpoint, &this.token, this.service.files_directory().to_path_buf(), &dispatch, &this.schema,
                            );
                            tokio::select! {
                                result = tokio::time::timeout(Duration::from_millis(remaining), transfer) => {
                                    result.map_err(|_| ControlError::new("INPUT_TRANSFER_TIMEOUT").in_phase("prepare"))?
                                        .map_err(|error| {
                                            eprintln!("Input file delivery: {} {}", error.code(), error.message());
                                            let failure = match error.code() {
                                                tonic::Code::Unavailable | tonic::Code::DeadlineExceeded | tonic::Code::ResourceExhausted | tonic::Code::Internal | tonic::Code::Unknown => ControlError::retryable("INPUT_TRANSFER_FAILED"),
                                                _ => ControlError::new("INPUT_TRANSFER_FAILED"),
                                            };
                                            failure.in_phase("prepare")
                                        })?;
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
            if let Some(tx) = tx.take() {
                let _ = tx.send(result.map(|_| ()).map_err(status));
            } else if let Err(error) = result {
                eprintln!("Worker attempt completion failed: {} {}", error.code, error);
            }
        });
        rx.await
            .map_err(|_| Status::internal("WORKER_ADMISSION_TASK_FAILED"))??;
        Ok(ack())
    }
    async fn cancel_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        let value =
            wire::to_json("CancelRequest", request.get_ref(), &self.schema).map_err(status)?;
        let id = value["episode_id"].as_str().unwrap();
        self.service.request_cancel(id).map_err(status)?;
        if let Some(active) = self
            .active
            .lock()
            .map_err(|_| Status::internal("WORKER_ACTIVE_LOCK_POISONED"))?
            .get(id)
        {
            active.cancel.cancel();
        }
        Ok(ack())
    }
}
