//! File delivery for all attempts, independent of dataset, Agent and Backend.
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc, time::Duration};
use tonic::{Request, Status, transport::Channel};
use uenv_common::{ports::FileStore, storage::LocalFileStore};
use uenv_contracts::{ContractSchema, ControlError, protocol as pb, wire};
type Client = pb::control_plane_service_client::ControlPlaneServiceClient<Channel>;
fn status(error: ControlError) -> Status {
    Status::failed_precondition(error.code)
}
fn request<T>(value: T, token: &str) -> Result<Request<T>, Status> {
    let mut request = Request::new(value);
    request.metadata_mut().insert(
        "authorization",
        format!("Bearer {token}")
            .parse()
            .map_err(|_| Status::internal("INVALID_WORKER_TOKEN"))?,
    );
    Ok(request)
}
pub async fn connect(endpoint: &str) -> Result<Client, Status> {
    let channel = tonic::transport::Endpoint::from_shared(endpoint.to_owned())
        .map_err(|_| Status::invalid_argument("INVALID_SERVER_ENDPOINT"))?
        .connect_timeout(Duration::from_secs(2))
        .timeout(Duration::from_secs(300))
        .connect()
        .await
        .map_err(|_| Status::unavailable("SERVER_UNAVAILABLE"))?;
    Ok(Client::new(channel))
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
    token: &str,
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
            .read_input_file(request(message, token)?)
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
    token: &str,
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
    for reference in references {
        let header = file_request(&report["result"], &report["lease"], &reference, &schema)?;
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
                token,
            )?),
        )
        .await
        .map_err(|_| Status::deadline_exceeded("FILE_UPLOAD_TIMEOUT"))??
        .into_inner();
        producer
            .await
            .map_err(|_| Status::internal("FILE_READ_FAILED"))??;
        if ack.accepted != Some(true) {
            return Err(Status::failed_precondition("FILE_UPLOAD_NOT_ACCEPTED"));
        }
    }
    Ok(())
}
