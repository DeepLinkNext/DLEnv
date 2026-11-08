//! Explicit administrator-run acceptance against an original pinned task image.
//! Fixture paths, original references and deployed isolation settings are supplied
//! by the caller; ordinary cargo tests never start Docker or consume task files.
use super::*;
use uenv_runtime::backends::HostIsolation;
use uenv_runtime::scoring::{BackendScoringContext, run_score};

#[test]
#[ignore = "requires an original task image and a delegated Linux cgroup"]
fn original_image_installed_scorer_executes_original_verifier() {
    let fixture = std::env::var("UENV_NATIVE_SCORING_FIXTURE").expect("explicit fixture");
    let case: Value = serde_json::from_slice(&std::fs::read(fixture).unwrap()).unwrap();
    let settings: RuntimeSettings = serde_json::from_value(case["settings"].clone()).unwrap();
    let docker = settings.docker.as_ref().unwrap();
    let engine = Engine::Docker {
        executable: docker.executable.clone(),
        socket: docker.socket.clone(),
        isolation: HostIsolation {
            bubblewrap: docker.bubblewrap.clone(),
            cgroup_parent: docker.cgroup_parent.clone(),
        },
    };
    let mut linux =
        LinuxBackend::for_attempt(engine, &settings.session_directory, &case["plan"]).unwrap();
    let budget = case["timeout_ms"].as_u64().unwrap();
    linux
        .open(
            &case["plan"]["backend"],
            Some(&case["runtime"]),
            case["plan"]["internet_access"].as_bool().unwrap(),
            budget,
        )
        .unwrap();
    linux.freeze(budget).unwrap();
    let files = PathBuf::from(case["files"].as_str().unwrap());
    let shared: Rc<RefCell<dyn FileStore>> =
        Rc::new(RefCell::new(LocalFileStore::open(&files).unwrap()));
    let cancellation = RpcCancellation::default();
    let mut backend = RoleBackend {
        backend: linux,
        files_root: files.clone(),
        settings,
        bootstrap: case["bootstrap"].clone(),
        slots: BTreeMap::new(),
        cancel: cancellation.clone(),
        files: shared,
        scoring_process: None,
        scoring_session_id: 0,
        runtime: None,
        companion: None,
        companion_tools: vec![],
    };
    let started = SystemClock.monotonic_ms();
    let mut command = backend
        .backend
        .role_command(
            "scorer",
            &backend.settings.platform_rootfs,
            Path::new(string(&backend.bootstrap, "package_directory").unwrap()),
            &backend
                .settings
                .role_arguments("uenv.worker.bootstrap:create_scorer")
                .unwrap(),
            &backend.bootstrap.to_string(),
            budget,
        )
        .unwrap();
    let process = RpcProcess::spawn_with_cancellation(&mut command, cancellation.clone()).unwrap();
    let mut scorer = RpcScorerHost(process);
    let artifacts = LocalFileStore::open(&files).unwrap();
    let mut context = BackendScoringContext::new(
        &mut backend,
        &artifacts,
        &SystemClock,
        &cancellation,
        started + budget,
        &case["score_input"],
    );
    let score = run_score(
        &ContractSchema::bundled(),
        &mut scorer,
        &case["bootstrap"]["dataset_package"],
        &case["score_input"],
        &mut context,
    );
    drop(context);
    scorer.close().unwrap();
    backend.close().unwrap();
    let output = Path::new(case["output"].as_str().unwrap());
    std::fs::write(output, serde_json::to_vec_pretty(&score).unwrap()).unwrap();
    assert_eq!(score["status"], "ok", "scoring failure: {}", score["error"]);
    assert_eq!(score["reward"], 1.0);
    let evidence = score["evidence"].as_array().unwrap();
    assert_eq!(evidence.len(), 1);
    let report: Value = serde_json::from_slice(&artifacts.read(&evidence[0]).unwrap()).unwrap();
    let executed = report["commands"]
        .as_array()
        .unwrap()
        .iter()
        .any(|v| v["argv"] == json!(["bash", "/tests/test.sh"]));
    assert!(executed, "the original verifier must execute");
    assert!(!report["per_test"].as_object().unwrap().is_empty());
    assert!(
        report["per_test"]
            .as_object()
            .unwrap()
            .values()
            .all(|v| v == true)
    );
}
