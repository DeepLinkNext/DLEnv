//! gRPC protocol adapter for Worker application coordination.
use crate::application::coordinator::WorkerCoordinator;
use std::sync::Arc;
use tonic::{Request, Response, Status};
use uenv_contracts::{ContractSchema, ControlError, Result, protocol as pb, wire};

#[derive(Clone)]
pub struct WorkerGrpc {
    coordinator: Arc<WorkerCoordinator>,
    schema: Arc<ContractSchema>,
    health: Option<tonic_health::server::HealthReporter>,
}
impl WorkerGrpc {
    pub fn new(coordinator: Arc<WorkerCoordinator>, schema: Arc<ContractSchema>) -> Self {
        Self {
            coordinator,
            schema,
            health: None,
        }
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
        negotiated_capabilities: Vec::new(),
        accepted: Some(true),
        code: Some("OK".into()),
        message: Some(String::new()),
    })
}
#[tonic::async_trait]
impl pb::worker_service_server::WorkerService for WorkerGrpc {
    async fn prepare_resources(
        &self,
        request: Request<pb::PreparationRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value =
            wire::to_json("PreparationRequest", request.get_ref(), &self.schema).map_err(status)?;
        self.coordinator
            .prepare_resources(value)
            .await
            .map_err(status)?;
        Ok(ack())
    }
    async fn cancel_preparation(
        &self,
        request: Request<pb::PreparationCancellation>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value = wire::to_json("PreparationCancellation", request.get_ref(), &self.schema)
            .map_err(status)?;
        self.coordinator
            .cancel_preparation(&value)
            .map_err(status)?;
        Ok(ack())
    }
    async fn abort_dispatch(
        &self,
        request: Request<pb::DispatchRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let dispatch = wire::decode_json("DispatchRequest", request.get_ref()).map_err(status)?;
        let coordinator = self.coordinator.clone();
        tokio::task::spawn_blocking(move || coordinator.abort_dispatch(&dispatch))
            .await
            .map_err(|_| Status::internal("WORKER_ABORT_TASK_FAILED"))?
            .map_err(status)?;
        Ok(ack())
    }
    async fn drain_worker(
        &self,
        request: Request<pb::WorkerDrainRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value =
            wire::to_json("WorkerDrainRequest", request.get_ref(), &self.schema).map_err(status)?;
        let ready = self
            .coordinator
            .drain(&value["worker_id"])
            .map_err(status)?;
        self.update_health().await.map_err(status)?;
        Ok(Response::new(pb::Ack {
            negotiated_capabilities: Vec::new(),
            accepted: Some(ready),
            code: Some(if ready { "DRAINED" } else { "DRAINING" }.into()),
            message: Some(String::new()),
        }))
    }
    async fn dispatch(
        &self,
        request: Request<pb::DispatchRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let dispatch = wire::decode_json("DispatchRequest", request.get_ref()).map_err(status)?;
        self.coordinator.dispatch(dispatch).await.map_err(status)?;
        Ok(ack())
    }
    async fn cancel_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value =
            wire::to_json("CancelRequest", request.get_ref(), &self.schema).map_err(status)?;
        let coordinator = self.coordinator.clone();
        tokio::task::spawn_blocking(move || {
            coordinator.cancel_episode(value["episode_id"].as_str().unwrap())
        })
        .await
        .map_err(|_| Status::internal("WORKER_CANCEL_TASK_FAILED"))?
        .map_err(status)?;
        Ok(ack())
    }
    async fn pause_episode(
        &self,
        request: Request<pb::DispatchRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value = wire::decode_json("DispatchRequest", request.get_ref()).map_err(status)?;
        self.coordinator
            .pause_episode(value)
            .await
            .map_err(status)?;
        Ok(ack())
    }
    async fn get_instance_state(
        &self,
        request: Request<pb::InstanceRequest>,
    ) -> std::result::Result<Response<pb::InstanceState>, Status> {
        let value =
            wire::to_json("InstanceRequest", request.get_ref(), &self.schema).map_err(status)?;
        let state = self
            .coordinator
            .instance_state(
                value["episode_id"].as_str().unwrap(),
                value["attempt_id"].as_u64().unwrap(),
            )
            .map_err(status)?
            .ok_or_else(|| Status::not_found("INSTANCE_STATE_NOT_FOUND"))?;
        wire::from_json("InstanceState", &state, &self.schema)
            .map(Response::new)
            .map_err(status)
    }
    async fn get_instance_operation(
        &self,
        request: Request<pb::InstanceOperationRequest>,
    ) -> std::result::Result<Response<pb::InstanceOperation>, Status> {
        let value = wire::to_json("InstanceOperationRequest", request.get_ref(), &self.schema)
            .map_err(status)?;
        let operation = self
            .coordinator
            .instance_operation(
                value["episode_id"].as_str().unwrap(),
                value["attempt_id"].as_u64().unwrap(),
                value["operation_id"].as_str().unwrap(),
            )
            .map_err(status)?
            .ok_or_else(|| Status::not_found("INSTANCE_OPERATION_NOT_FOUND"))?;
        wire::from_json("InstanceOperation", &operation, &self.schema)
            .map(Response::new)
            .map_err(status)
    }
    async fn proxy_instance_interaction(
        &self,
        request: Request<pb::InstanceInteractionRequest>,
    ) -> std::result::Result<Response<pb::InstanceInteractionResponse>, Status> {
        let value = wire::to_json(
            "InstanceInteractionRequest",
            request.get_ref(),
            &self.schema,
        )
        .map_err(status)?;
        let coordinator = self.coordinator.clone();
        let response = tokio::task::spawn_blocking(move || coordinator.proxy_instance(&value))
            .await
            .map_err(|_| Status::internal("INSTANCE_PROXY_TASK_FAILED"))?
            .map_err(status)?;
        let response = wire::from_json("InstanceInteractionResponse", &response, &self.schema)
            .map_err(status)?;
        Ok(Response::new(response))
    }
    async fn close_instance(
        &self,
        request: Request<pb::InstanceCloseRequest>,
    ) -> std::result::Result<Response<pb::Ack>, Status> {
        let value = wire::to_json("InstanceCloseRequest", request.get_ref(), &self.schema)
            .map_err(status)?;
        let coordinator = self.coordinator.clone();
        tokio::task::spawn_blocking(move || coordinator.close_instance(&value))
            .await
            .map_err(|_| Status::internal("INSTANCE_CLOSE_TASK_FAILED"))?
            .map_err(status)?;
        Ok(ack())
    }
}
