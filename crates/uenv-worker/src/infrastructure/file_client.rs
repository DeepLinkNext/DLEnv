//! File delivery for all attempts, independent of dataset, Agent and Backend.
use futures::{StreamExt, stream};
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc, time::Duration};
use tonic::{Request, Status};
use uenv_common::{ports::FileStore, storage::LocalFileStore};
use uenv_contracts::{ContractSchema, ControlError, protocol as pb, wire};
type Client = pb::control_plane_service_client::ControlPlaneServiceClient<uenv_common::service_auth::AuthChannel>;
fn status(error: ControlError) -> Status {
    Status::failed_precondition(error.code)
}
fn request<T>(value: T, worker_id: &str) -> Request<T> {
    let mut request = Request::new(value);
    request.metadata_mut().insert_bin(
        "x-uenv-worker-id-bin",
        tonic::metadata::MetadataValue::from_bytes(worker_id.as_bytes()),
    );
    request
}
pub async fn connect(endpoint: &str) -> Result<Client, Status> {
    let channel = uenv_common::configuration::grpc_endpoint(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_SERVER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(2))
        .timeout(Duration::from_secs(300))
        .connect()
        .await
        .map_err(|_| Status::unavailable("SERVER_UNAVAILABLE"))?;
    Ok(pb::control_plane_service_client::ControlPlaneServiceClient::with_interceptor(channel, uenv_common::service_auth::Outgoing(endpoint.to_owned()))
        .send_compressed(tonic::codec::CompressionEncoding::Gzip)
        .accept_compressed(tonic::codec::CompressionEncoding::Gzip))
}
fn file_request(
    identity: &Value,
    lease: &Value,
    reference: &Value,
    schema: &ContractSchema,
) -> Result<pb::AttemptFileRequest, Status> {
    wire::from_json("AttemptFileRequest", &json!({"episode_id":identity["episode_id"],"attempt_id":identity["attempt_id"],"lease":lease,"artifact_ref":reference}), schema).map_err(status)
}

pub async fn download_inputs(
    endpoint: &str,
    worker_id: &str,
    root: PathBuf,
    dispatch: &Value,
    schema: &ContractSchema,
) -> Result<(), Status> {
    let mut references = std::collections::BTreeSet::new();
    uenv_common::references::collect_references(&dispatch["plan"], &mut references);
    if references.is_empty() {
        return Ok(());
    }
    let mut client = connect(endpoint).await?;
    for bytes in references {
        let reference: Value = serde_json::from_slice(&bytes)
            .map_err(|_| Status::invalid_argument("INVALID_ARTIFACT_REFERENCE"))?;
        let (path, cached) = (root.clone(), reference.clone());
        if tokio::task::spawn_blocking(move || {
            let files = LocalFileStore::open(&path)?;
            if files.object_exists(&cached)? {
                drop(files.open_reader(&cached)?);
                Ok::<_, ControlError>(true)
            } else {
                Ok(false)
            }
        })
        .await
        .map_err(|_| Status::internal("FILE_CACHE_CHECK_FAILED"))?
        .map_err(status)?
        {
            continue;
        }
        let message = file_request(&dispatch["plan"], &dispatch["lease"], &reference, schema)?;
        let mut stream = client
            .read_input_file(request(message, worker_id))
            .await?
            .into_inner();
        let path = root.clone();
        let mut upload = tokio::task::spawn_blocking(move || {
            LocalFileStore::open(&path)?.begin_upload(&reference)
        })
        .await
        .map_err(|_| Status::internal("FILE_DOWNLOAD_FAILED"))?
        .map_err(status)?;
        while let Some(chunk) = stream.message().await? {
            let bytes = chunk
                .data
                .ok_or_else(|| Status::invalid_argument("FILE_DATA_REQUIRED"))?;
            upload = tokio::task::spawn_blocking(move || {
                upload.write_chunk(&bytes)?;
                Ok::<_, ControlError>(upload)
            })
            .await
            .map_err(|_| Status::internal("FILE_DOWNLOAD_FAILED"))?
            .map_err(status)?;
        }
        tokio::task::spawn_blocking(move || upload.finish())
            .await
            .map_err(|_| Status::internal("FILE_DOWNLOAD_FAILED"))?
            .map_err(status)?;
    }
    Ok(())
}

pub async fn upload_result_files(
    client: &mut Client,
    worker_id: &str,
    root: PathBuf,
    report: &Value,
    schema: Arc<ContractSchema>,
) -> Result<(), Status> {
    let (path, result, validation) = (root.clone(), report["result"].clone(), schema.clone());
    let references = tokio::task::spawn_blocking(move || {
        let files = LocalFileStore::open(&path)?;
        uenv_common::trajectory::result_references(&result, &files, &validation)
    })
    .await
    .map_err(|_| Status::internal("RESULT_FILE_LIST_FAILED"))?
    .map_err(status)?;
    // Four streams per process retain the former aggregate transfer bound.
    // Two files per attempt allow a single large result to use that capacity.
    static TRANSFERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
    let mut transfers = stream::iter(references)
        .map(|reference| {
            let mut client = client.clone();
            let root = root.clone();
            let schema = schema.clone();
            async move {
                let _permit = TRANSFERS
                    .acquire()
                    .await
                    .map_err(|_| Status::unavailable("FILE_TRANSFER_CLOSED"))?;
                let header =
                    file_request(&report["result"], &report["lease"], &reference, &schema)?;
                let (sender, receiver) = tokio::sync::mpsc::channel(2);
                let path = root.clone();
                let producer = tokio::task::spawn_blocking(move || -> Result<(), Status> {
                    use std::io::Read;
                    let files = LocalFileStore::open(&path).map_err(status)?;
                    let mut reader = files.open_reader(&reference).map_err(status)?;
                    sender
                        .blocking_send(pb::AttemptFileChunk {
                            request: Some(header),
                            data: None,
                        })
                        .map_err(|_| Status::cancelled("FILE_UPLOAD_CANCELLED"))?;
                    let mut bytes = vec![0; 256 * 1024];
                    loop {
                        let n = reader
                            .read(&mut bytes)
                            .map_err(|_| Status::internal("FILE_READ_FAILED"))?;
                        if n == 0 {
                            break;
                        }
                        sender
                            .blocking_send(pb::AttemptFileChunk {
                                request: None,
                                data: Some(bytes[..n].to_vec()),
                            })
                            .map_err(|_| Status::cancelled("FILE_UPLOAD_CANCELLED"))?;
                    }
                    Ok(())
                });
                let ack = tokio::time::timeout(
                    Duration::from_secs(300),
                    client.upload_result_file(request(
                        tokio_stream::wrappers::ReceiverStream::new(receiver),
                        worker_id,
                    )),
                )
                .await
                .map_err(|_| Status::deadline_exceeded("FILE_UPLOAD_TIMEOUT"))
                .and_then(|result| result)
                .map(|response| response.into_inner());
                let produced = producer
                    .await
                    .map_err(|_| Status::internal("FILE_READ_FAILED"));
                let ack = ack?;
                produced??;
                if ack.accepted != Some(true) {
                    return Err(Status::failed_precondition("FILE_UPLOAD_NOT_ACCEPTED"));
                }
                Ok::<_, Status>(())
            }
        })
        .buffer_unordered(2);
    // Drain every started transfer before returning a failure to the durable
    // outbox, so an attempt never leaves detached uploads racing its retry.
    let mut error = None;
    while let Some(result) = transfers.next().await {
        if let Err(failure) = result {
            error.get_or_insert(failure);
        }
    }
    match error {
        Some(error) => Err(error),
        None => Ok(()),
    }
}
