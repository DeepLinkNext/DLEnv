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
    commands: Vec<(Value, bool, bool)>,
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
    let mut client = pb::worker_service_client::WorkerServiceClient::with_interceptor(
        channel,
        uenv_common::service_auth::Outgoing(endpoint.to_owned()),
    );
    for (dispatch, cancelled, pause) in commands {
        let expired = dispatch["lease"]["expires_at_ms"].as_u64().unwrap_or(0) <= now;
        if pause && !cancelled && !expired {
            // Advisory: asks the Worker to stop at the next safe boundary
            // and commit a checkpoint. Repeated delivery is idempotent.
            let pause_request = serde_json::json!({
                "request_id": format!(
                    "pause:{}",
                    dispatch["plan"]["episode_id"].as_str().unwrap_or_default()
                ),
                "episode_id": dispatch["plan"]["episode_id"],
                "reason": "paused by user request",
            });
            let value = wire::from_json("CancelRequest", &pause_request, schema)
                .map_err(|e| Status::failed_precondition(e.code))?;
            client.pause_episode(Request::new(value)).await?;
            continue;
        }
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

async fn connect(
    endpoint: &str,
) -> Result<
    pb::worker_service_client::WorkerServiceClient<uenv_common::service_auth::AuthChannel>,
    Status,
> {
    let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_WORKER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(1))
        .timeout(Duration::from_secs(30))
        .connect()
        .await
        .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
    Ok(
        pb::worker_service_client::WorkerServiceClient::with_interceptor(
            channel,
            uenv_common::service_auth::Outgoing(endpoint.to_owned()),
        ),
    )
}

pub async fn instance_state(
    endpoint: &str,
    request: &Value,
    schema: &ContractSchema,
) -> Result<Value, Status> {
    let value = wire::from_json("InstanceRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let mut client = connect(endpoint).await?;
    let response = client
        .get_instance_state(Request::new(value))
        .await?
        .into_inner();
    wire::to_json("InstanceState", &response, schema).map_err(|e| Status::internal(e.code))
}

pub async fn instance_operation(
    endpoint: &str,
    request: &Value,
    schema: &ContractSchema,
) -> Result<Value, Status> {
    let value = wire::from_json("InstanceOperationRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let mut client = connect(endpoint).await?;
    let response = client
        .get_instance_operation(Request::new(value))
        .await?
        .into_inner();
    wire::to_json("InstanceOperation", &response, schema).map_err(|e| Status::internal(e.code))
}

pub async fn proxy_instance(
    endpoint: &str,
    request: &Value,
    schema: &ContractSchema,
) -> Result<Value, Status> {
    let value = wire::from_json("InstanceInteractionRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let mut client = connect(endpoint).await?;
    let response = client
        .proxy_instance_interaction(Request::new(value))
        .await?
        .into_inner();
    wire::to_json("InstanceInteractionResponse", &response, schema)
        .map_err(|e| Status::internal(e.code))
}

pub async fn close_instance(
    endpoint: &str,
    request: &Value,
    schema: &ContractSchema,
) -> Result<(), Status> {
    let value = wire::from_json("InstanceCloseRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let mut client = connect(endpoint).await?;
    client.close_instance(Request::new(value)).await?;
    Ok(())
}

/// Reuses the authenticated Worker channel; ACK never marks a preparation ready.
pub async fn deliver_preparations(
    endpoint: &str,
    commands: Vec<(Value, bool)>,
    schema: &ContractSchema,
) -> Result<(), Status> {
    if commands.is_empty() {
        return Ok(());
    }
    let mut client = connect(endpoint).await?;
    for (mut request, cancel) in commands {
        if cancel {
            request.as_object_mut().unwrap().remove("selection");
            request.as_object_mut().unwrap().remove("deadline_at_ms");
            client
                .cancel_preparation(Request::new(
                    wire::from_json("PreparationCancellation", &request, schema)
                        .map_err(|e| Status::failed_precondition(e.code))?,
                ))
                .await?;
        } else {
            client
                .prepare_resources(Request::new(
                    wire::from_json("PreparationRequest", &request, schema)
                        .map_err(|e| Status::failed_precondition(e.code))?,
                ))
                .await?;
        }
    }
    Ok(())
}
