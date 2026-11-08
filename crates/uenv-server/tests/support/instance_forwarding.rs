//! Exercise the shared instance forwarding budget through real gRPC and REST.
//! The mock Worker models accepted work continuing after a caller disconnect;
//! installed-service tests separately verify Docker execution and cleanup.
use super::*;
use std::collections::BTreeMap;
use std::sync::{
    Mutex,
    atomic::{AtomicUsize, Ordering},
};
use std::time::Duration;
use tonic::{Request, Response, Status};
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::{protocol as pb, wire};
use uenv_server::domain::ports::EpisodeRepository as _;
use uenv_server::interfaces::episode_grpc::EpisodeGrpc;

#[derive(Clone, Default)]
struct DelayedWorker {
    operations: Arc<Mutex<BTreeMap<String, Value>>>,
    executions: Arc<AtomicUsize>,
    short_finished: Arc<tokio::sync::Notify>,
}

#[tonic::async_trait]
impl pb::worker_service_server::WorkerService for DelayedWorker {
    async fn prepare_resources(
        &self,
        _: Request<pb::PreparationRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn cancel_preparation(
        &self,
        _: Request<pb::PreparationCancellation>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn drain_worker(
        &self,
        _: Request<pb::WorkerDrainRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn abort_dispatch(
        &self,
        _: Request<pb::DispatchRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn dispatch(&self, _: Request<pb::DispatchRequest>) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn cancel_episode(
        &self,
        _: Request<pb::CancelRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn pause_episode(
        &self,
        _: Request<pb::DispatchRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn get_instance_state(
        &self,
        _: Request<pb::InstanceRequest>,
    ) -> Result<Response<pb::InstanceState>, Status> {
        Err(Status::unimplemented("unused"))
    }
    async fn close_instance(
        &self,
        _: Request<pb::InstanceCloseRequest>,
    ) -> Result<Response<pb::Ack>, Status> {
        Err(Status::unimplemented("unused"))
    }

    async fn get_instance_operation(
        &self,
        request: Request<pb::InstanceOperationRequest>,
    ) -> Result<Response<pb::InstanceOperation>, Status> {
        let id = request.into_inner().operation_id.unwrap();
        if id == "slow-query" {
            tokio::time::sleep(Duration::from_secs(31)).await;
        }
        let value = self
            .operations
            .lock()
            .unwrap()
            .get(&id)
            .cloned()
            .unwrap_or_else(|| json!({"operation_id":id,"state":"in_progress","updated_at_ms":1}));
        Ok(Response::new(
            wire::from_json("InstanceOperation", &value, &ContractSchema::bundled()).unwrap(),
        ))
    }

    async fn proxy_instance_interaction(
        &self,
        request: Request<pb::InstanceInteractionRequest>,
    ) -> Result<Response<pb::InstanceInteractionResponse>, Status> {
        let id = request.into_inner().operation_id.unwrap();
        self.executions.fetch_add(1, Ordering::SeqCst);
        self.operations.lock().unwrap().insert(
            id.clone(),
            json!({"operation_id":id,"state":"in_progress","updated_at_ms":1}),
        );
        let worker = self.clone();
        let (tx, rx) = tokio::sync::oneshot::channel();
        tokio::spawn(async move {
            let short = id == "short-caller";
            tokio::time::sleep(if short {
                Duration::from_millis(250)
            } else {
                Duration::from_secs(31)
            })
            .await;
            let payload = json!({"stdout":"done","stderr":"","exit_code":0,"return_code":0});
            worker.operations.lock().unwrap().insert(
                id.clone(),
                json!({"operation_id":id,"state":"completed","response":payload,"updated_at_ms":2}),
            );
            let _ = tx.send(json!({"operation_id":id,"state":"completed","payload":payload}));
            if short {
                worker.short_finished.notify_one();
            }
        });
        let value = rx.await.unwrap();
        Ok(Response::new(
            wire::from_json(
                "InstanceInteractionResponse",
                &value,
                &ContractSchema::bundled(),
            )
            .unwrap(),
        ))
    }
}

fn authenticated<T>(message: T) -> Request<T> {
    let mut request = Request::new(message);
    request.metadata_mut().insert(
        "authorization",
        format!("Bearer {OWNER_TOKEN}").parse().unwrap(),
    );
    request
}

pub(super) async fn verify(harness: &Harness) {
    let mock = DelayedWorker::default();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}", listener.local_addr().unwrap());
    let serving = mock.clone();
    let worker_server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(pb::worker_service_server::WorkerServiceServer::new(serving))
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let credentials = harness._temp.path().join("credentials.json");
    let mut auth: Value = serde_json::from_slice(&std::fs::read(&credentials).unwrap()).unwrap();
    auth["outgoing"][&endpoint] = json!("worker-test-token-0123456789-abcdefghijklmnop");
    std::fs::write(credentials, serde_json::to_vec(&auth).unwrap()).unwrap();
    let http = client();
    let created = body(
        http.post(format!("{}/envs", harness.base))
            .bearer_auth(OWNER_TOKEN)
            .json(&json!({"env":"img:1","user":"alice","cluster_name":"dbox","ttl_seconds":600}))
            .send()
            .await
            .unwrap(),
    )
    .await;
    let episode = created["env"]["env_id"].as_str().unwrap();
    let worker = json!({"worker_id":"budget-worker","endpoint":endpoint,"capacity":1,
        "capabilities":["local_instance.v1"],"datasets":[],"components":[],
        "resource_capacity":{"cpu_cores":2,"memory_bytes":2147483648u64,"disk_bytes":2147483648u64,"process_limit":128}});
    let now = SystemClock.unix_time_ms();
    let mut repository = SqliteEpisodeRepository::open_with_instance_capacity(
        &harness._temp.path().join("server.db"),
        16,
        4,
    )
    .unwrap();
    repository.register_worker(&worker).unwrap();
    repository.heartbeat_worker(&json!({"worker_id":"budget-worker","available_slots":1,"active_leases":[],"draining":false,"preparation_ready":true,"timestamp_ms":now}), now).unwrap();
    let dispatch = repository
        .reserve(
            episode,
            uenv_server::domain::placement_policy::PlacementStrategy::LeastLoaded,
            1,
            now,
            u64::MAX,
        )
        .unwrap()
        .unwrap();
    assert_eq!(dispatch["lease"]["worker_id"], "budget-worker");
    harness.application.report_instance_state("budget-worker", &json!({"episode_id":episode,"attempt_id":1,"lease":dispatch["lease"],"state":"ready","updated_at_ms":now}), now).unwrap();

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let service = EpisodeGrpc::new(harness.application.clone());
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_service(service.into_service())
            .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    let mut grpc =
        pb::episode_service_client::EpisodeServiceClient::connect(format!("http://{address}"))
            .await
            .unwrap();
    let query = |id: &str| {
        wire::from_json("InstanceInteractionQuery", &json!({"episode_id":episode,"operation_id":id,"kind":"exec", "payload":{"argv":["true"],"timeout_sec":1}}), &harness.application.schema).unwrap()
    };
    let mut request = authenticated(query("long-grpc"));
    request.set_timeout(Duration::from_secs(60));
    // A short execution budget does not include time waiting on an earlier
    // instance operation. Both public transports must permit that queue wait.
    let query_request = json!({"episode_id":episode,"attempt_id":1,"operation_id":"slow-query"});
    let (grpc_response, rest_response, control_response) = tokio::join!(
        grpc.instance_interaction(request),
        http.post(format!("{}/instances/{episode}/exec", harness.base))
            .bearer_auth(OWNER_TOKEN)
            .header("X-UEnv-Operation-Id", "long-rest")
            .timeout(Duration::from_secs(60))
            .json(&json!({"argv":["true"],"timeout_sec":1}))
            .send(),
        uenv_server::infrastructure::worker_client::instance_operation(
            &endpoint,
            &query_request,
            &harness.application.schema
        ),
    );
    assert_eq!(
        grpc_response.unwrap().into_inner().state.as_deref(),
        Some("completed")
    );
    let rest_response = rest_response.unwrap();
    assert_eq!(rest_response.status(), 200);
    assert_eq!(body(rest_response).await["stdout"], "done");
    assert_eq!(control_response.unwrap_err().message(), "Timeout expired");

    // The caller's own shorter gRPC deadline still ends its wait; the operation
    // remains queryable and is not submitted a second time by the Server.
    let mut short = authenticated(query("short-caller"));
    short.set_timeout(Duration::from_millis(50));
    assert!(grpc.instance_interaction(short).await.is_err());
    tokio::time::timeout(Duration::from_secs(5), mock.short_finished.notified())
        .await
        .unwrap();
    let operation = grpc
        .get_instance_operation(authenticated(pb::InstanceOperationQuery {
            episode_id: Some(episode.into()),
            operation_id: Some("short-caller".into()),
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(operation.state.as_deref(), Some("completed"));
    assert_eq!(mock.executions.load(Ordering::SeqCst), 3);

    // Exhausted session time rejects before transport, even when the assignment
    // lease and the total task deadline have not yet expired.
    let mut expired = dispatch["plan"].clone();
    expired["instance"]["session_timeout_ms"] = json!(1);
    let forwarded = json!({"episode_id":episode,"attempt_id":1,"lease":dispatch["lease"],"operation_id":"expired","kind":"exec","payload":{"argv":["true"]}});
    let error = uenv_server::infrastructure::worker_client::proxy_instance(
        "http://[invalid",
        &forwarded,
        &expired,
        &harness.application.schema,
    )
    .await
    .unwrap_err();
    assert_eq!(error.code(), tonic::Code::DeadlineExceeded);
    assert_eq!(error.message(), "INSTANCE_SESSION_TIMEOUT");
    assert_eq!(mock.executions.load(Ordering::SeqCst), 3);
    server.abort();
    worker_server.abort();
}
