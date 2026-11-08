//! Real Python role processes, HTTP model transport, Rust supervision and disk
//! trajectory. The Backend below is a test fixture, not isolation evidence.
use serde_json::Value;
use serde_json::json;
use std::cell::RefCell;
use std::collections::BTreeSet;
use std::path::Path;
use std::process::Command;
use std::rc::Rc;
use std::sync::Arc;
use uenv_common::ports::Clock;
use uenv_common::ports::FileStore;
use uenv_common::ports::SystemClock;
use uenv_common::storage::LocalFileStore;
use uenv_common::validation::seal_plan;
use uenv_contracts::ContractSchema;
use uenv_runtime::ControlError;
use uenv_runtime::Result;
use uenv_runtime::ports::Backend;
use uenv_runtime::rpc::*;
use uenv_runtime::supervisor::EpisodeSupervisor;
use uenv_worker::application::episode_service::WorkerEpisodeService;
use uenv_worker::infrastructure::repository::WorkerLedger;

struct FixtureBackend;
impl Backend for FixtureBackend {
    fn open(&mut self, backend: &Value, _: Option<&Value>, _: bool, _: u64) -> Result<Value> {
        Ok(json!({"session_id":"rpc-pipeline","backend":backend["implementation"]}))
    }
    fn freeze(&mut self, _: u64) -> Result<()> {
        Ok(())
    }
    fn scoring_sandbox(
        &mut self,
        _: &uenv_runtime::ports::ScoringSandboxRequest,
        _: u64,
    ) -> Result<Value> {
        Err(ControlError::new("UNEXPECTED_TEST_EXECUTION"))
    }
    fn close(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn python_roles_complete_scored_episode_and_seal_durable_trajectory() {
    run_episode(false, "sandbox");
}

#[test]
fn sandbox_tool_runs_in_agent_process_and_returns_same_observation() {
    run_episode(true, "sandbox");
}

#[test]
fn agent_state_tool_uses_same_controlled_file_rpc_without_a_session() {
    run_episode(true, "agent_state");
}

#[test]
fn external_service_client_uses_same_task_process_and_worker_step() {
    run_episode(true, "external_service");
}

fn run_episode(with_tools: bool, scope: &str) {
    let agent_state = scope == "agent_state";
    let root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    let workspace = tempfile::tempdir().unwrap();
    let mut plan: Value = serde_json::from_slice(
        &std::fs::read(root.join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"))
            .unwrap(),
    )
    .unwrap();
    // This direct Worker fixture bypasses Server-side schema defaulting.
    // Keep it aligned with the current PlainAgentConfig default.
    plan["agent"]["config"]["data"]["final_answer_tool"] = json!("");
    plan["agent"]["implementation"]["version"] = json!("1.0.4");
    plan["agent"]["config"]["schema_ref"] =
        json!("uenv://packages/agents/plain/1.0.4/PlainAgentConfig");
    plan["dataset_package"]["version"] = json!("1.0.8");
    plan["task"]["input"]["schema_ref"] = json!("uenv://packages/datasets/gsm8k/1.0.8/Gsm8kInput");
    plan["private_data"]["schema_ref"] =
        json!("uenv://packages/datasets/gsm8k/1.0.8/Gsm8kPrivateData");
    plan["task"]["input_digest"] = json!(uenv_contracts::digest(&plan["task"]["input"]).unwrap());
    let mut python_paths = vec![
        root.join("python/uenv_sdk/src"),
        root.join("python/uenv_worker/src"),
        root.join("tests/fixtures/hosts"),
        root.join("packages"),
    ];
    if let Some(site_packages) = std::env::var_os("UENV_INTEGRATION_SITE_PACKAGES") {
        python_paths.push(site_packages.into());
    }
    let paths = std::env::join_paths(python_paths).unwrap();
    let spawn = |role: &str| {
        let mut command = Command::new(
            std::env::var("UENV_INTEGRATION_PYTHON").unwrap_or_else(|_| "python".into()),
        );
        command
            .args([
                "-m",
                "uenv.worker.task_host",
                &format!("pipeline_components:create_{role}"),
            ])
            .env("PYTHONPATH", &paths)
            .env("UENV_TEST_COMPONENT", plan["dataset_package"].to_string())
            .env("UENV_TEST_WORKSPACE", workspace.path())
            .env(
                "UENV_TEST_BACKEND",
                plan["backend"]["implementation"].to_string(),
            );
        if agent_state || scope == "external_service" {
            command.env("UENV_TEST_AGENT_STATE", "1");
        }
        RpcProcess::spawn(&mut command).unwrap()
    };
    let agent = spawn("agent");
    let environment = agent.clone();
    let scorer = spawn("scorer");
    let model = spawn("model");
    plan["model"]["endpoint"] = model.call("fixture.endpoint", json!({}), 30000).unwrap();
    plan["limits"]["finalize_reserve_ms"] = json!(5000);
    if with_tools {
        plan["limits"]["max_generations"] = json!(2);
        plan["limits"]["max_tool_calls"] = json!(1);
        plan["tools"] = json!([{"name":"add","implementation":{"id":"tools/add","version":"1.0.0","digest":format!("sha256:{}","a".repeat(64))},
            "config":{"schema_ref":"uenv://schemas/vnext/EmptyConfig","data":{}},"execution_scope":scope,"required_capabilities":[]}]);
    }
    plan["deadline_at_ms"] = json!(SystemClock.unix_time_ms() + 60000);
    plan = seal_plan(&plan).unwrap();
    let mut schema = ContractSchema::bundled();
    for entry in
        std::fs::read_dir(root.join("tests/fixtures/contracts/packages/gsm8k-current/schemas"))
            .unwrap()
    {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(entry.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    schema
        .register_extension(
            serde_json::from_slice(&std::fs::read(
                root.join("tests/fixtures/contracts/packages/plain_agent/schemas/PlainAgentConfig.schema.json"),
            ).unwrap()).unwrap(),
        )
        .unwrap();
    let mut dispatch = json!({"plan":plan,"lease":{"lease_id":"test","epoch":1,"expires_at_ms":plan["deadline_at_ms"],"worker_id":"w1"},
        "remaining_timeout_ms":60000,"consumed_usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});

    dispatch["lease"] = uenv_server::application::lease::issue(
        "worker-test",
        1,
        plan["deadline_at_ms"].as_u64().unwrap(),
    )
    .unwrap();
    let store_path = workspace.path().join("files");
    let shared: Rc<RefCell<dyn FileStore>> =
        Rc::new(RefCell::new(LocalFileStore::open(&store_path).unwrap()));
    let files = LocalFileStore::open(&store_path).unwrap();
    shared
        .borrow_mut()
        .put_bytes(b"foreign", "text/plain")
        .unwrap();
    let readable_artifacts = Rc::new(RefCell::new(Default::default()));

    let mut tools = RpcToolHost::with_artifact_access(agent.clone(), readable_artifacts.clone());
    // These trusted fixture subprocesses use the host network. Advertise that
    // capability explicitly, matching the current package's locked network
    // requirement; this remains an RPC test, not network-isolation evidence.
    let capabilities = BTreeSet::from(["internet_access.v1".to_owned()]);
    let mut registration = json!({"worker_id":"worker-test","endpoint":"http://127.0.0.1:1","capacity":1,"capabilities":capabilities,"datasets":[plan["resolved_dataset"]],"components":[plan["dataset_package"],plan["agent"]["implementation"],plan["backend"]["implementation"]],"resource_capacity":plan["backend"]["resources"]});
    for tool in plan["tools"].as_array().unwrap() {
        registration["components"]
            .as_array_mut()
            .unwrap()
            .push(tool["implementation"].clone());
    }
    let worker = WorkerEpisodeService::new(
        Arc::new(schema.clone()),
        registration,
        1,
        WorkerLedger::open(&workspace.path().join("worker.db")).unwrap(),
        store_path.clone(),
    )
    .unwrap();
    let result = worker
        .execute(
            &dispatch,
            &schema,
            |files| {
                EpisodeSupervisor::new(&schema, &SystemClock, capabilities.clone())
                    .with_spool(&uenv_worker::application::recovery::spool_directory(
                        &store_path,
                    )?)
                    .execute(
                        &dispatch,
                        &mut RpcAgentHost {
                            process: agent,
                            files: shared.clone(),
                            readable_artifacts: readable_artifacts.clone(),
                        },
                        &mut RpcEnvironmentHost {
                            readable_artifacts: readable_artifacts.clone(),
                            process: environment,
                            files: shared,
                        },
                        Some(&mut RpcScorerHost(scorer)),
                        &mut FixtureBackend,
                        &mut tools,
                        &mut RpcModelProvider(model.clone()),
                        files,
                    )
            },
            |_| Ok(()),
        )
        .unwrap()
        .unwrap();
    assert!(
        worker
            .execute(
                &dispatch,
                &schema,
                |_| panic!("duplicate dispatch executed"),
                |_| panic!("duplicate dispatch recovered")
            )
            .unwrap()
            .is_none()
    );
    let reports = worker.pending_reports().unwrap();
    assert_eq!(reports.len(), 1);
    worker.acknowledge(&reports[0]).unwrap();
    assert!(worker.pending_reports().unwrap().is_empty());
    model.close();
    assert_eq!(result["execution_status"], "completed", "{result}");
    assert_eq!(result["cleanup_status"], "completed", "{result}");
    assert_eq!(result["score"]["reward"], 1.0, "{result}");
    assert_eq!(
        result["usage"]["generation_count"],
        if with_tools { 2 } else { 1 }
    );
    assert_eq!(
        result["usage"]["tool_call_count"],
        if with_tools { 1 } else { 0 }
    );
    if with_tools && scope == "sandbox" {
        assert_eq!(
            std::fs::read(workspace.path().join("sum.txt")).unwrap(),
            b"5"
        );
    }
    schema.validate("EpisodeResult", &result).unwrap();
    drop(files);
    let files = LocalFileStore::open(&store_path).unwrap();

    let manifest: Value =
        serde_json::from_slice(&files.read(&result["trajectory_ref"]).unwrap()).unwrap();
    assert_eq!(manifest["trajectory_status"], "final_complete");
    for segment in manifest["event_segments"].as_array().unwrap() {
        let bytes = files.read(segment).unwrap();
        assert!(!String::from_utf8_lossy(&bytes).contains("private_data"));
        for line in bytes.split(|b| *b == b'\n').filter(|b| !b.is_empty()) {
            let event = serde_json::from_slice(line).unwrap();
            assert!(
                schema.validate("TrajectoryEvent", &event).is_ok(),
                "invalid event: {event}"
            );
        }
    }
}
