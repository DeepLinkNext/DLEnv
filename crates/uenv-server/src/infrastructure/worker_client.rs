//! Delivery of already-persisted commands. A timeout does not release resources.
use serde_json::Value;
use std::time::Duration;
use tonic::Request;
use tonic::Status;
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::ContractSchema;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;

const CONTROL_RPC_TIMEOUT: Duration = Duration::from_secs(30);
pub async fn deliver(
    endpoint: &str,
    checkpoint_supported: bool,
    commands: Vec<(Value, bool, bool)>,
    schema: &ContractSchema,
    now: u64,
) -> Result<(), Status> {
    // Refuse incompatible queued commands before opening a channel. This also
    // protects persisted pause_requested rows across a Server-only upgrade,
    // without blocking unrelated dispatch/cancel commands for the same Worker.
    let mut pause_error = None;
    let commands: Vec<_> = commands
        .into_iter()
        .filter(|(dispatch, cancelled, pause)| {
            if !*pause
                || *cancelled
                || dispatch["lease"]["expires_at_ms"].as_u64().unwrap_or(0) <= now
            {
                return true;
            }
            let supported = uenv_common::validation::validate_checkpoint_execution(
                &dispatch["plan"],
            )
            .and_then(|()| {
                if checkpoint_supported {
                    Ok(())
                } else {
                    Err(uenv_contracts::ControlError::new(
                        "WORKER_CHECKPOINT_UNSUPPORTED",
                    ))
                }
            });
            if let Err(error) = supported {
                pause_error.get_or_insert(error);
                false
            } else {
                true
            }
        })
        .collect();
    if commands.is_empty() {
        return pause_error.map_or(Ok(()), |error| Err(Status::failed_precondition(error.code)));
    }
    let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_WORKER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(1))
        // A command includes verified task/private inputs and can span megabytes.
        // Allow bounded-link delivery without changing the persisted episode deadline.
        .timeout(CONTROL_RPC_TIMEOUT)
        .connect()
        .await
        .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
    let mut client = pb::worker_service_client::WorkerServiceClient::with_interceptor(
        channel,
        uenv_common::service_auth::Outgoing(endpoint.to_owned()),
    );
    let mut delivery_error = None;
    for (dispatch, cancelled, pause) in commands {
        let delivered: std::result::Result<(), Status> = async {
            let expired = dispatch["lease"]["expires_at_ms"].as_u64().unwrap_or(0) <= now;
            if pause && !cancelled && !expired {
                // Preserve the full accepted attempt, lease and budget identity.
                let value = wire::from_json("DispatchRequest", &dispatch, schema)
                    .map_err(|e| Status::failed_precondition(e.code))?;
                client.pause_episode(Request::new(value)).await?;
                return Ok(());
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
            Ok(())
        }
        .await;
        if let Err(error) = delivered {
            delivery_error.get_or_insert(error);
        }
    }
    if let Some(error) = delivery_error {
        return Err(error);
    }

    pause_error.map_or(Ok(()), |error| Err(Status::failed_precondition(error.code)))
}

#[cfg(test)]
mod checkpoint_protocol_tests {
    use super::*;
    #[tokio::test]
    async fn old_worker_pause_is_rejected_before_transport() {
        let error = deliver(
            "http://[invalid",
            false,
            vec![(
                serde_json::json!({"lease":{"expires_at_ms":2}}),
                false,
                true,
            )],
            &ContractSchema::bundled(),
            1,
        )
        .await
        .unwrap_err();
        assert_eq!(error.code(), tonic::Code::FailedPrecondition);
        assert_eq!(error.message(), "WORKER_CHECKPOINT_UNSUPPORTED");
    }

    #[tokio::test]
    async fn legacy_pause_does_not_block_normal_or_abort_delivery() {
        let paused = (
            serde_json::json!({"lease":{"expires_at_ms":2}}),
            false,
            true,
        );
        for allowed in [
            (
                serde_json::json!({"lease":{"expires_at_ms":2}}),
                false,
                false,
            ),
            (serde_json::json!({"lease":{"expires_at_ms":2}}), true, true),
            (
                serde_json::json!({"lease":{"expires_at_ms":1}}),
                false,
                true,
            ),
        ] {
            // Reaching endpoint validation proves the supported command was
            // retained even though the incompatible pause is refused.
            let error = deliver(
                "http://[invalid",
                false,
                vec![paused.clone(), allowed],
                &ContractSchema::bundled(),
                1,
            )
            .await
            .unwrap_err();
            assert_eq!(error.message(), "INVALID_WORKER_ENDPOINT");
        }
    }

    #[tokio::test]
    async fn historical_instance_pause_is_rejected_without_blocking_other_commands() {
        let instance = (
            serde_json::json!({"plan":{"execution_kind":"instance_interaction"},"lease":{"expires_at_ms":2}}),
            false,
            true,
        );
        let schema = ContractSchema::bundled();
        let error = deliver("http://[invalid", true, vec![instance.clone()], &schema, 1)
            .await
            .unwrap_err();
        assert_eq!(error.message(), "CHECKPOINT_EXECUTION_UNSUPPORTED");
        let ordinary = (
            serde_json::json!({"lease":{"expires_at_ms":2}}),
            false,
            false,
        );
        let error = deliver(
            "http://[invalid",
            true,
            vec![instance, ordinary],
            &schema,
            1,
        )
        .await
        .unwrap_err();
        assert_eq!(error.message(), "INVALID_WORKER_ENDPOINT");
    }
}

async fn connect(
    endpoint: &str,
    request_timeout: Duration,
) -> Result<
    pb::worker_service_client::WorkerServiceClient<uenv_common::service_auth::AuthChannel>,
    Status,
> {
    let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_WORKER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(1))
        .timeout(request_timeout)
        .connect()
        .await
        .map_err(|_| Status::unavailable("WORKER_UNAVAILABLE"))?;
    Ok(
        pb::worker_service_client::WorkerServiceClient::with_interceptor(
            channel,
            uenv_common::service_auth::Outgoing(endpoint.to_owned()),
        )
        // Match Worker listen limits so Capsule uploads are not clipped on the
        // Server→Worker hop after REST inspection. tonic requires a finite
        // usize; 4 GiB is treated as the operational "open" ceiling.
        .max_decoding_message_size(4 * 1024 * 1024 * 1024)
        .max_encoding_message_size(4 * 1024 * 1024 * 1024),
    )
}

pub async fn instance_operation(
    endpoint: &str,
    request: &Value,
    schema: &ContractSchema,
) -> Result<Value, Status> {
    let value = wire::from_json("InstanceOperationRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let mut client = connect(endpoint, CONTROL_RPC_TIMEOUT).await?;
    let response = client
        .get_instance_operation(Request::new(value))
        .await?
        .into_inner();
    wire::to_json("InstanceOperation", &response, schema).map_err(|e| Status::internal(e.code))
}

pub async fn proxy_instance(
    endpoint: &str,
    request: &Value,
    plan: &Value,
    schema: &ContractSchema,
) -> Result<Value, Status> {
    let value = wire::from_json("InstanceInteractionRequest", request, schema)
        .map_err(|e| Status::invalid_argument(e.code))?;
    let deadline = uenv_common::lease::instance_deadline(plan)
        .map_err(|e| Status::failed_precondition(e.code))?
        .min(
            uenv_contracts::u64_field(&request["lease"], "expires_at_ms")
                .map_err(|e| Status::failed_precondition(e.code))?,
        );
    let remaining = deadline.saturating_sub(SystemClock.unix_time_ms());
    if remaining == 0 {
        return Err(Status::deadline_exceeded("INSTANCE_SESSION_TIMEOUT"));
    }
    // The Worker owns command timeouts, including their start after the session
    // operation lock. The original session budget covers queueing + execution;
    // the existing control timeout only allows its final response/cleanup to
    // arrive. It never extends the Worker's execution deadline.
    let wait = Duration::from_millis(remaining).saturating_add(CONTROL_RPC_TIMEOUT);
    let response = tokio::time::timeout(wait, async {
        let mut client = connect(endpoint, wait).await?;
        client.proxy_instance_interaction(Request::new(value)).await
    })
    .await
    .map_err(|_| Status::deadline_exceeded("INSTANCE_RESPONSE_TIMEOUT"))??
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
    let mut client = connect(endpoint, CONTROL_RPC_TIMEOUT).await?;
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
    let mut client = connect(endpoint, CONTROL_RPC_TIMEOUT).await?;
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
