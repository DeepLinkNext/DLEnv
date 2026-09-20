//! Worker-to-Server transport; retry classification stays at the network boundary.
use crate::application::ports::WorkerServer;
use crate::infrastructure::file_client;
use serde_json::Value;
use std::{path::Path, sync::Arc, time::Duration};
use tonic::{Request, Status};
use uenv_contracts::{ContractSchema, ControlError, Result, protocol as pb, wire};

pub struct ControlPlaneClient {
    endpoint: String,
    token: String,
    schema: Arc<ContractSchema>,
}
impl ControlPlaneClient {
    pub fn new(endpoint: String, token: String, schema: Arc<ContractSchema>) -> Self {
        Self {
            endpoint,
            token,
            schema,
        }
    }
    fn request<T>(&self, message: T) -> Result<Request<T>> {
        let mut request = Request::new(message);
        request.metadata_mut().insert(
            "authorization",
            format!("Bearer {}", self.token)
                .parse()
                .map_err(|_| ControlError::new("INVALID_WORKER_TOKEN"))?,
        );
        Ok(request)
    }
    async fn connect(
        &self,
    ) -> Result<
        pb::control_plane_service_client::ControlPlaneServiceClient<tonic::transport::Channel>,
    > {
        let channel = tonic::transport::Endpoint::from_shared(self.endpoint.clone())
            .map_err(|_| ControlError::new("INVALID_SERVER_ENDPOINT"))?
            .connect_timeout(Duration::from_secs(2))
            .timeout(Duration::from_secs(5))
            .connect()
            .await
            .map_err(|_| ControlError::new("SERVER_UNAVAILABLE"))?;
        Ok(pb::control_plane_service_client::ControlPlaneServiceClient::new(channel))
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
    async fn download_inputs(&self, dispatch: &Value, files: &Path) -> Result<()> {
        file_client::download_inputs(
            &self.endpoint,
            &self.token,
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
        client
            .register_worker(self.request(wire::from_json(
                "WorkerRegistration",
                registration,
                &self.schema,
            )?)?)
            .await
            .map_err(transport_error)?;
        client
            .worker_heartbeat(self.request(wire::from_json(
                "Heartbeat",
                heartbeat,
                &self.schema,
            )?)?)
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
            )?)?)
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
    async fn report_result(&self, report: &Value, files: &Path) -> Result<bool> {
        let mut client = file_client::connect(&self.endpoint)
            .await
            .map_err(transport_error)?;
        file_client::upload_result_files(
            &mut client,
            &self.token,
            files.to_path_buf(),
            report,
            self.schema.clone(),
        )
        .await
        .map_err(transport_error)?;
        Ok(client
            .report_result(self.request(wire::from_json("ResultReport", report, &self.schema)?)?)
            .await
            .map_err(transport_error)?
            .into_inner()
            .accepted
            == Some(true))
    }
}
