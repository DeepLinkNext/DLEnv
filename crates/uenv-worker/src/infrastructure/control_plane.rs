//! Worker-to-Server transport; retry classification stays at the network boundary.
use crate::application::ports::WorkerServer;
use crate::infrastructure::file_client;
use serde_json::Value;
use std::{path::Path, sync::Arc, time::Duration};
use tonic::{Request, Status};
use uenv_contracts::{ContractSchema, ControlError, Result, protocol as pb, wire};

pub struct ControlPlaneClient {
    endpoint: String,
    worker_id: String,
    schema: Arc<ContractSchema>,
}
impl ControlPlaneClient {
    pub fn new(endpoint: String, worker_id: String, schema: Arc<ContractSchema>) -> Self {
        Self {
            endpoint,
            worker_id,
            schema,
        }
    }
    /// Startup configuration is an ordinary warmup intent, never a local queue.
    pub async fn warm_resources(&self, request: &Value) -> Result<()> {
        let mut client = self.connect().await?;
        client
            .warm_resources(self.request(wire::from_json(
                "ResourceWarmupRequest",
                request,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?;
        Ok(())
    }
    fn request<T>(&self, message: T) -> Request<T> {
        let mut request = Request::new(message);
        request.metadata_mut().insert_bin(
            "x-uenv-worker-id-bin",
            tonic::metadata::MetadataValue::from_bytes(self.worker_id.as_bytes()),
        );
        request
    }
    async fn connect(
        &self,
    ) -> Result<
        pb::control_plane_service_client::ControlPlaneServiceClient<
            uenv_common::service_auth::AuthChannel,
        >,
    > {
        let channel = uenv_common::configuration::grpc_endpoint(self.endpoint.clone())
            .map_err(|_| ControlError::new("INVALID_SERVER_ENDPOINT"))?
            .connect_timeout(Duration::from_secs(2))
            .timeout(Duration::from_secs(5))
            .connect()
            .await
            .map_err(|_| ControlError::new("SERVER_UNAVAILABLE"))?;
        Ok(
            pb::control_plane_service_client::ControlPlaneServiceClient::with_interceptor(
                channel,
                uenv_common::service_auth::Outgoing(self.endpoint.clone()),
            ),
        )
    }
}
fn transport_error(error: Status) -> ControlError {
    eprintln!(
        "Worker server transport: {} {}",
        error.code(),
        error.message()
    );
    ControlError::new(error.message())
}
#[tonic::async_trait]
impl WorkerServer for ControlPlaneClient {
    async fn report_preparation(&self, report: &Value) -> Result<()> {
        self.connect()
            .await?
            .report_preparation(self.request(wire::from_json(
                "PreparationReport",
                report,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?;
        Ok(())
    }

    async fn acquire_model_permit(&self, value: &Value) -> Result<Value> {
        let mut client = self.connect().await?;
        let response = client
            .acquire_model_permit(self.request(wire::from_json(
                "ModelPermitRequest",
                value,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?
            .into_inner();
        wire::to_json("ModelPermitResponse", &response, &self.schema)
    }
    async fn release_model_permit(&self, value: &Value) -> Result<()> {
        let mut client = self.connect().await?;
        client
            .release_model_permit(self.request(wire::from_json(
                "ModelPermitRelease",
                value,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?;
        Ok(())
    }
    async fn download_inputs(&self, dispatch: &Value, files: &Path) -> Result<()> {
        file_client::download_inputs(
            &self.endpoint,
            &self.worker_id,
            files.to_path_buf(),
            dispatch,
            &self.schema,
        )
        .await
        .map_err(|error| {
            eprintln!("Input file delivery: {} {}", error.code(), error.message());
            let failure = match error.code() {
                tonic::Code::Unavailable
                | tonic::Code::DeadlineExceeded
                | tonic::Code::ResourceExhausted
                | tonic::Code::Internal
                | tonic::Code::Unknown => ControlError::retryable("INPUT_TRANSFER_FAILED"),
                _ => ControlError::new("INPUT_TRANSFER_FAILED"),
            };
            failure.in_phase("prepare")
        })
    }
    async fn heartbeat(&self, registration: &Value, heartbeat: &Value) -> Result<()> {
        let mut client = self.connect().await?;
        let ack = client
            .register_worker(self.request(wire::from_json(
                "WorkerRegistration",
                registration,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?
            .into_inner();
        let negotiated = ack.negotiated_capabilities;
        let mut heartbeat = heartbeat.clone();
        if !negotiated.iter().any(|c| c == "resource_observation.v1") {
            heartbeat
                .as_object_mut()
                .unwrap()
                .remove("resource_observation");
        }
        if !negotiated.iter().any(|c| c == "checkpoint_pressure.v1") {
            heartbeat
                .as_object_mut()
                .unwrap()
                .remove("checkpoint_candidates");
            heartbeat
                .as_object_mut()
                .unwrap()
                .remove("checkpoint_cost_samples");
        }
        client
            .worker_heartbeat(self.request(wire::from_json("Heartbeat", &heartbeat, &self.schema)?))
            .await
            .map_err(transport_error)?;
        Ok(())
    }
    async fn confirm_cleanup(&self, confirmation: &Value) -> Result<bool> {
        let mut client = self.connect().await?;
        Ok(client
            .confirm_cleanup(self.request(wire::from_json(
                "CleanupConfirmation",
                confirmation,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
    async fn report_result(
        &self,
        report: &Value,
        files: &Path,
        schema: Arc<ContractSchema>,
    ) -> Result<bool> {
        let mut client = file_client::connect(&self.endpoint)
            .await
            .map_err(transport_error)?;
        file_client::upload_result_files(
            &mut client,
            &self.worker_id,
            files.to_path_buf(),
            report,
            schema.clone(),
        )
        .await
        .map_err(transport_error)?;
        Ok(client
            .report_result(self.request(wire::from_json("ResultReport", report, &schema)?))
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
    async fn report_instance_state(&self, report: &Value) -> Result<bool> {
        let mut client = self.connect().await?;
        Ok(client
            .report_instance_state(self.request(wire::from_json(
                "InstanceStateReport",
                report,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
    async fn report_instance_operation(&self, report: &Value) -> Result<bool> {
        let mut client = self.connect().await?;
        Ok(client
            .report_instance_operation(self.request(wire::from_json(
                "InstanceOperationReport",
                report,
                &self.schema,
            )?))
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
}
