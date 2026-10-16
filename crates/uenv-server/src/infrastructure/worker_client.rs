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
        // A command includes verified task/private inputs and can span megabytes.
        // Allow bounded-link delivery without changing the persisted episode deadline.
        .timeout(Duration::from_secs(30))
        .connect()
        .await
        .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
    let mut client = pb::worker_service_client::WorkerServiceClient::with_interceptor(channel, uenv_common::service_auth::Outgoing(endpoint.to_owned()));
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
