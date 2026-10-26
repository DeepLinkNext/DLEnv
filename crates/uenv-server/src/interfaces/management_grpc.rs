use crate::application::run_management::RunManagementApplication;
use std::sync::Arc;
use tonic::{Request, Response, Status};
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::{ControlError, protocol as pb, wire};
pub struct ManagementGrpc(pub Arc<RunManagementApplication>);
fn status(e: ControlError) -> Status {
    if e.code.ends_with("NOT_FOUND") {
        Status::not_found(e.code)
    } else if e.code == "WORKSPACE_PENDING_QUOTA" {
        Status::resource_exhausted(e.code)
    } else if e.code == "MANAGEMENT_BUSY" {
        Status::aborted(e.code)
    } else {
        Status::failed_precondition(e.code)
    }
}
#[tonic::async_trait]
impl pb::run_management_service_server::RunManagementService for ManagementGrpc {
    async fn warm_resources(
        &self,
        request: Request<pb::ResourceWarmupRequest>,
    ) -> Result<Response<pb::ResourceWarmupStatus>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ResourceWarmupRequest", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let result = app
                .warm_resources(&value, SystemClock.unix_time_ms())
                .map_err(status)?;
            wire::from_json("ResourceWarmupStatus", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn get_warmup(
        &self,
        request: Request<pb::ResourceWarmupQuery>,
    ) -> Result<Response<pb::ResourceWarmupStatus>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ResourceWarmupQuery", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let result = app.warmup_status(&value).map_err(status)?;
            wire::from_json("ResourceWarmupStatus", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn register_run(
        &self,
        request: Request<pb::ManagedRunRegistration>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ManagedRunRegistration", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.register("run", &value, now).map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn register_training(
        &self,
        request: Request<pb::TrainingRegistration>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("TrainingRegistration", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.register("training", &value, now).map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn get_record(
        &self,
        request: Request<pb::ManagedQuery>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ManagedQuery", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let result = app.get(&value).map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn request_stop(
        &self,
        request: Request<pb::ManagedQuery>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ManagedQuery", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.stop(&value, now).map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn claim(
        &self,
        request: Request<pb::ManagementClaim>,
    ) -> Result<Response<pb::ManagementLease>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ManagementClaim", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.claim(&value, now).map_err(status)?;
            wire::from_json("ManagementLease", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn observe(
        &self,
        request: Request<pb::ManagementObservation>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("ManagementObservation", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.observe(&value, now).map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn workspace_quota(
        &self,
        request: Request<pb::WorkspaceQuotaRequest>,
    ) -> Result<Response<pb::WorkspaceQuotaSnapshot>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("WorkspaceQuotaRequest", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let result = app.workspace_quota(&value).map_err(status)?;
            wire::from_json("WorkspaceQuotaSnapshot", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn begin_training_attempt(
        &self,
        request: Request<pb::TrainingAttemptRequest>,
    ) -> Result<Response<pb::ManagedRecord>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("TrainingAttemptRequest", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let result = app
                .begin_training_attempt(&value, SystemClock.unix_time_ms())
                .map_err(status)?;
            wire::from_json("ManagedRecord", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
    async fn list_catalog(
        &self,
        request: Request<pb::RunCatalogQuery>,
    ) -> Result<Response<pb::RunCatalogPage>, Status> {
        let app = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let value = wire::to_json("RunCatalogQuery", &request.into_inner(), &app.schema)
                .map_err(status)?;
            let now = SystemClock.unix_time_ms();
            let result = app.catalog(&value, now).map_err(status)?;
            wire::from_json("RunCatalogPage", &result, &app.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("MANAGEMENT_TASK_FAILED"))?
    }
}
