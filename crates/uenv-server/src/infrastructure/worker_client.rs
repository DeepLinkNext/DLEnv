//! Delivery of already-persisted commands. A timeout does not release resources.
use serde_json::Value;
use std::time::Duration;
use tonic::Request;
use tonic::Status;
use uenv_contracts::ContractSchema;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;
pub async fn deliver(
    endpoint: &str,
    commands: Vec<(Value, bool)>,
    schema: &ContractSchema,
    now: u64,
) -> Result<(), Status> {
    if commands.is_empty() {
        return Ok(());
    }
    let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_WORKER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(1))
        .timeout(Duration::from_secs(2))
        .connect()
        .await
        .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
    let mut client = pb::worker_service_client::WorkerServiceClient::new(channel);
    for (dispatch, cancelled) in commands {
        let expired = dispatch["lease"]["expires_at_ms"].as_u64().unwrap_or(0) <= now;
        if cancelled || expired {
            let value = wire::from_json("DispatchRequest", &dispatch, schema)
                .map_err(|e| Status::failed_precondition(e.code))?;
            let request = Request::new(value);
            client.abort_dispatch(request).await?;
        } else {
            let value = wire::from_json("DispatchRequest", &dispatch, schema)
                .map_err(|e| Status::failed_precondition(e.code))?;
            let request = Request::new(value);
            client.dispatch(request).await?;
        }
    }
    Ok(())
}
pub struct GrpcWorkerControl;
#[tonic::async_trait]
impl crate::domain::ports::WorkerControl for GrpcWorkerControl {
    async fn drain(&self, worker_id: &str, endpoint: &str) -> uenv_contracts::Result<bool> {
        async {
            let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
                .map_err(|_| Status::invalid_argument("INVALID_WORKER_ENDPOINT"))?
                .connect_timeout(Duration::from_secs(1))
                .timeout(Duration::from_secs(2))
                .connect()
                .await
                .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
            let mut client = pb::worker_service_client::WorkerServiceClient::new(channel);
            let request = Request::new(pb::WorkerDrainRequest {
                worker_id: Some(worker_id.to_owned()),
            });
            let ack = client.drain_worker(request).await?.into_inner();
            Ok(ack.accepted == Some(true) && ack.code.as_deref() == Some("DRAINED"))
        }
        .await
        .map_err(|_: Status| uenv_contracts::ControlError::new("WORKER_DRAIN_UNCONFIRMED"))
    }
}
