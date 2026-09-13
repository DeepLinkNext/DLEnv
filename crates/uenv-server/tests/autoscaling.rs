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
    json!({"worker_id":"template","endpoint":"http://127.0.0.1:1","capacity":4,"capabilities":[],"components":[{"id":"dataset"},{"id":"agent"},{"id":"backend"}],"resource_capacity":resources(16)})
}
fn plan(memory: u64) -> Value {
    json!({"deadline_at_ms":1000000,"required_capabilities":[],"dataset_package":{"id":"dataset"},"agent":{"implementation":{"id":"agent"}},"backend":{"implementation":{"id":"backend"},"resources":resources(memory)},"tools":[]})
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
    DeploymentConfiguration {
        machines: vec![Machine {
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
        worker: WorkerTemplate {
            program: "/tmp/uenv/worker".into(),
            program_digest: format!("sha256:{}", "a".repeat(64)),
            config: json!({"capacity":4,"resource_capacity":resources(16),"runtime":{}}),
            control_resources: resources(4),
        },
    }
}
fn probe(now: u64) -> MachineProbe {
    MachineProbe {
        sampled_at_ms: now,
        available_memory_bytes: 1000,
        available_disk_bytes: 1000,
        cpu_pressure: 0.0,
        memory_pressure: 0.0,
        io_pressure: 0.0,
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
            &[("machine-1".into(), probe(now))],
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
    let snapshot = json!({"registration":i.registration,"heartbeat":{"active_leases":[],"available_slots":4,"draining":false},"draining":false,"seen_at_ms":now,"reservations":[],"known_leases":[]});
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
fn machine_transactions_retain_unknown_launch_and_fence_old_coordinator() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut a = repository(&path);
    let mut b = repository(&path);
    assert!(a.acquire("a", 100).unwrap());
    assert!(!b.acquire("b", 101).unwrap());
    let mut cfg = configuration();
    cfg.machines[0].resource_capacity["memory_bytes"] = json!(25);
    let i = a
        .reserve_launch(
            "a",
            &settings(),
            &cfg,
            &[("machine-1".into(), probe(100))],
            &registration(),
            100,
        )
        .unwrap()
        .unwrap();
    assert!(
        a.reserve_launch(
            "a",
            &settings(),
            &cfg,
            &[("machine-1".into(), probe(100))],
            &registration(),
            100
        )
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
            &[("machine-1".into(), probe(30101))],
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
            &[("machine-1".into(), probe(30101))],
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
    config.machines[0].resource_capacity["memory_bytes"] = json!(12);
    let mut second = config.machines[0].clone();
    second.id = "machine-2".into();
    second.work_directory = "/tmp/uenv/other".into();
    config.machines.push(second);
    let probes = vec![
        ("machine-1".into(), probe(20000)),
        ("machine-2".into(), probe(20000)),
    ];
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
    cfg.worker.config["worker_id"] = json!("duplicate");
    assert!(validate(&settings(), Some(&cfg)).is_err());
    assert!(
        serde_json::from_value::<uenv_server::config::PlacementSettings>(
            json!({"strategy":"unknown"})
        )
        .is_err()
    );
    for bad in ["/tmp/uenv/../other", "/tmp/../etc"] {
        let mut cfg = configuration();
        cfg.machines[0].work_directory = bad.into();
        assert!(validate(&settings(), Some(&cfg)).is_err());
    }
    let mut cfg = configuration();
    cfg.worker.program_digest = format!("sha256:{}", "z".repeat(64));
    assert!(validate(&settings(), Some(&cfg)).is_err());
    let mut cfg = configuration();
    cfg.machines[0].ssh_target = Some(String::new());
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
    allow_drain: std::sync::atomic::AtomicBool,
}
#[tonic::async_trait]
impl DeploymentClient for External {
    async fn probe(&self, _: &Machine) -> Result<MachineProbe> {
        Ok(probe(100))
    }
    async fn inspect(&self, _: &ManagedWorker) -> Result<ProcessState> {
        Ok(ProcessState::Running)
    }
    async fn start(&self, _: &ManagedWorker) -> Result<ProcessState> {
        self.starts.fetch_add(1, Ordering::SeqCst);
        Ok(ProcessState::Running)
    }
    async fn stop(&self, _: &ManagedWorker) -> Result<ProcessState> {
        self.stops.fetch_add(1, Ordering::SeqCst);
        Ok(ProcessState::Stopped)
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
        repo.heartbeat_worker(&json!({"worker_id":i.worker_id,"available_slots":4,"active_leases":[],"draining":false,"timestamp_ms":100}),100).unwrap();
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
    external.allow_drain.store(true, Ordering::SeqCst);
    clock.0.store(12000, Ordering::SeqCst);
    scaler.reconcile().await.unwrap();
    assert_eq!(external.stops.load(Ordering::SeqCst), 1);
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
