use serde_json::Value;
use serde_json::json;
use std::path::Path;
use std::sync::Arc;
use std::sync::Mutex;
use std::sync::atomic::AtomicU64;
use std::sync::atomic::Ordering;
use uenv_contracts::Result;
use uenv_server::application::autoscaler::Autoscaler;
use uenv_server::application::deployment_manager::DeploymentManager;
use uenv_server::domain::deployment::*;
use uenv_server::domain::ports::*;
use uenv_server::infrastructure::sqlite_deployment_repository::SqliteDeploymentRepository;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository;
fn resources(memory: u64) -> Value {
    json!({"cpu_cores":1,"memory_bytes":memory,"disk_bytes":1,"process_limit":1})
}
fn registration() -> Value {
    json!({"worker_id":"template","endpoint":"http://127.0.0.1:1","capacity":4,"capabilities":[],"datasets":["test-release"],"components":[{"id":"dataset"},{"id":"agent"},{"id":"backend"}],"resource_capacity":resources(16)})
}
fn plan(memory: u64) -> Value {
    json!({"deadline_at_ms":1000000,"resolved_dataset":"test-release","required_capabilities":[],"dataset_package":{"id":"dataset"},"agent":{"implementation":{"id":"agent"}},"backend":{"implementation":{"id":"backend"},"resources":resources(memory)},"tools":[]})
}
fn settings() -> AutoscalingSettings {
    AutoscalingSettings {
        enabled: true,
        min_workers: 0,
        max_workers: 10,
        max_starting_workers: 3,
        scale_up_delay_ms: 10,
        scale_down_idle_ms: 100,
    }
}
fn configuration() -> DeploymentConfiguration {
    DeploymentConfiguration::Systemd {
        machines: vec![SystemdMachine {
            id: "machine-1".into(),
            ssh_target: None,
            ssh_identity_file: None,
            helper: "/tmp/uenv/helper".into(),
            work_directory: "/tmp/uenv/instances".into(),
            worker_host: "127.0.0.1".into(),
            port_start: 10000,
            port_end: 10010,
            resource_capacity: json!({"cpu_cores":100,"memory_bytes":100,"disk_bytes":100,"process_limit":100}),
        }],
        program: "/tmp/uenv/worker".into(),
        program_digest: format!("sha256:{}", "a".repeat(64)),
        worker: WorkerTemplate {
            config: json!({"capacity":4,"resource_capacity":resources(16),"runtime":{}}),
            control_resources: resources(4),
        },
    }
}
fn machines(configuration: &DeploymentConfiguration) -> &Vec<SystemdMachine> {
    let DeploymentConfiguration::Systemd { machines, .. } = configuration else {
        unreachable!()
    };
    machines
}
fn machines_mut(configuration: &mut DeploymentConfiguration) -> &mut Vec<SystemdMachine> {
    let DeploymentConfiguration::Systemd { machines, .. } = configuration else {
        unreachable!()
    };
    machines
}
fn probe(now: u64) -> ProvisioningCapacity {
    ProvisioningCapacity {
        target_id: "machine-1".into(),
        sampled_at_ms: now,
        available_memory_bytes: 1000,
        available_disk_bytes: 1000,
        cpu_pressure: 0.0,
        memory_pressure: 0.0,
        io_pressure: 0.0,
    }
}
fn kubernetes_configuration(root: &Path) -> DeploymentConfiguration {
    DeploymentConfiguration::Kubernetes {
        namespace: "uenv".into(),
        container_template: json!({"image": format!("example/uenv-worker@sha256:{}", "b".repeat(64)), "imagePullPolicy":"IfNotPresent"}),
        service_account: "uenv-worker".into(),
        storage_class: "fast-rwo".into(),
        worker_port: 19100,
        api_server: Some("https://kubernetes.default.svc".into()),
        token_file: Some(root.join("service-account.token")),
        ca_certificate: Some(root.join("service-account.crt")),
        worker: WorkerTemplate {
            config: json!({
                "capacity":4,
                "resource_capacity":resources(16),
                "runtime":{},
                "dispatch_key_file":root.join("dispatch.key"),
                "tls":{"certificate":root.join("worker.crt"),"private_key":root.join("worker.key")}
            }),
            control_resources: resources(4),
        },
    }
}
fn repository(path: &Path) -> SqliteDeploymentRepository {
    SqliteEpisodeRepository::open(path, 100).unwrap();
    SqliteDeploymentRepository::open(path).unwrap()
}
#[test]
fn pending_workers_count_as_capacity_but_do_not_double_count_when_registered() {
    let temp = tempfile::tempdir().unwrap();
    let mut repo = repository(&temp.path().join("server.db"));
    let now = 100;
    repo.acquire("a", now).unwrap();
    let i = repo
        .reserve_launch(
            "a",
            &settings(),
            &configuration(),
            &[probe(now)],
            &registration(),
            now,
        )
        .unwrap()
        .unwrap();
    let mut tasks = vec![plan(4); 6];
    for t in &mut tasks {
        t["backend"]["resources"]["cpu_cores"] = json!(0.1);
        t["backend"]["resources"]["disk_bytes"] = json!(0);
        t["backend"]["resources"]["process_limit"] = json!(0);
    }
    assert_eq!(
        additional_workers(&tasks, &[], std::slice::from_ref(&i), &registration(), now).unwrap(),
        1
    );
    let snapshot = json!({"registration":i.registration,"heartbeat":{"preparation_ready":true,"active_leases":[],"available_slots":4,"draining":false},"draining":false,"seen_at_ms":now,"reservations":[],"known_leases":[]});
    assert_eq!(
        additional_workers(&tasks, &[snapshot], &[i], &registration(), now).unwrap(),
        1
    );
    tasks[0]["dataset_package"]["id"] = json!("incompatible");
    assert_eq!(
        additional_workers(&tasks[..1], &[], &[], &registration(), now).unwrap(),
        0
    );
}

#[test]
fn scale_counts_apply_minimum_delay_and_both_launch_limits() {
    let mut limits = settings();
    limits.min_workers = 3;
    limits.max_workers = 8;
    limits.max_starting_workers = 2;
    assert_eq!(scale_up_count(&limits, 1, 0, 7, false), 2);
    assert_eq!(scale_up_count(&limits, 5, 1, 7, true), 1);
    assert_eq!(scale_up_count(&limits, 8, 0, 7, true), 0);
    assert_eq!(scale_down_count(&limits, 8, 7), 5);
    assert_eq!(scale_down_count(&limits, 3, 2), 0);
    assert_eq!(scale_down_count(&limits, 5, 1), 1);
}

#[test]
fn kubernetes_launch_intent_needs_no_machine_probe_and_has_a_stable_service() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut repo = repository(&path);
    let configuration = kubernetes_configuration(temp.path());
    validate(&settings(), Some(&configuration)).unwrap();
    repo.acquire("a", 100).unwrap();
    let worker = repo
        .reserve_launch("a", &settings(), &configuration, &[], &registration(), 100)
        .unwrap()
        .unwrap();
    assert!(matches!(worker.location, WorkerLocation::Kubernetes { .. }));
    assert_eq!(
        worker.registration["endpoint"],
        format!("https://{}.uenv.svc:19100", worker.worker_id)
    );
    drop(repo);
    assert_eq!(
        repository(&path).instances().unwrap()[0].worker_id,
        worker.worker_id
    );
}

#[test]
fn deployment_configuration_selects_exactly_one_provider() {
    let temp = tempfile::tempdir().unwrap();
    let value = serde_json::to_value(kubernetes_configuration(temp.path())).unwrap();
    assert_eq!(value["type"], "kubernetes");
    assert!(serde_json::from_value::<DeploymentConfiguration>(value.clone()).is_ok());
    let mut mixed = value;
    mixed["machines"] = json!([]);
    assert!(serde_json::from_value::<DeploymentConfiguration>(mixed).is_err());
    assert!(serde_json::from_value::<DeploymentConfiguration>(json!({"worker":{}})).is_err());
    let mut systemd = serde_json::to_value(configuration()).unwrap();
    assert_eq!(systemd["type"], "systemd");
    systemd["namespace"] = json!("uenv");
    assert!(serde_json::from_value::<DeploymentConfiguration>(systemd).is_err());
}

#[test]
fn persisted_systemd_workers_from_the_previous_layout_are_migrated_on_read() {
    let config = configuration();
    let DeploymentConfiguration::Systemd {
        machines,
        program,
        program_digest,
        worker,
    } = config
    else {
        unreachable!()
    };
    let old = json!({
        "worker_id":"managed-0123456789abcdef0123456789abcdef",
        "machine":machines[0],
        "port":10000,
        "template":{
            "program":program,
            "program_digest":program_digest,
            "config":worker.config,
            "control_resources":worker.control_resources
        },
        "registration":registration(),
        "token":"token",
        "state":"running",
        "created_at_ms":1,
        "idle_since_ms":null,
        "retry_after_ms":1,
        "last_error":null
    });
    let migrated: ManagedWorker = serde_json::from_value(old).unwrap();
    assert!(matches!(
        migrated.location,
        WorkerLocation::Systemd { port: 10000, .. }
    ));
    assert_eq!(migrated.template.config["capacity"], 4);
}
#[test]
fn machine_transactions_retain_unknown_launch_and_fence_old_coordinator() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut a = repository(&path);
    let mut b = repository(&path);
    assert!(a.acquire("a", 100).unwrap());
    assert!(!b.acquire("b", 101).unwrap());
    let mut cfg = configuration();
    machines_mut(&mut cfg)[0].resource_capacity["memory_bytes"] = json!(25);
    let i = a
        .reserve_launch("a", &settings(), &cfg, &[probe(100)], &registration(), 100)
        .unwrap()
        .unwrap();
    assert!(
        a.reserve_launch("a", &settings(), &cfg, &[probe(100)], &registration(), 100)
            .unwrap()
            .is_none()
    );
    drop(a);
    let mut a = repository(&path);
    assert_eq!(a.instances().unwrap()[0].worker_id, i.worker_id);
    assert!(b.acquire("b", 30101).unwrap());
    assert!(
        a.reserve_launch(
            "a",
            &settings(),
            &cfg,
            &[probe(30101)],
            &registration(),
            30101
        )
        .is_err()
    );
    assert!(
        b.reserve_launch(
            "b",
            &settings(),
            &cfg,
            &[probe(30101)],
            &registration(),
            30101
        )
        .unwrap()
        .is_none()
    );
}
#[test]
fn machine_fragments_stale_probes_and_pressure_cannot_create_capacity() {
    let temp = tempfile::tempdir().unwrap();
    let mut repo = repository(&temp.path().join("server.db"));
    repo.acquire("a", 20000).unwrap();
    let mut config = configuration();
    machines_mut(&mut config)[0].resource_capacity["memory_bytes"] = json!(12);
    let mut second = machines(&config)[0].clone();
    second.id = "machine-2".into();
    second.work_directory = "/tmp/uenv/other".into();
    machines_mut(&mut config).push(second);
    let mut second_probe = probe(20000);
    second_probe.target_id = "machine-2".into();
    let probes = vec![probe(20000), second_probe];
    assert!(
        repo.reserve_launch("a", &settings(), &config, &probes, &registration(), 20000)
            .unwrap()
            .is_none()
    );
    assert!(!probe(0).admits(&[resources(1)], 20000));
    let mut busy = probe(20000);
    busy.memory_pressure = 50.0;
    assert!(!busy.admits(&[resources(1)], 20000));
}
#[test]
fn invalid_configuration_and_unknown_strategy_fail_before_start() {
    let mut s = settings();
    s.min_workers = 11;
    assert!(validate(&s, Some(&configuration())).is_err());
    let mut cfg = configuration();
    cfg.worker_mut().config["worker_id"] = json!("duplicate");
    assert!(validate(&settings(), Some(&cfg)).is_err());
    assert!(
        serde_json::from_value::<uenv_server::config::PlacementSettings>(
            json!({"strategy":"unknown"})
        )
        .is_err()
    );
    for bad in ["/tmp/uenv/../other", "/tmp/../etc"] {
        let mut cfg = configuration();
        machines_mut(&mut cfg)[0].work_directory = bad.into();
        assert!(validate(&settings(), Some(&cfg)).is_err());
    }
    let mut cfg = configuration();
    let DeploymentConfiguration::Systemd { program_digest, .. } = &mut cfg else {
        unreachable!()
    };
    *program_digest = format!("sha256:{}", "z".repeat(64));
    assert!(validate(&settings(), Some(&cfg)).is_err());
    let mut cfg = configuration();
    machines_mut(&mut cfg)[0].ssh_target = Some(String::new());
    assert!(validate(&settings(), Some(&cfg)).is_err());
    let defaults: uenv_server::config::PlacementSettings =
        serde_json::from_value(json!({})).unwrap();
    assert_eq!(
        defaults.strategy,
        uenv_server::domain::placement_policy::PlacementStrategy::RoundRobin
    );
}
struct Clock(AtomicU64);
impl uenv_common::ports::Clock for Clock {
    fn unix_time_ms(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
    fn monotonic_ms(&self) -> u64 {
        self.unix_time_ms()
    }
}
#[derive(Default)]
struct External {
    starts: AtomicU64,
    stops: AtomicU64,
    observation: AtomicU64,
    stop_outcome: AtomicU64,
    allow_drain: std::sync::atomic::AtomicBool,
}
#[tonic::async_trait]
impl WorkerProvisioner for External {
    async fn provisioning_capacity(&self) -> Result<Vec<ProvisioningCapacity>> {
        Ok(vec![probe(100)])
    }
    async fn observe(&self, _: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        Ok(if self.observation.load(Ordering::SeqCst) == 0 {
            WorkerDeploymentObservation::Running
        } else {
            WorkerDeploymentObservation::Absent
        })
    }
    async fn ensure_running(&self, _: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        self.starts.fetch_add(1, Ordering::SeqCst);
        Ok(WorkerDeploymentObservation::Running)
    }
    async fn ensure_stopped(&self, _: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        self.stops.fetch_add(1, Ordering::SeqCst);
        Ok(if self.stop_outcome.load(Ordering::SeqCst) == 0 {
            WorkerDeploymentObservation::Stopped
        } else {
            WorkerDeploymentObservation::Unknown
        })
    }
}
#[tonic::async_trait]
impl WorkerControl for External {
    async fn drain(&self, _: &str, _: &str, _: &str) -> Result<bool> {
        Ok(self.allow_drain.load(Ordering::SeqCst))
    }
}
#[tokio::test]
async fn scale_down_waits_for_worker_outbox_and_does_not_adopt_manual_workers() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let episodes: SharedEpisodeRepository = Arc::new(Mutex::new(Box::new(
        SqliteEpisodeRepository::open(&path, 100).unwrap(),
    )));
    let deployments: SharedDeploymentRepository = Arc::new(Mutex::new(Box::new(
        SqliteDeploymentRepository::open(&path).unwrap(),
    )));
    let clock = Arc::new(Clock(AtomicU64::new(100)));
    let external = Arc::new(External::default());
    let manager = Arc::new(DeploymentManager::new(
        deployments.clone(),
        episodes.clone(),
        external.clone(),
        external.clone(),
        Arc::new(tokio::sync::Notify::new()),
        clock.clone(),
    ));
    let mut minimum = settings();
    minimum.min_workers = 1;
    Autoscaler::new(minimum, configuration(), registration(), manager.clone())
        .reconcile()
        .await
        .unwrap();
    assert_eq!(external.starts.load(Ordering::SeqCst), 1);
    let i = deployments.lock().unwrap().instances().unwrap().remove(0);
    {
        let mut repo = episodes.lock().unwrap();
        repo.register_worker(&i.registration).unwrap();
        repo.heartbeat_worker(&json!({"worker_id":i.worker_id,"available_slots":4,"preparation_ready":true,"active_leases":[],"draining":false,"timestamp_ms":100}),100).unwrap();
        let mut manual = registration();
        manual["worker_id"] = json!("manual");
        repo.register_worker(&manual).unwrap();
    }
    clock.0.store(6000, Ordering::SeqCst);
    let scaler = Autoscaler::new(settings(), configuration(), registration(), manager.clone());
    scaler.reconcile().await.unwrap(); // first observed idle
    clock.0.store(8000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap(); // persist drain
    assert_eq!(
        deployments.lock().unwrap().instances().unwrap()[0].state,
        InstanceState::Draining
    );
    clock.0.store(10000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap();
    assert_eq!(external.stops.load(Ordering::SeqCst), 0);
    external.stop_outcome.store(1, Ordering::SeqCst);
    external.allow_drain.store(true, Ordering::SeqCst);
    clock.0.store(12000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap();
    assert_eq!(external.stops.load(Ordering::SeqCst), 1);
    assert_eq!(
        deployments.lock().unwrap().instances().unwrap()[0].state,
        InstanceState::Stopping
    );
    external.observation.store(1, Ordering::SeqCst);
    clock.0.store(18000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap();
    assert_eq!(external.starts.load(Ordering::SeqCst), 1);
    assert_eq!(external.stops.load(Ordering::SeqCst), 2);
    assert_eq!(
        deployments.lock().unwrap().instances().unwrap()[0].state,
        InstanceState::Stopping
    );
    external.stop_outcome.store(0, Ordering::SeqCst);
    clock.0.store(24000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap();
    assert_eq!(
        deployments.lock().unwrap().instances().unwrap()[0].state,
        InstanceState::Stopped
    );
    assert!(
        episodes
            .lock()
            .unwrap()
            .workers()
            .unwrap()
            .iter()
            .any(|s| s["registration"]["worker_id"] == "manual" && s["draining"] == false)
    );
}
