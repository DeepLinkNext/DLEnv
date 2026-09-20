//! gRPC protocol adapter for Worker application coordination.
use crate::application::coordinator::WorkerCoordinator;
use std::sync::Arc;
use tonic::{Request, Response, Status};
use uenv_contracts::{ContractSchema, ControlError, Result, auth, protocol as pb, wire};

#[derive(Clone)]
pub struct WorkerGrpc {
    coordinator: Arc<WorkerCoordinator>,
    schema: Arc<ContractSchema>,
    token: String,
    health: Option<tonic_health::server::HealthReporter>,
}
impl WorkerGrpc {
    pub fn new(
        coordinator: Arc<WorkerCoordinator>,
        schema: Arc<ContractSchema>,
        token: String,
    ) -> Result<Self> {
        if token.len() < 32 {
            return Err(ControlError::new("WORKER_TOKEN_TOO_SHORT"));
        }
        Ok(Self {
            coordinator,
            schema,
            token,
            health: None,
        })
    }
    pub fn with_health(mut self, health: tonic_health::server::HealthReporter) -> Self {
        self.health = Some(health);
        self
    }
    pub async fn update_health(&self) -> Result<()> {
        if let Some(health) = &self.health {
            let status = if self.coordinator.is_serving()? {
                tonic_health::ServingStatus::Serving
            } else {
                tonic_health::ServingStatus::NotServing
            };
            for name in ["", "uenv.v1.WorkerService"] {
                health.set_service_status(name, status).await;
            }
        }
        Ok(())
    }
}
fn status(error: ControlError) -> Status {
    match error.code.as_str() {
        "WORKER_DRAINING" => Status::unavailable(error.code),
        "WORKER_IDENTITY_MISMATCH" => Status::permission_denied(error.code),
        "WORKER_ACTIVE_LOCK_POISONED"
        | "WORKER_ADMISSION_LOCK_POISONED"
        | "WORKER_ADMISSION_TASK_FAILED" => Status::internal(error.code),
        _ => Status::failed_precondition(error.code),
    }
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
        self.coordinator.abort_dispatch(&dispatch).map_err(status)?;
        Ok(ack())
    }
    async fn drain_worker(
        &self,
        request: Request<pb::WorkerDrainRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        let value =
            wire::to_json("WorkerDrainRequest", request.get_ref(), &self.schema).map_err(status)?;
        let ready = self
            .coordinator
            .drain(&value["worker_id"])
            .map_err(status)?;
        self.update_health().await.map_err(status)?;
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
        let dispatch =
            wire::to_json("DispatchRequest", request.get_ref(), &self.schema).map_err(status)?;
        self.coordinator.dispatch(dispatch).await.map_err(status)?;
        Ok(ack())
    }
    async fn cancel_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        auth::authenticate(request.metadata(), &self.token)?;
        let value =
            wire::to_json("CancelRequest", request.get_ref(), &self.schema).map_err(status)?;
        self.coordinator
            .cancel_episode(value["episode_id"].as_str().unwrap())
            .map_err(status)?;
        Ok(ack())
    }
}
