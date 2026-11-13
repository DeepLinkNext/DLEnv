use super::*;
use serde_json::json;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

struct InstanceBackend {
    closed: AtomicBool,
    cancelled: AtomicBool,
    fail_cleanup: bool,
    successful_exec: AtomicBool,
    executions: AtomicUsize,
    closes: AtomicUsize,
}
impl InstanceSessionBackend for InstanceBackend {
    fn health(&self, _: &InstanceHandle) -> Result<Value> {
        Ok(json!({"ok":true}))
    }
    fn exec(&self, _: &InstanceHandle, operation: &Value) -> Result<Value> {
        self.executions.fetch_add(1, Ordering::SeqCst);
        if operation["block_until_cancel"] == true {
            let deadline = std::time::Instant::now() + Duration::from_secs(5);
            while !self.cancelled.load(Ordering::SeqCst) {
                if std::time::Instant::now() >= deadline {
                    return Err(ControlError::new("TEST_CANCEL_NOT_OBSERVED"));
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            return Err(ControlError::new("EPISODE_CANCELLED"));
        }
        if self.successful_exec.load(Ordering::SeqCst) {
            std::thread::sleep(Duration::from_millis(20));
            return Ok(json!({"exit_code":0}));
        }
        Err(ControlError::new("LOCAL_INSTANCE_EXEC_TIMEOUT"))
    }
    fn upload(&self, _: &InstanceHandle, _: &str, _: &[u8]) -> Result<Value> {
        unreachable!()
    }
    fn download(&self, _: &InstanceHandle, _: &str) -> Result<Vec<u8>> {
        unreachable!()
    }
    fn download_dir(&self, _: &InstanceHandle, _: &str) -> Result<Vec<u8>> {
        unreachable!()
    }
    fn close(&self, _: &InstanceHandle, _: usize) -> Result<()> {
        self.closes.fetch_add(1, Ordering::SeqCst);
        if self.fail_cleanup {
            return Err(ControlError::new("CONTAINER_CLEANUP_FAILED"));
        }
        self.closed.store(true, Ordering::SeqCst);
        Ok(())
    }
    fn request_cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }
    fn resource_sample(&self, _: &InstanceHandle) -> Option<Value> {
        self.closed.load(Ordering::SeqCst).then(|| json!({
            "memory_peak_bytes":4096,"memory_status":"observed","oom_killed":false,
            "workspace_memory_accounting":"task_cgroup_v1","duration_ms":100,
            "cpu_usage_usec":100,"cpu_status":"observed","pids_peak":2,"process_status":"observed"
        }))
    }
}

fn instance_service(
    fail_cleanup: bool,
) -> (
    tempfile::TempDir,
    WorkerEpisodeService,
    Value,
    Arc<InstanceBackend>,
) {
    let root = tempfile::tempdir().unwrap();
    let schema = Arc::new(ContractSchema::bundled());
    let now = SystemClock.unix_time_ms();
    let resources =
        json!({"cpu_cores":1,"memory_bytes":1073741824,"process_limit":64,"disk_bytes":1073741824});
    let plan = uenv_common::validation::seal_plan(&json!({
        "episode_id":"interactive","run_id":"run","attempt_id":1,"purpose":"trajectory_collection",
        "execution_kind":"instance_interaction","seed":0,"required_capabilities":["local_instance.v1"],
        "internet_access":false,"tools":[],"deadline_at_ms":now+600000,"scheduling_resources":resources,
        "limits":{"total_timeout_ms":600000,"finalize_reserve_ms":30000},
        "instance":{"image":"img:1","cluster_name":"dbox","ttl_seconds":60,"user":"alice","project":"p",
            "credential_ref":"credential","network_policy":"restricted","session_timeout_ms":600000,"resources":resources}
    })).unwrap();
    let lease = uenv_server::application::lease::issue("worker", 1, now + 600000).unwrap();
    let dispatch = json!({"plan":plan,"lease":lease,"remaining_timeout_ms":600000,
        "consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    let mut ledger = WorkerLedger::open(&root.path().join("worker.db")).unwrap();
    ledger
        .claim(&dispatch, &schema, "worker", 1, now, 1)
        .unwrap();
    let handle = InstanceHandle {
        env_id: "instance".into(),
        url: "docker://instance".into(),
        container_id: Some("instance".into()),
    };
    ledger
        .save_instance_state("interactive", 1, "ready", Some(&handle.to_json()), now)
        .unwrap();
    let service = WorkerEpisodeService::new(schema, json!({"worker_id":"worker","endpoint":"http://127.0.0.1:19100",
        "capacity":1,"capabilities":["local_instance.v1"],"datasets":[],"components":[],"resource_capacity":resources}),
        1, ledger, root.path().join("files")).unwrap();
    let backend = instance_backend(fail_cleanup);
    service.instance_supervisors.lock().unwrap().insert(
        ("interactive".into(), 1),
        Arc::new(InstanceInteractionSupervisor::new(backend.clone(), handle)),
    );
    (root, service, dispatch, backend)
}

fn instance_backend(fail_cleanup: bool) -> Arc<InstanceBackend> {
    Arc::new(InstanceBackend {
        closed: AtomicBool::new(false),
        cancelled: AtomicBool::new(false),
        fail_cleanup,
        successful_exec: AtomicBool::new(false),
        executions: AtomicUsize::new(0),
        closes: AtomicUsize::new(0),
    })
}

fn request(dispatch: &Value) -> Value {
    json!({"episode_id":"interactive","attempt_id":1,"lease":dispatch["lease"]})
}

#[test]
fn saved_instance_owner_survives_provider_default_changes() {
    const CHILD: &str = "UENV_TEST_SAVED_INSTANCE_OWNER";
    if std::env::var_os(CHILD).is_none() {
        // A child test process gives each provider setting its own environment;
        // changing process-global variables would race other lifecycle tests.
        for provider in ["local", "env_gateway"] {
            let output = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "application::episode_service::instance_lifecycle_tests::saved_instance_owner_survives_provider_default_changes",
                    "--nocapture",
                ])
                .env(CHILD, "1")
                .env("UENV_INSTANCE_PROVIDER", provider)
                .env_remove("UENV_ENV_GATEWAY_URL")
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "provider setting {provider}: {}{}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            assert!(String::from_utf8_lossy(&output.stdout).contains("running 1 test"));
        }
        return;
    }
    let (_root, service, dispatch, _) = instance_service(false);
    for (saved, expected) in [
        (
            json!({"env_id":"remote","url":"http://gateway.example/remote"}),
            "ENV_GATEWAY_NOT_CONFIGURED",
        ),
        (
            json!({"env_id":"local","url":"docker://local"}),
            "LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED",
        ),
        (
            json!({"env_id":"local","url":"","container_id":"local","provider":"local_docker"}),
            "LOCAL_INSTANCE_DOCKER_NOT_CONFIGURED",
        ),
    ] {
        let handle = InstanceHandle::from_json(&saved).unwrap();
        let error = service
            .instance_backend_for_handle(&handle, &dispatch["plan"])
            .err()
            .expect("the persisted owner's configuration is required");
        assert_eq!(error.code, expected);
    }
}

#[test]
fn successful_close_reports_observed_sample_after_cleanup() {
    let (_root, service, dispatch, backend) = instance_service(false);
    let result = service.close_instance(&request(&dispatch)).unwrap();
    assert!(backend.closed.load(Ordering::SeqCst));
    assert_eq!(result["cleanup_status"], "completed");
    assert_eq!(result["resource_sample"]["memory_peak_bytes"], 4096);
    assert_eq!(
        service.instance_state("interactive", 1).unwrap().unwrap()["state"],
        "closed"
    );
}

#[test]
fn timed_out_exec_ends_instance_and_retains_unconfirmed_cleanup() {
    for fail_cleanup in [false, true] {
        let (_root, service, dispatch, backend) = instance_service(fail_cleanup);
        let mut request = request(&dispatch);
        request["operation_id"] = json!("operation");
        request["kind"] = json!("exec");
        request["payload"] = json!({"command":"sleep 60","timeout_sec":1});
        let response = service.proxy_instance(&request).unwrap();
        assert_eq!(response["state"], "known_error");
        let result = &service.pending_reports().unwrap()[0]["result"];
        assert_eq!(result["execution_status"], "timeout");
        assert_eq!(
            result["cleanup_status"],
            if fail_cleanup { "pending" } else { "completed" }
        );
        assert_eq!(backend.closed.load(Ordering::SeqCst), !fail_cleanup);
        assert_eq!(
            service
                .ledger
                .lock()
                .unwrap()
                .instance_orphan_retries()
                .unwrap()
                .len(),
            usize::from(fail_cleanup)
        );
    }
}

#[test]
fn idle_instance_ttl_and_explicit_cancel_use_the_same_cleanup() {
    let (_root, service, dispatch, backend) = instance_service(false);
    let accepted = dispatch["plan"]["deadline_at_ms"].as_u64().unwrap() - 600000;
    service.expire_instances(accepted + 59999).unwrap();
    assert!(!backend.closed.load(Ordering::SeqCst));
    service.expire_instances(accepted + 60000).unwrap();
    assert!(backend.closed.load(Ordering::SeqCst));
    assert_eq!(
        service.pending_reports().unwrap()[0]["result"]["execution_status"],
        "timeout"
    );
    let (_root, service, _dispatch, backend) = instance_service(false);
    service.request_cancel("interactive").unwrap();
    assert!(backend.closed.load(Ordering::SeqCst));
    assert_eq!(
        service.pending_reports().unwrap()[0]["result"]["execution_status"],
        "cancelled"
    );
}

#[test]
fn instance_abort_validates_assignment_and_repeats_without_releasing_unknown_cleanup() {
    for fail_cleanup in [false, true] {
        let (_root, service, dispatch, backend) = instance_service(fail_cleanup);
        let mut wrong = dispatch.clone();
        wrong["lease"] = uenv_server::application::lease::issue(
            "worker",
            1,
            SystemClock.unix_time_ms() + 600000,
        )
        .unwrap();
        assert_eq!(
            service.abort_dispatch(&wrong).unwrap_err().code,
            "DISPATCH_IDENTITY_CONFLICT"
        );
        wrong["lease"]["worker_id"] = json!("other-worker");
        assert_eq!(
            service.abort_dispatch(&wrong).unwrap_err().code,
            "WORKER_IDENTITY_MISMATCH"
        );
        assert!(!service.is_attempt_cancelled("interactive", 1).unwrap());
        assert_eq!(backend.closes.load(Ordering::SeqCst), 0);

        assert!(service.abort_dispatch(&dispatch).unwrap());
        let reports = service.pending_reports().unwrap();
        assert_eq!(reports.len(), 1);
        assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
        assert_eq!(
            reports[0]["result"]["cleanup_status"],
            if fail_cleanup { "pending" } else { "completed" }
        );
        assert_eq!(
            service.instance_state("interactive", 1).unwrap().unwrap()["state"],
            if fail_cleanup { "unknown" } else { "error" }
        );
        assert!(service.abort_dispatch(&dispatch).unwrap());
        assert_eq!(service.pending_reports().unwrap(), reports);
        assert_eq!(backend.closes.load(Ordering::SeqCst), 1);
        assert!(!service.is_cancelled("interactive").unwrap());
        assert_eq!(
            service
                .ledger
                .lock()
                .unwrap()
                .instance_orphan_retries()
                .unwrap()
                .len(),
            usize::from(fail_cleanup)
        );
    }
}

#[test]
fn abort_before_instance_claim_never_creates_a_session_and_replays_one_result() {
    let (_root, service, mut queued, backend) = instance_service(false);
    queued["plan"]["episode_id"] = json!("queued-instance");
    queued["plan"] = uenv_common::validation::seal_plan(&queued["plan"]).unwrap();
    assert!(service.abort_dispatch(&queued).unwrap());
    assert!(service.abort_dispatch(&queued).unwrap());
    assert!(
        service
            .execute(
                &queued,
                service.schema(),
                |_| panic!("aborted dispatch ran"),
                |_| panic!("unclaimed dispatch has no resources")
            )
            .unwrap()
            .is_none()
    );
    let reports = service.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["episode_id"], "queued-instance");
    assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
    assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
    assert!(
        service
            .instance_state("queued-instance", 1)
            .unwrap()
            .is_none()
    );
    assert_eq!(backend.closes.load(Ordering::SeqCst), 0);
    assert_eq!(
        service.instance_state("interactive", 1).unwrap().unwrap()["state"],
        "ready"
    );
}

#[test]
fn late_instance_abort_cannot_cancel_a_new_attempt_of_the_same_episode() {
    let (_root, service, first, first_backend) = instance_service(false);
    assert!(service.abort_dispatch(&first).unwrap());
    let mut next = first.clone();
    next["plan"]["attempt_id"] = json!(2);
    next["plan"] = uenv_common::validation::seal_plan(&next["plan"]).unwrap();
    next["lease"] =
        uenv_server::application::lease::issue("worker", 1, SystemClock.unix_time_ms() + 600000)
            .unwrap();
    let handle = InstanceHandle {
        env_id: "next-instance".into(),
        url: "docker://next-instance".into(),
        container_id: Some("next-instance".into()),
    };
    {
        let mut ledger = service.ledger.lock().unwrap();
        assert!(
            ledger
                .claim(
                    &next,
                    service.schema(),
                    "worker",
                    1,
                    SystemClock.unix_time_ms(),
                    1
                )
                .unwrap()
        );
        ledger
            .save_instance_state(
                "interactive",
                2,
                "ready",
                Some(&handle.to_json()),
                SystemClock.unix_time_ms(),
            )
            .unwrap();
    }
    let next_backend = instance_backend(false);
    service.instance_supervisors.lock().unwrap().insert(
        ("interactive".into(), 2),
        Arc::new(InstanceInteractionSupervisor::new(
            next_backend.clone(),
            handle,
        )),
    );
    assert!(service.abort_dispatch(&first).unwrap());
    assert!(!service.is_attempt_cancelled("interactive", 2).unwrap());
    assert!(!next_backend.cancelled.load(Ordering::SeqCst));
    assert_eq!(
        service.instance_state("interactive", 2).unwrap().unwrap()["state"],
        "ready"
    );
    assert_eq!(service.pending_reports().unwrap().len(), 1);
    assert_eq!(first_backend.closes.load(Ordering::SeqCst), 1);
    assert!(service.abort_dispatch(&next).unwrap());
    assert_eq!(next_backend.closes.load(Ordering::SeqCst), 1);
    assert_eq!(service.pending_reports().unwrap().len(), 2);
}

#[test]
fn abort_after_claim_before_create_prevents_gateway_side_effects() {
    let (_root, service, dispatch, backend) = instance_service(false);
    service.instance_supervisors.lock().unwrap().clear();
    service
        .ledger
        .lock()
        .unwrap()
        .save_instance_state(
            "interactive",
            1,
            "pending",
            Some(&json!({"creation_state":"not_started"})),
            SystemClock.unix_time_ms(),
        )
        .unwrap();
    assert!(service.abort_dispatch(&dispatch).unwrap());
    let listener = gateway_listener();
    let client = Arc::new(
        EnvGatewayClient::new(
            &format!("http://{}", listener.local_addr().unwrap()),
            String::new(),
            Duration::from_secs(1),
        )
        .unwrap(),
    );
    assert_eq!(
        service
            .open_gateway_instance(&dispatch["plan"], client, Duration::from_secs(1))
            .unwrap_err()
            .code,
        "EPISODE_CANCELLED"
    );
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    assert_eq!(backend.closes.load(Ordering::SeqCst), 0);
    let reports = service.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
    assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
}

#[test]
fn abort_dispatch_revokes_long_exec_before_waiting_and_records_its_result() {
    let (_root, service, dispatch, backend) = instance_service(false);
    let mut operation = request(&dispatch);
    operation["operation_id"] = json!("long-exec");
    operation["kind"] = json!("exec");
    operation["payload"] = json!({"block_until_cancel":true,"timeout_sec":600});
    let mut queued_operation = operation.clone();
    queued_operation["operation_id"] = json!("queued-exec");
    std::thread::scope(|scope| {
        let running = scope.spawn(|| service.proxy_instance(&operation));
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while backend.executions.load(Ordering::SeqCst) == 0 {
            assert!(std::time::Instant::now() < deadline, "exec never started");
            std::thread::sleep(Duration::from_millis(5));
        }
        let queued = scope.spawn(|| service.proxy_instance(&queued_operation));
        while service
            .instance_operation("interactive", 1, "queued-exec")
            .unwrap()
            .is_none()
        {
            assert!(
                std::time::Instant::now() < deadline,
                "queued operation was not claimed"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
        let started = std::time::Instant::now();
        assert!(service.abort_dispatch(&dispatch).unwrap());
        assert!(started.elapsed() < Duration::from_secs(2));
        let response = running.join().unwrap().unwrap();
        assert_eq!(response["state"], "known_error");
        assert_eq!(response["payload"]["error"], "EPISODE_CANCELLED");
        let response = queued.join().unwrap().unwrap();
        assert_eq!(response["state"], "known_error");
        assert_eq!(response["payload"]["error"], "EPISODE_CANCELLED");
    });
    assert!(backend.closed.load(Ordering::SeqCst));
    let reports = service.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
    assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
    assert!(!service.is_cancelled("interactive").unwrap());
    assert_eq!(backend.executions.load(Ordering::SeqCst), 1);
    assert_eq!(
        service
            .instance_operation("interactive", 1, "long-exec")
            .unwrap()
            .unwrap()["state"],
        "known_error"
    );
}

#[test]
fn operation_identity_includes_kind_and_replays_only_the_same_request() {
    let (_root, service, dispatch, backend) = instance_service(false);
    let mut request = request(&dispatch);
    request["operation_id"] = json!("operation");
    request["kind"] = json!("health");
    request["payload"] = json!({});
    let first = service.proxy_instance(&request).unwrap();
    assert_eq!(service.proxy_instance(&request).unwrap(), first);
    request["kind"] = json!("exec");
    assert_eq!(
        service.proxy_instance(&request).unwrap_err().code,
        "INSTANCE_OPERATION_ID_CONFLICT"
    );
    assert_eq!(backend.executions.load(Ordering::SeqCst), 0);
}

#[test]
fn rejected_payload_does_not_leave_an_operation_in_progress() {
    let (_root, service, dispatch, _) = instance_service(false);
    let mut request = request(&dispatch);
    request["operation_id"] = json!("invalid-upload");
    request["kind"] = json!("upload");
    request["payload"] = json!({});
    let result = service.proxy_instance(&request).unwrap();
    assert_eq!(result["state"], "known_error");
    assert_eq!(result["payload"]["error"], "INSTANCE_UPLOAD_PATH_MISSING");
    assert_eq!(service.proxy_instance(&request).unwrap(), result);
    assert_eq!(
        service
            .instance_operation("interactive", 1, "invalid-upload")
            .unwrap()
            .unwrap()["state"],
        "known_error"
    );
}

#[test]
fn concurrent_duplicates_execute_each_operation_once() {
    let (_root, service, dispatch, backend) = instance_service(false);
    backend.successful_exec.store(true, Ordering::SeqCst);
    for round in 0..20 {
        let mut request = request(&dispatch);
        request["operation_id"] = json!(format!("operation-{round}"));
        request["kind"] = json!("exec");
        request["payload"] = json!({"command":"append-once"});
        let barrier = std::sync::Barrier::new(8);
        std::thread::scope(|scope| {
            let mut handles = Vec::new();
            for _ in 0..8 {
                let (service, request, barrier) = (&service, &request, &barrier);
                handles.push(scope.spawn(move || {
                    barrier.wait();
                    service.proxy_instance(request)
                }));
            }
            for handle in handles {
                match handle.join().unwrap() {
                    Ok(value) => assert_eq!(value["state"], "completed"),
                    Err(error) => assert_eq!(error.code, "INSTANCE_OPERATION_IN_PROGRESS"),
                }
            }
        });
        assert_eq!(
            service.proxy_instance(&request).unwrap()["state"],
            "completed"
        );
        assert_eq!(backend.executions.load(Ordering::SeqCst), round + 1);
    }
}

fn gateway_listener() -> std::net::TcpListener {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    listener
}

fn gateway_request(listener: &std::net::TcpListener) -> (std::net::TcpStream, String) {
    use std::io::Read;
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let mut stream = loop {
        match listener.accept() {
            Ok((stream, _)) => break stream,
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(
                    std::time::Instant::now() < deadline,
                    "provider request never arrived"
                );
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(error) => panic!("provider accept: {error}"),
        }
    };
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let mut bytes = Vec::new();
    loop {
        let mut chunk = [0; 4096];
        let count = stream.read(&mut chunk).unwrap();
        assert!(count > 0);
        bytes.extend_from_slice(&chunk[..count]);
        if let Some(end) = bytes.windows(4).position(|part| part == b"\r\n\r\n") {
            let headers = String::from_utf8_lossy(&bytes[..end]);
            let length = headers
                .lines()
                .find_map(|line| {
                    let (key, value) = line.split_once(':')?;
                    key.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().unwrap())
                })
                .unwrap_or(0);
            if bytes.len() >= end + 4 + length {
                return (stream, headers.lines().next().unwrap().to_owned());
            }
        }
    }
}

fn gateway_response(mut stream: std::net::TcpStream, status: &str, body: Value) {
    use std::io::Write;
    let body = body.to_string();
    write!(stream, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
}

fn gateway_created(listener: &std::net::TcpListener, stream: std::net::TcpStream) {
    gateway_response(
        stream,
        "200 OK",
        json!({"env_id":"known-env", "status":"pending",
        "url":format!("http://{}/instance/known-env/",listener.local_addr().unwrap())}),
    );
}

#[test]
fn confirmed_gateway_identity_survives_readiness_failure_and_cleanup_failure() {
    for fail_cleanup in [false, true] {
        let (_root, service, dispatch, _) = instance_service(false);
        service.instance_supervisors.lock().unwrap().clear();
        let listener = gateway_listener();
        let client = Arc::new(
            EnvGatewayClient::new(
                &format!("http://{}", listener.local_addr().unwrap()),
                String::new(),
                Duration::from_secs(2),
            )
            .unwrap(),
        );
        std::thread::scope(|scope| {
            let opening = scope.spawn(|| {
                service.open_gateway_instance(&dispatch["plan"], client, Duration::from_secs(10))
            });
            let (create, method) = gateway_request(&listener);
            assert!(method.starts_with("POST /envs "));
            gateway_created(&listener, create);
            let (ready, method) = gateway_request(&listener);
            assert!(method.starts_with("GET /envs/known-env "));
            assert_eq!(
                service.instance_state("interactive", 1).unwrap().unwrap()["handle"]["env_id"],
                "known-env"
            );
            gateway_response(ready, "200 OK", json!({"status":"failed"}));
            let error = opening.join().unwrap().unwrap_err();
            assert_eq!(error.code, "ENV_GATEWAY_INSTANCE_FAILED");
            let request = request(&dispatch);
            let service_ref = &service;
            let closing = scope.spawn(move || service_ref.finish_instance(&request, Some(&error)));
            for _ in 0..if fail_cleanup { 3 } else { 1 } {
                let (delete, method) = gateway_request(&listener);
                assert!(method.starts_with("DELETE /envs/known-env "));
                gateway_response(
                    delete,
                    if fail_cleanup {
                        "503 Unavailable"
                    } else {
                        "200 OK"
                    },
                    json!({"ok":!fail_cleanup}),
                );
            }
            let result = closing.join().unwrap().unwrap();
            assert_eq!(
                result["cleanup_status"],
                if fail_cleanup { "pending" } else { "completed" }
            );
        });
        let orphans = service
            .ledger
            .lock()
            .unwrap()
            .instance_orphan_retries()
            .unwrap();
        if fail_cleanup {
            assert_eq!(orphans.len(), 1);
            assert_eq!(orphans[0].1["env_id"], "known-env");
        } else {
            assert!(orphans.is_empty());
        }
    }
}

#[test]
fn gateway_abort_dispatch_during_create_or_ready_cleans_confirmed_identity_once() {
    for during_create in [false, true] {
        let (_root, service, dispatch, _) = instance_service(false);
        service.instance_supervisors.lock().unwrap().clear();
        let listener = gateway_listener();
        let client = Arc::new(
            EnvGatewayClient::new(
                &format!("http://{}", listener.local_addr().unwrap()),
                String::new(),
                Duration::from_secs(2),
            )
            .unwrap(),
        );
        std::thread::scope(|scope| {
            let opening = scope.spawn(|| {
                service.open_gateway_instance(&dispatch["plan"], client, Duration::from_secs(10))
            });
            let (create, method) = gateway_request(&listener);
            assert!(method.starts_with("POST /envs "));
            let held = if during_create {
                create
            } else {
                gateway_created(&listener, create);
                let (ready, method) = gateway_request(&listener);
                assert!(method.starts_with("GET /envs/known-env "));
                ready
            };
            let cancellation = scope.spawn(|| service.abort_dispatch(&dispatch));
            let deadline = std::time::Instant::now() + Duration::from_secs(2);
            while !service.is_attempt_cancelled("interactive", 1).unwrap() {
                assert!(std::time::Instant::now() < deadline);
                std::thread::sleep(Duration::from_millis(5));
            }
            let held_ready = if during_create {
                gateway_created(&listener, held);
                None
            } else {
                Some(held)
            };
            let (delete, method) = gateway_request(&listener);
            assert!(method.starts_with("DELETE /envs/known-env "));
            gateway_response(delete, "200 OK", json!({"ok":true}));
            cancellation.join().unwrap().unwrap();
            if let Some(ready) = held_ready {
                gateway_response(ready, "200 OK", json!({"status":"ready"}));
            }
            assert_eq!(
                opening.join().unwrap().unwrap_err().code,
                "EPISODE_CANCELLED"
            );
        });
        let reports = service.pending_reports().unwrap();
        assert_eq!(reports.len(), 1);
        assert_eq!(reports[0]["result"]["execution_status"], "cancelled");
        assert_eq!(reports[0]["result"]["cleanup_status"], "completed");
        assert!(
            service
                .ledger
                .lock()
                .unwrap()
                .instance_orphan_retries()
                .unwrap()
                .is_empty()
        );
    }
}

#[test]
fn instance_pause_is_rejected_and_close_removes_historical_intent() {
    let (root, service, dispatch, backend) = instance_service(false);
    let store = crate::application::checkpoint::CheckpointStore::open(
        &root.path().join("checkpoints.db"),
        &root.path().join("files"),
    )
    .unwrap();
    let service = service.with_checkpoint_store(store.clone());
    let lease_id = dispatch["lease"]["lease_id"].as_str().unwrap();
    assert_eq!(
        service.request_pause(&dispatch).unwrap_err().code,
        "CHECKPOINT_EXECUTION_UNSUPPORTED"
    );
    assert!(!store.pause_requested("interactive", 1, lease_id).unwrap());
    assert_eq!(
        service.ledger.lock().unwrap().unfinished().unwrap(),
        vec![dispatch.clone()]
    );
    assert!(!backend.closed.load(Ordering::SeqCst));
    // An older implementation could accept instance pause. Ordinary close
    // uses the same terminal bookkeeping and removes its leftover state.
    store
        .request_pause("interactive", 1, lease_id, SystemClock.unix_time_ms())
        .unwrap();
    let result = service.close_instance(&request(&dispatch)).unwrap();
    assert_eq!(result["cleanup_status"], "completed");
    assert!(backend.closed.load(Ordering::SeqCst));
    assert!(!store.pause_requested("interactive", 1, lease_id).unwrap());
}
