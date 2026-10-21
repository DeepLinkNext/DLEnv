//! Protobuf conversion and request limits live at the service boundary.
use crate::application::episode_service::EpisodeApplication;
use futures::Stream;
use std::pin::Pin;
use std::sync::Arc;
use tonic::Request;
use tonic::Response;
use tonic::Status;
use uenv_common::ports::Clock;
use uenv_common::ports::SystemClock;
use uenv_contracts::ControlError;
use uenv_contracts::protocol as pb;
use uenv_contracts::wire;

#[derive(Clone)]
pub struct EpisodeGrpc {
    application: Arc<EpisodeApplication>,
}
impl EpisodeGrpc {
    pub fn new(application: Arc<EpisodeApplication>) -> Self {
        Self { application }
    }

    /// Negotiate lossless outbound compression with clients that accept gzip.
    /// File authorization and uncompressed size/digest validation stay unchanged.
    pub fn into_service(
        self,
    ) -> tonic::service::interceptor::InterceptedService<
        pb::episode_service_server::EpisodeServiceServer<Self>,
        uenv_common::service_auth::Incoming,
    > {
        tonic::service::interceptor::InterceptedService::new(
            pb::episode_service_server::EpisodeServiceServer::new(self)
                .send_compressed(tonic::codec::CompressionEncoding::Gzip)
                .max_decoding_message_size(2 * 1024 * 1024)
                .max_encoding_message_size(2 * 1024 * 1024),
            uenv_common::service_auth::Incoming("server.episode"),
        )
    }
}
fn status(e: ControlError) -> Status {
    if matches!(
        e.code.as_str(),
        "RESULT_FILE_ACCESS_DENIED" | "RUN_ACCESS_DENIED"
    ) {
        Status::permission_denied(e.code)
    } else if e.code == "WORKSPACE_QUEUE_QUOTA" {
        Status::resource_exhausted(e.code)
    } else if e.code == "RUN_CANCELLED" {
        Status::failed_precondition(e.code)
    } else if matches!(
        e.code.as_str(),
        "TRAJECTORY_EXPIRED"
            | "RESULT_FILES_EXPIRED"
            | "RUN_NOT_FOUND"
            | "ATTEMPT_RESULT_UNAVAILABLE"
            | "ATTEMPT_DISPATCH_UNAVAILABLE"
            | "INVALID_ATTEMPT_DISPATCH"
    ) {
        Status::not_found(e.code)
    } else if e.code.starts_with("DATABASE_") {
        Status::internal(e.code)
    } else {
        Status::invalid_argument(e.code)
    }
}
fn principal<T>(request: &Request<T>) -> Result<String, Status> {
    request
        .extensions()
        .get::<String>()
        .cloned()
        .ok_or_else(|| Status::unauthenticated("CALLER_PRINCIPAL_MISSING"))
}

fn authenticated_principal<T>(request: &Request<T>) -> Result<String, Status> {
    let caller = principal(request)?;
    if caller == "anonymous" {
        return Err(Status::unauthenticated("INSTANCE_AUTH_REQUIRED"));
    }
    Ok(caller)
}
#[tonic::async_trait]
impl pb::episode_service_server::EpisodeService for EpisodeGrpc {
    async fn list_runs(
        &self,
        request: Request<pb::RunListRequest>,
    ) -> Result<Response<pb::RunListResponse>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let query =
                wire::to_json("RunListRequest", &message, &application.schema).map_err(status)?;
            let response = application.list_runs_for(&query, &caller).map_err(status)?;
            wire::from_json("RunListResponse", &response, &application.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("RUN_LIST_TASK_FAILED"))?
    }

    async fn get_run_spec(
        &self,
        request: Request<pb::RunQuery>,
    ) -> Result<Response<pb::RunSpec>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let query = wire::to_json("RunQuery", &message, &application.schema).map_err(status)?;
            application
                .authorize_run_principal(query["run_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            let (result, schema) = application.run_spec(&query).map_err(status)?;
            wire::from_json("RunSpec", &result, &schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("RUN_SPEC_TASK_FAILED"))?
    }

    async fn get_run_status(
        &self,
        request: Request<pb::RunQuery>,
    ) -> Result<Response<pb::RunStatus>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let request =
                wire::to_json("RunQuery", &message, &application.schema).map_err(status)?;
            application
                .authorize_run_principal(request["run_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            let result = application.run_status(&request).map_err(status)?;
            wire::from_json("RunStatus", &result, &application.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("STATUS_TASK_FAILED"))?
    }
    async fn cancel_run(
        &self,
        request: Request<pb::RunQuery>,
    ) -> Result<Response<pb::Ack>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let request =
                wire::to_json("RunQuery", &message, &application.schema).map_err(status)?;
            application
                .authorize_run_principal(request["run_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            application
                .cancel_run(&request, SystemClock.unix_time_ms())
                .map_err(status)?;
            Ok(Response::new(pb::Ack {
                accepted: Some(true),
                code: Some("OK".into()),
                message: Some("Run cancellation recorded".into()),
            }))
        })
        .await
        .map_err(|_| Status::internal("CANCELLATION_TASK_FAILED"))?
    }

    async fn upload_input_file(
        &self,
        request: Request<tonic::Streaming<pb::InputFileChunk>>,
    ) -> Result<Response<pb::ArtifactRef>, Status> {
        static UPLOADS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
        let _permit = UPLOADS
            .try_acquire()
            .map_err(|_| Status::resource_exhausted("INPUT_UPLOAD_CAPACITY"))?;
        let app = self.application.clone();
        let mut stream = request.into_inner();
        tokio::time::timeout(std::time::Duration::from_secs(300), async move {
            let first = stream
                .message()
                .await?
                .ok_or_else(|| Status::invalid_argument("INPUT_FILE_HEADER_REQUIRED"))?;
            if first.data.is_some() {
                return Err(Status::invalid_argument("INPUT_FILE_HEADER_REQUIRED"));
            }
            let reference = first
                .artifact_ref
                .ok_or_else(|| Status::invalid_argument("INPUT_FILE_HEADER_REQUIRED"))?;
            let reference =
                wire::to_json("ArtifactRef", &reference, &app.schema).map_err(status)?;
            if first.check_existing.unwrap_or(false) {
                if stream.message().await?.is_some() {
                    return Err(Status::invalid_argument(
                        "INPUT_FILE_CHECK_MUST_BE_HEADER_ONLY",
                    ));
                }
                let schema = app.schema.clone();
                let reference = tokio::task::spawn_blocking(move || {
                    if !app.existing_input_file(&reference).map_err(status)? {
                        return Err(Status::not_found("INPUT_FILE_NOT_FOUND"));
                    }
                    Ok(reference)
                })
                .await
                .map_err(|_| Status::internal("INPUT_FILE_CHECK_FAILED"))??;
                return wire::from_json("ArtifactRef", &reference, &schema)
                    .map(Response::new)
                    .map_err(status);
            }
            let start = app.clone();
            let mut upload =
                tokio::task::spawn_blocking(move || start.begin_input_upload(&reference))
                    .await
                    .map_err(|_| Status::internal("INPUT_UPLOAD_FAILED"))?
                    .map_err(status)?;
            while let Some(chunk) = stream.message().await? {
                if chunk.artifact_ref.is_some() || chunk.check_existing.is_some() {
                    return Err(Status::invalid_argument("REPEATED_INPUT_FILE_HEADER"));
                }
                let bytes = chunk
                    .data
                    .ok_or_else(|| Status::invalid_argument("INPUT_FILE_DATA_REQUIRED"))?;
                upload = tokio::task::spawn_blocking(move || {
                    upload.write_chunk(&bytes)?;
                    Ok::<_, ControlError>(upload)
                })
                .await
                .map_err(|_| Status::internal("INPUT_UPLOAD_FAILED"))?
                .map_err(status)?;
            }
            let schema = app.schema.clone();
            let reference = tokio::task::spawn_blocking(move || app.finish_input_upload(upload))
                .await
                .map_err(|_| Status::internal("INPUT_UPLOAD_FAILED"))?
                .map_err(status)?;
            wire::from_json("ArtifactRef", &reference, &schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::deadline_exceeded("INPUT_UPLOAD_TIMEOUT"))?
    }
    async fn submit_batch(
        &self,
        request: Request<pb::BatchRequest>,
    ) -> Result<Response<pb::BatchReceipt>, Status> {
        static SUBMISSIONS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
        let permit = SUBMISSIONS
            .try_acquire()
            .map_err(|_| Status::resource_exhausted("SUBMISSION_CAPACITY"))?;
        let application = self.application.clone();
        let principal = request
            .extensions()
            .get::<String>()
            .cloned()
            .ok_or_else(|| Status::unauthenticated("CALLER_PRINCIPAL_MISSING"))?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            let batch = wire::decode_json("BatchRequest", &message).map_err(status)?;
            let receipt = application
                .submit_as(&batch, SystemClock.unix_time_ms(), &principal)
                .map_err(status)?;
            wire::from_json("BatchReceipt", &receipt, &application.schema)
                .map(Response::new)
                .map_err(status)
        })
        .await
        .map_err(|_| Status::internal("SUBMISSION_TASK_FAILED"))?
    }
    type ReadResultsStream = Pin<Box<dyn Stream<Item = Result<pb::ResultEvent, Status>> + Send>>;
    async fn read_results(
        &self,
        request: Request<pb::CursorRequest>,
    ) -> Result<Response<Self::ReadResultsStream>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        let records = tokio::task::spawn_blocking(move || {
            let query =
                wire::to_json("CursorRequest", &message, &application.schema).map_err(status)?;
            application
                .authorize_run_principal(query["run_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            application
                .read_results(&query)
                .map_err(status)?
                .into_iter()
                .map(|v| wire::from_json("ResultEvent", &v, &application.schema).map_err(status))
                .collect::<Result<Vec<pb::ResultEvent>, Status>>()
        })
        .await
        .map_err(|_| Status::internal("RESULT_QUERY_FAILED"))??;
        Ok(Response::new(Box::pin(tokio_stream::iter(
            records.into_iter().map(Ok),
        ))))
    }
    type ReadResultFileStream = Pin<Box<dyn Stream<Item = Result<pb::FileChunk, Status>> + Send>>;
    async fn read_result_file(
        &self,
        request: Request<pb::ResultFileRequest>,
    ) -> Result<Response<Self::ReadResultFileStream>, Status> {
        let app = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        static DOWNLOADS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(16);
        let permit = DOWNLOADS
            .try_acquire()
            .map_err(|_| Status::resource_exhausted("RESULT_DOWNLOAD_CAPACITY"))?;
        let (sender, receiver) = tokio::sync::mpsc::channel(2);
        tokio::task::spawn_blocking(move || {
            use std::io::Read;
            let _permit = permit;
            let output = (|| -> Result<(), Status> {
                let query =
                    wire::to_json("ResultFileRequest", &message, &app.schema).map_err(status)?;
                app.authorize_episode_principal(
                    query["episode_id"].as_str().unwrap(),
                    query["attempt_id"].as_u64().unwrap(),
                    &caller,
                )
                .map_err(status)?;
                let mut reader = app.open_result_file(&query).map_err(status)?;
                let mut buffer = vec![0u8; 256 * 1024];
                while !sender.is_closed() {
                    let count = reader
                        .read(&mut buffer)
                        .map_err(|_| Status::internal("RESULT_FILE_READ_FAILED"))?;
                    if count == 0 {
                        break;
                    }
                    if sender
                        .blocking_send(Ok(pb::FileChunk {
                            data: Some(buffer[..count].to_vec()),
                        }))
                        .is_err()
                    {
                        break;
                    }
                }
                Ok(())
            })();
            if let Err(error) = output {
                let _ = sender.blocking_send(Err(error));
            }
        });
        Ok(Response::new(Box::pin(
            tokio_stream::wrappers::ReceiverStream::new(receiver),
        )))
    }

    async fn cancel_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let request =
                wire::to_json("CancelRequest", &message, &application.schema).map_err(status)?;
            application
                .authorize_episode_owner(request["episode_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            application
                .cancel(&request, SystemClock.unix_time_ms())
                .map_err(status)?;
            Ok(Response::new(pb::Ack {
                accepted: Some(true),
                code: Some("OK".into()),
                message: Some("Cancellation recorded".into()),
            }))
        })
        .await
        .map_err(|_| Status::internal("CANCELLATION_TASK_FAILED"))?
    }

    async fn pause_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let request =
                wire::to_json("CancelRequest", &message, &application.schema).map_err(status)?;
            application
                .authorize_episode_owner(request["episode_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            application
                .pause(&request, SystemClock.unix_time_ms())
                .map_err(status)?;
            Ok(Response::new(pb::Ack {
                accepted: Some(true),
                code: Some("OK".into()),
                message: Some("Pause recorded; the episode stops at the next safe boundary".into()),
            }))
        })
        .await
        .map_err(|_| Status::internal("PAUSE_TASK_FAILED"))?
    }

    async fn resume_episode(
        &self,
        request: Request<pb::CancelRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        let application = self.application.clone();
        let caller = principal(&request)?;
        let message = request.into_inner();
        tokio::task::spawn_blocking(move || {
            let request =
                wire::to_json("CancelRequest", &message, &application.schema).map_err(status)?;
            application
                .authorize_episode_owner(request["episode_id"].as_str().unwrap(), &caller)
                .map_err(status)?;
            application
                .resume(&request, SystemClock.unix_time_ms())
                .map_err(status)?;
            Ok(Response::new(pb::Ack {
                accepted: Some(true),
                code: Some("OK".into()),
                message: Some("Resume queued from the committed checkpoint".into()),
            }))
        })
        .await
        .map_err(|_| Status::internal("RESUME_TASK_FAILED"))?
    }

    async fn get_instance_state(
        &self,
        request: Request<pb::InstanceQuery>,
    ) -> Result<Response<pb::InstanceState>, Status> {
        let app = self.application.clone();
        let caller = authenticated_principal(&request)?;
        let message = request.into_inner();
        let query = wire::to_json("InstanceQuery", &message, &app.schema).map_err(status)?;
        let episode_id = query["episode_id"].as_str().unwrap().to_owned();
        let dispatch = app
            .instance_dispatch(&episode_id, &caller)
            .map_err(status)?;
        let endpoint = dispatch["worker"]["endpoint"]
            .as_str()
            .or_else(|| dispatch["worker_endpoint"].as_str())
            .ok_or_else(|| Status::failed_precondition("WORKER_ENDPOINT_MISSING"))?
            .to_owned();
        let request = serde_json::json!({
            "episode_id": episode_id,
            "attempt_id": dispatch["plan"]["attempt_id"],
        });
        if let Some(state) = app
            .instance_state_projection(&episode_id, dispatch["plan"]["attempt_id"].as_u64().unwrap())
            .map_err(status)?
        {
            return wire::from_json("InstanceState", &state, &app.schema)
                .map(Response::new)
                .map_err(status);
        }
        let state =
            crate::infrastructure::worker_client::instance_state(&endpoint, &request, &app.schema)
                .await?;
        wire::from_json("InstanceState", &state, &app.schema)
            .map(Response::new)
            .map_err(status)
    }

    async fn get_instance_operation(
        &self,
        request: Request<pb::InstanceOperationQuery>,
    ) -> Result<Response<pb::InstanceOperation>, Status> {
        let app = self.application.clone();
        let caller = authenticated_principal(&request)?;
        let message = request.into_inner();
        let query =
            wire::to_json("InstanceOperationQuery", &message, &app.schema).map_err(status)?;
        let episode_id = query["episode_id"].as_str().unwrap().to_owned();
        let dispatch = app
            .instance_dispatch(&episode_id, &caller)
            .map_err(status)?;
        let endpoint = dispatch["worker"]["endpoint"]
            .as_str()
            .or_else(|| dispatch["worker_endpoint"].as_str())
            .ok_or_else(|| Status::failed_precondition("WORKER_ENDPOINT_MISSING"))?
            .to_owned();
        let request = serde_json::json!({
            "episode_id": episode_id,
            "attempt_id": dispatch["plan"]["attempt_id"],
            "operation_id": query["operation_id"],
        });
        if let Some(operation) = app
            .instance_operation_projection(
                &episode_id,
                dispatch["plan"]["attempt_id"].as_u64().unwrap(),
                query["operation_id"].as_str().unwrap(),
            )
            .map_err(status)?
        {
            return wire::from_json("InstanceOperation", &operation, &app.schema)
                .map(Response::new)
                .map_err(status);
        }
        let operation = crate::infrastructure::worker_client::instance_operation(
            &endpoint,
            &request,
            &app.schema,
        )
        .await?;
        wire::from_json("InstanceOperation", &operation, &app.schema)
            .map(Response::new)
            .map_err(status)
    }

    async fn instance_interaction(
        &self,
        request: Request<pb::InstanceInteractionQuery>,
    ) -> Result<Response<pb::InstanceInteractionResponse>, Status> {
        let app = self.application.clone();
        let caller = authenticated_principal(&request)?;
        let message = request.into_inner();
        let query =
            wire::to_json("InstanceInteractionQuery", &message, &app.schema).map_err(status)?;
        let episode_id = query["episode_id"].as_str().unwrap().to_owned();
        let dispatch = app
            .instance_dispatch(&episode_id, &caller)
            .map_err(status)?;
        let endpoint = dispatch["worker"]["endpoint"]
            .as_str()
            .ok_or_else(|| Status::failed_precondition("WORKER_ENDPOINT_MISSING"))?;
        let mut forwarded = query;
        forwarded["attempt_id"] = dispatch["plan"]["attempt_id"].clone();
        forwarded["lease"] = dispatch["lease"].clone();
        let response =
            crate::infrastructure::worker_client::proxy_instance(endpoint, &forwarded, &app.schema)
                .await?;
        wire::from_json("InstanceInteractionResponse", &response, &app.schema)
            .map(Response::new)
            .map_err(status)
    }

    async fn close_instance(
        &self,
        request: Request<pb::InstanceCloseQuery>,
    ) -> Result<Response<pb::Ack>, Status> {
        let app = self.application.clone();
        let caller = authenticated_principal(&request)?;
        let message = request.into_inner();
        let query = wire::to_json("InstanceCloseQuery", &message, &app.schema).map_err(status)?;
        let episode_id = query["episode_id"].as_str().unwrap().to_owned();
        let dispatch = app
            .instance_dispatch(&episode_id, &caller)
            .map_err(status)?;
        let endpoint = dispatch["worker"]["endpoint"]
            .as_str()
            .ok_or_else(|| Status::failed_precondition("WORKER_ENDPOINT_MISSING"))?;
        let mut forwarded = query;
        forwarded["attempt_id"] = dispatch["plan"]["attempt_id"].clone();
        forwarded["lease"] = dispatch["lease"].clone();
        crate::infrastructure::worker_client::close_instance(endpoint, &forwarded, &app.schema)
            .await?;
        Ok(Response::new(pb::Ack {
            accepted: Some(true),
            code: Some("ACCEPTED".into()),
            message: Some("Instance close accepted".into()),
        }))
    }
}
