//! Internal attempt file transport. Worker identity is supplied by ControlGrpc; task/lease checks stay in the application.
use crate::application::episode_service::EpisodeApplication;
use futures::Stream;
use std::{pin::Pin, sync::Arc, time::Duration};
use tonic::{Response, Status};
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::{ControlError, protocol as pb, wire};

pub type FileStream = Pin<Box<dyn Stream<Item = Result<pb::FileChunk, Status>> + Send>>;
fn status(error: ControlError) -> Status {
    Status::failed_precondition(error.code)
}

pub fn read_input(
    app: Arc<EpisodeApplication>,
    worker: String,
    message: pb::AttemptFileRequest,
) -> Result<Response<FileStream>, Status> {
    static READERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(16);
    let permit = READERS
        .try_acquire()
        .map_err(|_| Status::resource_exhausted("FILE_TRANSFER_CAPACITY"))?;
    let (sender, receiver) = tokio::sync::mpsc::channel(2);
    tokio::task::spawn_blocking(move || {
        use std::io::Read;
        let _permit = permit;
        let result = (|| -> Result<(), Status> {
            let request =
                wire::to_json("AttemptFileRequest", &message, &app.schema).map_err(status)?;
            let mut reader = app
                .open_attempt_input(&worker, &request, SystemClock.unix_time_ms())
                .map_err(status)?;
            let mut bytes = vec![0; 256 * 1024];
            while !sender.is_closed() {
                let count = reader
                    .read(&mut bytes)
                    .map_err(|_| Status::internal("FILE_READ_FAILED"))?;
                if count == 0 {
                    break;
                }
                if sender
                    .blocking_send(Ok(pb::FileChunk {
                        data: Some(bytes[..count].to_vec()),
                    }))
                    .is_err()
                {
                    break;
                }
            }
            Ok(())
        })();
        if let Err(error) = result {
            let _ = sender.blocking_send(Err(error));
        }
    });
    Ok(Response::new(Box::pin(
        tokio_stream::wrappers::ReceiverStream::new(receiver),
    )))
}

pub async fn upload_result(
    app: Arc<EpisodeApplication>,
    worker: String,
    mut stream: tonic::Streaming<pb::AttemptFileChunk>,
) -> Result<Response<pb::Ack>, Status> {
    static UPLOADS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(16);
    let _permit = UPLOADS
        .try_acquire()
        .map_err(|_| Status::resource_exhausted("FILE_TRANSFER_CAPACITY"))?;
    tokio::time::timeout(Duration::from_secs(300), async move {
        let first = stream
            .message()
            .await?
            .ok_or_else(|| Status::invalid_argument("FILE_HEADER_REQUIRED"))?;
        if first.data.is_some() {
            return Err(Status::invalid_argument("FILE_HEADER_REQUIRED"));
        }
        let request = first
            .request
            .ok_or_else(|| Status::invalid_argument("FILE_HEADER_REQUIRED"))?;
        let request = wire::to_json("AttemptFileRequest", &request, &app.schema).map_err(status)?;
        let (start, who, query) = (app.clone(), worker.clone(), request.clone());
        let mut upload =
            tokio::task::spawn_blocking(move || start.begin_attempt_upload(&who, &query))
                .await
                .map_err(|_| Status::internal("FILE_UPLOAD_FAILED"))?
                .map_err(status)?;
        while let Some(chunk) = stream.message().await? {
            if chunk.request.is_some() {
                return Err(Status::invalid_argument("REPEATED_FILE_HEADER"));
            }
            let bytes = chunk
                .data
                .ok_or_else(|| Status::invalid_argument("FILE_DATA_REQUIRED"))?;
            upload = tokio::task::spawn_blocking(move || {
                upload.write_chunk(&bytes)?;
                Ok::<_, ControlError>(upload)
            })
            .await
            .map_err(|_| Status::internal("FILE_UPLOAD_FAILED"))?
            .map_err(status)?;
        }
        tokio::task::spawn_blocking(move || app.finish_attempt_upload(&worker, &request, upload))
            .await
            .map_err(|_| Status::internal("FILE_UPLOAD_FAILED"))?
            .map_err(status)?;
        Ok(Response::new(pb::Ack {
            negotiated_capabilities: Vec::new(),
            accepted: Some(true),
            code: Some("OK".into()),
            message: Some(String::new()),
        }))
    })
    .await
    .map_err(|_| Status::deadline_exceeded("FILE_UPLOAD_TIMEOUT"))?
}
