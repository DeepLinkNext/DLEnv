//! Worker identity/decoding only; application modules own state transitions.
pub use crate::application::control_plane::ControlPlane;
use std::sync::Arc;
use tonic::Request;
use tonic::Response;
use tonic::Status;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;
fn status(error: uenv_contracts::ControlError) -> Status {
    Status::failed_precondition(error.code)
}
fn ack() -> Response<pb::Ack> {
    Response::new(pb::Ack {
        negotiated_capabilities: Vec::new(),
        accepted: Some(true),
        code: Some("OK".into()),
        message: Some(String::new()),
    })
}

#[derive(Clone)]
pub struct ControlGrpc(pub Arc<ControlPlane>);
impl ControlGrpc {
    pub fn into_service(
        self,
    ) -> tonic::service::interceptor::InterceptedService<
        pb::control_plane_service_server::ControlPlaneServiceServer<Self>,
        uenv_common::service_auth::Incoming,
    > {
        tonic::service::interceptor::InterceptedService::new(
            pb::control_plane_service_server::ControlPlaneServiceServer::new(self)
                .accept_compressed(tonic::codec::CompressionEncoding::Gzip)
                .send_compressed(tonic::codec::CompressionEncoding::Gzip)
                .max_decoding_message_size(2 * 1024 * 1024)
                .max_encoding_message_size(2 * 1024 * 1024),
            uenv_common::service_auth::Incoming("server.control"),
        )
    }
}
#[tonic::async_trait]
impl pb::control_plane_service_server::ControlPlaneService for ControlGrpc {
    async fn warm_resources(
        &self,
        request: Request<pb::ResourceWarmupRequest>,
    ) -> Result<Response<pb::ResourceWarmupStatus>, Status> {
        let worker = self.0.worker_id(request.metadata())?;
        let application = self.0.application.clone();
        tokio::task::spawn_blocking(move || {
            let app = crate::application::run_management::RunManagementApplication::new(
                application.schema.clone(),
                application.repository.clone(),
            );
            let value = wire::to_json("ResourceWarmupRequest", request.get_ref(), &app.schema)
                .map_err(status)?;
            let result = app
                .warm_worker_resources(&worker, &value, SystemClock.unix_time_ms())
                .map_err(|error| {
                    if error.code == "WORKER_IDENTITY_MISMATCH" {
                        Status::permission_denied(error.code)
                    } else {
                        status(error)
                    }
                })?;
            application.changed.notify_one();
            wire::from_json("ResourceWarmupStatus", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn report_preparation(
        &self,
        request: Request<pb::PreparationReport>,
    ) -> Result<Response<pb::Ack>, Status> {
        let worker = self.0.worker_id(request.metadata())?;
        let report = wire::to_json(
            "PreparationReport",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        self.0
            .application
            .repository
            .lock()
            .map_err(|_| Status::internal("DATABASE_LOCK_POISONED"))?
            .report_preparation(&worker, &report, SystemClock.unix_time_ms())
            .map_err(status)?;
        self.0.application.changed.notify_one();
        Ok(ack())
    }
    type ReadInputFileStream = super::file_grpc::FileStream;
    async fn read_input_file(
        &self,
        request: Request<pb::AttemptFileRequest>,
    ) -> Result<Response<Self::ReadInputFileStream>, Status> {
        let worker = self.0.worker_id(request.metadata())?;
        super::file_grpc::read_input(self.0.application.clone(), worker, request.into_inner())
    }
    async fn upload_result_file(
        &self,
        request: Request<tonic::Streaming<pb::AttemptFileChunk>>,
    ) -> Result<Response<pb::Ack>, Status> {
        let worker = self.0.worker_id(request.metadata())?;
        super::file_grpc::upload_result(self.0.application.clone(), worker, request.into_inner())
            .await
    }
    async fn register_worker(
        &self,
        request: Request<pb::WorkerRegistration>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let registration = wire::to_json(
            "WorkerRegistration",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        if registration["worker_id"] != id {
            return Err(Status::permission_denied("WORKER_IDENTITY_MISMATCH"));
        }
        self.0.registry.register(&registration).map_err(status)?;
        let mut reply = ack();
        if registration["capabilities"]
            .as_array()
            .is_some_and(|caps| caps.iter().any(|c| c == "resource_observation.v1"))
        {
            reply.get_mut().negotiated_capabilities = [
                "resource_observation.v1",
                "resource_admission.v2",
                "checkpoint_pressure.v1",
            ]
            .into_iter()
            .filter(|cap| {
                registration["capabilities"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|v| v == *cap)
            })
            .map(str::to_owned)
            .collect();
        }
        Ok(reply)
    }
    async fn worker_heartbeat(
        &self,
        request: Request<pb::Heartbeat>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json("Heartbeat", request.get_ref(), &self.0.application.schema)
            .map_err(status)?;
        if value["worker_id"] != id {
            return Err(Status::permission_denied("WORKER_IDENTITY_MISMATCH"));
        }
        self.0
            .registry
            .heartbeat(&value, SystemClock.unix_time_ms())
            .map_err(status)?;
        Ok(ack())
    }
    async fn confirm_cleanup(
        &self,
        request: Request<pb::CleanupConfirmation>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json(
            "CleanupConfirmation",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        self.0
            .application
            .confirm_cleanup(&id, &value, SystemClock.unix_time_ms())
            .map_err(status)?;
        Ok(ack())
    }
    async fn report_instance_state(
        &self,
        request: Request<pb::InstanceStateReport>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json(
            "InstanceStateReport",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        self.0
            .application
            .report_instance_state(&id, &value, SystemClock.unix_time_ms())
            .map_err(status)?;
        Ok(ack())
    }
    async fn report_instance_operation(
        &self,
        request: Request<pb::InstanceOperationReport>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json(
            "InstanceOperationReport",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        self.0
            .application
            .report_instance_operation(&id, &value, SystemClock.unix_time_ms())
            .map_err(status)?;
        Ok(ack())
    }
    async fn acquire_model_permit(
        &self,
        request: Request<pb::ModelPermitRequest>,
    ) -> Result<Response<pb::ModelPermitResponse>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json(
            "ModelPermitRequest",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        let app = self.0.application.clone();
        let result = tokio::task::spawn_blocking(move || {
            app.acquire_model_permit(&id, &value, SystemClock.unix_time_ms())
        })
        .await
        .map_err(|_| Status::internal("MODEL_PERMIT_TASK_FAILED"))?
        .map_err(status)?;
        let response = wire::from_json("ModelPermitResponse", &result, &self.0.application.schema)
            .map_err(status)?;
        Ok(Response::new(response))
    }
    async fn release_model_permit(
        &self,
        request: Request<pb::ModelPermitRelease>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let value = wire::to_json(
            "ModelPermitRelease",
            request.get_ref(),
            &self.0.application.schema,
        )
        .map_err(status)?;
        let app = self.0.application.clone();
        tokio::task::spawn_blocking(move || {
            app.release_model_permit(&id, &value, SystemClock.unix_time_ms())
        })
        .await
        .map_err(|_| Status::internal("MODEL_PERMIT_TASK_FAILED"))?
        .map_err(status)?;
        Ok(ack())
    }
    async fn report_result(
        &self,
        request: Request<pb::ResultReport>,
    ) -> Result<Response<pb::Ack>, Status> {
        let id = self.0.worker_id(request.metadata())?;
        let app = self.0.application.clone();
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let report = wire::to_json("ResultReport", &message, &app.schema).map_err(status)?;
            app.accept_worker_result(&id, &report, SystemClock.unix_time_ms())
                .map_err(status)?;
            Ok(ack())
        })
        .await
        .map_err(|_| Status::internal("RESULT_COMMIT_TASK_FAILED"))?
    }
}
