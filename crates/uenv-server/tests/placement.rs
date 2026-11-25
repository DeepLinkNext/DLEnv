use serde_json::Value;
use serde_json::json;
use std::path::Path;
use uenv_contracts::ContractSchema;

use uenv_server::domain::ports::EpisodeRepository as _;
use uenv_server::domain::run_management::RunManagementRepository as _;
use uenv_server::infrastructure::sqlite_repository::SqliteEpisodeRepository as EpisodeRepository;

fn schema() -> ContractSchema {
    let mut schema = ContractSchema::bundled();
    let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/contracts/packages/gsm8k/schemas");
    for file in std::fs::read_dir(dir).unwrap() {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(file.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    schema
}
fn fixture(name: &str) -> Value {
    serde_json::from_slice(
        &std::fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join(format!(
            "../../tests/fixtures/contracts/episodes/gsm8k/{name}.json"
        )))
        .unwrap(),
    )
    .unwrap()
}

use uenv_server::domain::placement_policy::Candidate;
use uenv_server::domain::placement_policy::PlacementStrategy as Strategy;
use uenv_server::domain::placement_policy::rank_candidates;
use uenv_server::domain::resource_fit;
fn resources(cpu: f64, memory: u64) -> Value {
    json!({"cpu_cores":cpu,"memory_bytes":memory,"disk_bytes":10000000000u64,"process_limit":1024})
}
fn enqueue(repo: &mut EpisodeRepository, n: usize) -> Vec<Value> {
    let mut batch = fixture("batch_request");
    batch["episodes"] = json!(
        (0..n)
            .map(|i| {
                let mut e = batch["episodes"][0].clone();
                e["episode_id"] = json!(format!("e-{i}"));
                e["request_id"] = json!(format!("r-{i}"));
                e["sample_index"] = json!(i);
                e
            })
            .collect::<Vec<_>>()
    );
    let plans = batch["episodes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| {
            let mut p = fixture("execution_plan");
            p["episode_id"] = e["episode_id"].clone();
            p["backend"]["resources"] = resources(1.0, 12);
            p.as_object_mut().unwrap().remove("plan_digest");
            p["plan_digest"] = json!(uenv_contracts::digest(&p).unwrap());
            p
        })
        .collect::<Vec<_>>();
    repo.submit(&batch, &schema(), &|e, _| {
        Ok(plans
            .iter()
            .find(|p| p["episode_id"] == e["episode_id"])
            .unwrap()
            .clone())
    })
    .unwrap();
    plans
}
fn worker(plan: &Value, id: &str, capacity: u64) -> Value {
    let mut capabilities = plan["required_capabilities"].as_array().unwrap().clone();
    capabilities.push(json!("resource_admission.v1"));
    json!({"instance_id":format!("{id}-boot"),"preparation_slots":2,"worker_id":id,"endpoint":"http://127.0.0.1:19100","capacity":capacity,"capabilities":capabilities,"datasets":[],"components":[plan["backend"]["implementation"]],"resource_capacity":resources(16.0,16)})
}
fn hb(id: &str, slots: u64) -> Value {
    json!({"worker_id":id,"timestamp_ms":0,"available_slots":slots,"preparation_ready":true,"active_leases":[],"draining":false})
}
// Existing placement cases start from verified warm resources. Exercise the
// same assignment/report interface as Worker instead of heartbeat cache hints.
fn complete_preparations(repo: &mut EpisodeRepository, now: u64) {
    repo.prepare_waiting(now).unwrap();
    for worker in repo.workers().unwrap() {
        let id = worker["registration"]["worker_id"].as_str().unwrap();
        for (mut report, cancel) in repo.preparation_commands(id).unwrap() {
            if cancel {
                continue;
            }
            report.as_object_mut().unwrap().remove("selection");
            report.as_object_mut().unwrap().remove("deadline_at_ms");
            report["state"] = json!("ready");
            schema().validate("PreparationReport", &report).unwrap();
            repo.report_preparation(id, &report, now).unwrap();
        }
    }
}
fn register(repo: &mut EpisodeRepository, plan: &Value, id: &str, capacity: u64, now: u64) {
    repo.register_worker(&worker(plan, id, capacity)).unwrap();
    repo.heartbeat_worker(&hb(id, capacity), now).unwrap();
    complete_preparations(repo, now);
}
fn reserve(repo: &mut EpisodeRepository, id: &str, now: u64) -> Option<Value> {
    repo.reserve(id, Strategy::LeastLoaded, 1, now, 1000)
        .unwrap()
}

#[test]
fn model_credentials_limit_worker_preparation_and_dispatch() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo =
        EpisodeRepository::open(&tmp.path().join("credential-placement.db"), 10).unwrap();
    let batch = fixture("batch_request");
    let registration = json!({
        "run_id": batch["run_spec"]["run_id"],
        "name": "Scoped model",
        "purpose": batch["run_spec"]["purpose"],
        "dataset_package": batch["run_spec"]["dataset_package"],
        "datasets": [batch["episodes"][0]["task"]["dataset"]],
        "planned_episodes": 1,
        "model_credential_worker_ids": ["zz-with-credential"],
    });
    schema()
        .validate("ManagedRunRegistration", &registration)
        .unwrap();
    let now = 100;
    repo.register_managed("run", &registration, now).unwrap();
    let plans = enqueue(&mut repo, 1);
    let without = worker(&plans[0], "aa-without-credential", 100);
    let with = worker(&plans[0], "zz-with-credential", 2);
    repo.register_worker(&without).unwrap();
    repo.register_worker(&with).unwrap();
    repo.heartbeat_worker(&hb("aa-without-credential", 100), now)
        .unwrap();
    repo.heartbeat_worker(&hb("zz-with-credential", 2), now)
        .unwrap();

    repo.prepare_waiting(now).unwrap();
    assert!(
        repo.preparation_commands("aa-without-credential")
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        repo.preparation_commands("zz-with-credential")
            .unwrap()
            .len(),
        1
    );
    assert_eq!(
        repo.dispatch("e-0", &without, 1, now, 1000)
            .unwrap_err()
            .code,
        "WORKER_MODEL_CREDENTIAL_UNAVAILABLE"
    );
    complete_preparations(&mut repo, now);
    let dispatch = reserve(&mut repo, "e-0", now).unwrap();
    assert_eq!(dispatch["lease"]["worker_id"], "zz-with-credential");
}

fn pass_shadow_gate(path: &Path) {
    let db = rusqlite::Connection::open(path).unwrap();
    for index in 0..100 {
        db.execute("INSERT INTO placement_shadow_observations(episode_id,attempt_id,worker_id,profile_key,static_fit,estimate_fit,selected,static_resources,estimate_resources,actual_memory_peak_bytes,actual_disposition,scheduling_us,created_at_ms) VALUES(?,1,?,'profile',1,1,1,'{}','{\"memory_bytes\":200}',100,'trusted',100,?)", rusqlite::params![format!("gate-{index}"),format!("gate-worker-{index}"),index]).unwrap();
    }
}

#[test]
fn instance_plan_reserves_without_dataset_or_backend() {
    // Regression: instance-interaction plans have no resolved_dataset,
    // dataset_package, agent or backend, and their reservation resources
    // live in scheduling_resources. Placement used to reject (or error on)
    // every worker for such plans, which also wedged the scheduling tick.
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("instance.db"), 10).unwrap();
    let run_id = "instance-run";
    let episode_id = "instance-episode";
    let instance = json!({
        "image": "img:1", "cluster_name": "dbox", "ttl_seconds": 600,
        "user": "alice", "project": "p", "credential_ref": "c",
        "network_policy": "restricted", "session_timeout_ms": 600000,
        "resources": {"cpu_cores": 1, "memory_bytes": 1073741824, "process_limit": 64, "disk_bytes": 1073741824}
    });
    let batch = json!({
        "run_spec": {
            "schema_version": "vnext.3", "run_id": run_id,
            "purpose": "trajectory_collection", "execution_kind": "instance_interaction",
            "instance": instance,
            "limits": {"total_timeout_ms": 600000, "finalize_reserve_ms": 30000},
            "retry": {"max_attempts": 1, "initial_backoff_ms": 500, "max_backoff_ms": 5000},
            "trajectory_retention_days": 7
        },
        "batch_id": "instance-batch",
        "episodes": [{
            "request_id": "instance-request", "episode_id": episode_id,
            "batch_id": "instance-batch", "sample_index": 0, "seed": 0
        }]
    });
    // The plan shape PlanResolver seals for instance_interaction runs.
    let mut plan = json!({
        "episode_id": episode_id, "run_id": run_id,
        "purpose": "trajectory_collection", "execution_kind": "instance_interaction",
        "seed": 0, "instance": batch["run_spec"]["instance"],
        "limits": batch["run_spec"]["limits"], "tools": [],
        "required_capabilities": ["local_instance.v1"], "internet_access": false,
        "attempt_id": 1, "deadline_at_ms": 1_600_000,
        "scheduling_resources": batch["run_spec"]["instance"]["resources"]
    });
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    let plan_for_resolve = plan.clone();
    repo.submit(&batch, &schema(), &|_, _| Ok(plan_for_resolve.clone()))
        .unwrap();
    // A worker without the local-instance capability must not be selected,
    // even though instance plans need no datasets or components.
    let plain = json!({
        "worker_id": "w0", "endpoint": "http://127.0.0.1:19101", "capacity": 1,
        "capabilities": ["exec.v1"], "datasets": [], "components": [],
        "resource_capacity": resources(16.0, 17179869184u64)
    });
    repo.register_worker(&plain).unwrap();
    repo.heartbeat_worker(&hb("w0", 1), 1_000_000).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, false, true, 0.15, 1, 1_000_000, 1000)
        .unwrap();
    assert!(repo.assigned("w0").unwrap().is_empty());
    // A local-instance-capable worker with no datasets and no components is eligible.
    let worker = json!({
        "worker_id": "w1", "endpoint": "http://127.0.0.1:19100", "capacity": 1,
        "capabilities": ["exec.v1", "local_instance.v1", "checkpoint.v2"], "datasets": [], "components": [],
        "resource_capacity": resources(16.0, 17179869184u64)
    });
    repo.register_worker(&worker).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), 1_000_000).unwrap();
    // Static mode keeps capacity slots; shadow may still observe instance keys.
    repo.reserve_waiting(Strategy::LeastLoaded, false, true, 0.15, 1, 1_000_000, 1000)
        .unwrap();
    let assigned = repo.assigned("w1").unwrap();
    assert_eq!(assigned.len(), 1);
    assert_eq!(assigned[0].0["plan"]["episode_id"], episode_id);
    assert_eq!(
        repo.pause_episode(
            &json!({"request_id":"instance-pause","episode_id":episode_id}),
            1_000_000
        )
        .unwrap_err()
        .code,
        "CHECKPOINT_EXECUTION_UNSUPPORTED"
    );
    assert_eq!(repo.assigned("w1").unwrap(), assigned);
    assert_eq!(repo.statuses(run_id).unwrap()[0].1, "dispatched");
    // A database upgraded from the old episode-only pause implementation may
    // already contain this state; repeated pause must still reject it.
    rusqlite::Connection::open(tmp.path().join("instance.db"))
        .unwrap()
        .execute(
            "UPDATE episodes SET state='pause_requested' WHERE episode_id=?",
            [episode_id],
        )
        .unwrap();
    assert_eq!(
        repo.pause_episode(
            &json!({"request_id":"instance-pause-again","episode_id":episode_id}),
            1_000_000
        )
        .unwrap_err()
        .code,
        "CHECKPOINT_EXECUTION_UNSUPPORTED"
    );
    // A later tick must keep succeeding instead of wedging on the instance.
    repo.reserve_waiting(Strategy::LeastLoaded, false, true, 0.15, 1, 1_000_001, 1000)
        .unwrap();
}

#[test]
fn dispatch_budget_is_bounded_when_submission_follows_the_scheduling_timestamp() {
    // ControlPlane captures a tick time before locking the repository. A new
    // submission may commit in between and must still produce a valid dispatch.
    for elapsed in [-13_i64, 125] {
        for batched in [false, true] {
            let tmp = tempfile::tempdir().unwrap();
            let mut repo = EpisodeRepository::open(&tmp.path().join("budget.db"), 10).unwrap();
            let plans = enqueue(&mut repo, 1);
            let total = plans[0]["limits"]["total_timeout_ms"].as_u64().unwrap();
            let accepted = plans[0]["deadline_at_ms"].as_u64().unwrap() - total;
            let now = accepted.checked_add_signed(elapsed).unwrap();
            register(&mut repo, &plans[0], "w1", 1, now);
            let dispatch = if batched {
                repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
                    .unwrap();
                repo.assigned("w1").unwrap()[0].0.clone()
            } else {
                reserve(&mut repo, "e-0", now).unwrap()
            };
            assert_eq!(
                dispatch["remaining_timeout_ms"],
                total - elapsed.max(0) as u64
            );
            assert_eq!(
                dispatch["plan"]["deadline_at_ms"],
                plans[0]["deadline_at_ms"]
            );
            // Check the consumer's actual contract, not just the producer value.
            uenv_common::lease::verify("w1", &dispatch, 1, now).unwrap();
        }
    }
}

#[test]
fn scheduling_pass_skips_incompatible_head_and_preserves_resource_reservations() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("batch.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 3);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    let db = rusqlite::Connection::open(&path).unwrap();
    let mut unsupported = plans[0].clone();
    unsupported["required_capabilities"] = json!(["unsupported-capability"]);
    db.execute(
        "UPDATE episodes SET plan=? WHERE episode_id='e-0'",
        [unsupported.to_string()],
    )
    .unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
        .unwrap();
    // The supported task behind an incompatible head runs. The third does not
    // fit remaining memory, despite the Worker advertising four slots.
    let commands = repo.assigned("w1").unwrap();
    assert_eq!(commands.len(), 1);
    assert_eq!(commands[0].0["plan"]["episode_id"], "e-1");
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
}

#[test]
fn dynamic_estimate_is_reserved_without_changing_worker_execution_limit() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("estimate.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let mut plan = plans[0].clone();
    plan["scheduling_resources"] = resources(1.0, 1_500_000_000);
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&plan).unwrap(),
                plan["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    pass_shadow_gate(&path);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "w1", 1);
    w["resource_capacity"] = resources(4.0, 2_000_000_000);
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), now).unwrap();
    complete_preparations(&mut repo, now);

    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    let dispatch = repo.assigned("w1").unwrap().remove(0).0;
    assert_eq!(
        dispatch["scheduling_estimate"]["resources"]["memory_bytes"],
        1_500_000_000u64
    );
    assert_eq!(dispatch["scheduling_estimate"]["source"], "request_spec");
    assert_eq!(dispatch["plan"]["backend"]["resources"]["memory_bytes"], 12);
    assert_eq!(dispatch["scheduling_estimate"]["profile_version"], 0);
    schema().validate("DispatchRequest", &dispatch).unwrap();
}

#[test]
fn estimate_mode_ignores_slot_capacity_and_packs_by_resources() {
    // capacity=1 would block the second episode in static mode; with estimates
    // enabled the Worker must accept both when resource_capacity fits.
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("estimate-no-slot.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    pass_shadow_gate(&path);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "w1", 1);
    // Disk must fit two plan allocations; slot capacity stays at 1 on purpose.
    w["resource_capacity"] = json!({
        "cpu_cores": 4.0,
        "memory_bytes": 4_000_000_000u64,
        "disk_bytes": 100_000_000_000u64,
        "process_limit": 4096
    });
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.0, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 2);
    assert!(
        repo.assigned("w1")
            .unwrap()
            .iter()
            .all(|d| d.0["admission_mode"] == "resources")
    );
}

#[test]
fn estimate_mode_keeps_slots_for_workers_without_resource_admission_capability() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("legacy-slots.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "legacy", 1);
    w["capabilities"] = plans[0]["required_capabilities"].clone();
    w["resource_capacity"] = json!({"cpu_cores":16,"memory_bytes":100,"disk_bytes":100000000000u64,"process_limit":4096});
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("legacy", 1), now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, true, false, 0.0, 1, now, 1000)
        .unwrap();
    let assigned = repo.assigned("legacy").unwrap();
    assert_eq!(assigned.len(), 1);
    assert!(assigned[0].0.get("admission_mode").is_none());
}

#[test]
fn headroom_charges_unobserved_reservations_across_ticks_and_repository_reopen() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("headroom.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "w1", 1);
    w["resource_capacity"] = json!({"cpu_cores":16,"memory_bytes":100,"disk_bytes":100000000000u64,"process_limit":4096});
    repo.register_worker(&w).unwrap();
    let mut heartbeat = hb("w1", 1);
    heartbeat["available_resources"] = json!({"memory_bytes":20});
    repo.heartbeat_worker(&heartbeat, now).unwrap();
    complete_preparations(&mut repo, now);
    // Each task needs 12; the same free 20 must not admit both in one tick.
    repo.reserve_waiting(Strategy::LeastLoaded, true, false, 0.0, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, true, false, 0.0, 1, now + 1, 1000)
        .unwrap();
    let first = repo.assigned("w1").unwrap();
    assert_eq!(first.len(), 1);
    // A fresh heartbeat still missing the lease must not reset pending debt.
    repo.heartbeat_worker(&heartbeat, now + 2).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, true, false, 0.0, 1, now + 2, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
    // Once measured active, that reservation is already represented in the
    // new free-space sample and is credited exactly once.
    heartbeat["active_leases"] = json!([first[0].0["lease"]["lease_id"]]);
    heartbeat["available_slots"] = json!(0);
    heartbeat["timestamp_ms"] = json!(1);
    repo.heartbeat_worker(&heartbeat, now + 3).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, true, false, 0.0, 1, now + 3, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 2);
}

#[test]
fn static_mode_still_enforces_slot_capacity() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("static-slot.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "w1", 1);
    w["resource_capacity"] = json!({
        "cpu_cores": 4.0,
        "memory_bytes": 4_000_000_000u64,
        "disk_bytes": 100_000_000_000u64,
        "process_limit": 4096
    });
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
}

#[test]
fn exploration_reserve_taxes_cold_but_not_request_spec() {
    // Worker memory=2000; each cold platform_default estimate is 1000. With
    // 15% exploration tax the packing window is 1700, so only one cold task
    // fits. The same physical free headroom admits two explicit request_spec
    // reservations because they do not pay the tax.
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("exploration-tax.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let db = rusqlite::Connection::open(&path).unwrap();
    for plan in &plans {
        let mut updated = plan.clone();
        updated["backend"]["resources"] = resources(1.0, 1_000_000_000);
        updated.as_object_mut().unwrap().remove("plan_digest");
        updated["plan_digest"] = json!(uenv_contracts::digest(&updated).unwrap());
        db.execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&updated).unwrap(),
                updated["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    }
    let mut w = worker(&plans[0], "w1", 4);
    w["resource_capacity"] = json!({
        "cpu_cores": 4.0,
        "memory_bytes": 2_000_000_000u64,
        "disk_bytes": 100_000_000_000u64,
        "process_limit": 4096
    });
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 4), now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
    assert_eq!(
        repo.assigned("w1").unwrap()[0].0["scheduling_estimate"]["source"],
        "platform_default"
    );

    let tmp2 = tempfile::tempdir().unwrap();
    let path2 = tmp2.path().join("request-spec-full.db");
    let mut repo2 = EpisodeRepository::open(&path2, 10).unwrap();
    let plans2 = enqueue(&mut repo2, 2);
    let now2 = plans2[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let db2 = rusqlite::Connection::open(&path2).unwrap();
    for plan in &plans2 {
        let mut updated = plan.clone();
        updated["backend"]["resources"] = resources(1.0, 1_000_000_000);
        updated["scheduling_resources"] = resources(1.0, 1_000_000_000);
        updated.as_object_mut().unwrap().remove("plan_digest");
        updated["plan_digest"] = json!(uenv_contracts::digest(&updated).unwrap());
        db2.execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&updated).unwrap(),
                updated["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    }
    let mut w2 = worker(&plans2[0], "w1", 4);
    w2["resource_capacity"] = json!({
        "cpu_cores": 4.0,
        "memory_bytes": 2_000_000_000u64,
        "disk_bytes": 100_000_000_000u64,
        "process_limit": 4096
    });
    repo2.register_worker(&w2).unwrap();
    repo2.heartbeat_worker(&hb("w1", 4), now2).unwrap();
    complete_preparations(&mut repo2, now2);
    repo2
        .reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now2, 1000)
        .unwrap();
    assert_eq!(repo2.assigned("w1").unwrap().len(), 2);
    assert_eq!(
        repo2.assigned("w1").unwrap()[0].0["scheduling_estimate"]["source"],
        "request_spec"
    );
}

#[test]
fn instance_estimate_uses_shared_image_profile() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("instance-profile.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let run_id = "instance-profile-run";
    let episode_id = "instance-profile-episode";
    let instance = json!({
        "image": "registry.example/img:1",
        "extra_params": {"official_image": "swebench/sweb.eval.x86_64.x:latest"},
        "cluster_name": "dbox", "ttl_seconds": 600,
        "user": "alice", "project": "p", "credential_ref": "c",
        "network_policy": "restricted", "session_timeout_ms": 600000,
        "resources": {"cpu_cores": 1, "memory_bytes": 2_000_000_000u64, "process_limit": 64, "disk_bytes": 1073741824u64}
    });
    let batch = json!({
        "run_spec": {
            "schema_version": "vnext.3", "run_id": run_id,
            "purpose": "trajectory_collection", "execution_kind": "instance_interaction",
            "instance": instance,
            "limits": {"total_timeout_ms": 600000, "finalize_reserve_ms": 30000},
            "retry": {"max_attempts": 1, "initial_backoff_ms": 500, "max_backoff_ms": 5000},
            "trajectory_retention_days": 7
        },
        "batch_id": "instance-profile-batch",
        "episodes": [{
            "request_id": "instance-profile-request", "episode_id": episode_id,
            "batch_id": "instance-profile-batch", "sample_index": 0, "seed": 0
        }]
    });
    let mut plan = json!({
        "episode_id": episode_id, "run_id": run_id,
        "purpose": "trajectory_collection", "execution_kind": "instance_interaction",
        "seed": 0, "instance": batch["run_spec"]["instance"],
        "limits": batch["run_spec"]["limits"], "tools": [],
        "required_capabilities": ["local_instance.v1"], "internet_access": false,
        "attempt_id": 1, "deadline_at_ms": 1_600_000,
        "scheduling_resources": batch["run_spec"]["instance"]["resources"]
    });
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    let plan_for_resolve = plan.clone();
    repo.submit(&batch, &schema(), &|_, _| Ok(plan_for_resolve.clone()))
        .unwrap();
    let key = uenv_server::domain::resource_estimate::instance_image_profile_key(&plan).unwrap();
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,observed_peak_memory_bytes) VALUES(?,3,1073741824,0,2,1,800000000)",
            [&key],
        )
        .unwrap();
    let db = rusqlite::Connection::open(&path).unwrap();
    for index in 0..3 {
        db.execute("INSERT INTO resource_samples(profile_key,episode_id,attempt_id,memory_peak_bytes,memory_trusted,duration_ms,created_at_ms,memory_evidence_version) VALUES(?,?,1,800000000,1,100,1000000,1)",rusqlite::params![key,format!("instance-sample-{index}")]).unwrap();
    }
    let worker = json!({
        "worker_id": "w1", "endpoint": "http://127.0.0.1:19100", "capacity": 1,
        "capabilities": ["exec.v1", "local_instance.v1"], "datasets": [], "components": [],
        "resource_capacity": resources(16.0, 17179869184u64)
    });
    repo.register_worker(&worker).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), 1_000_000).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, 1_000_000, 1000)
        .unwrap();
    let dispatch = repo.assigned("w1").unwrap().remove(0).0;
    assert_eq!(
        dispatch["scheduling_estimate"]["source"],
        "online_profile_provisional"
    );
    assert_eq!(
        dispatch["scheduling_estimate"]["resources"]["memory_bytes"],
        1_000_000_000u64
    );
}

#[test]
fn dynamic_placement_reselects_worker_using_available_memory_clamp() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("available-clamp.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let mut plan = plans[0].clone();
    plan["scheduling_resources"] = resources(1.0, 1_500_000_000);
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&plan).unwrap(),
                plan["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    pass_shadow_gate(&path);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    for (id, memory) in [("w1", 4_000_000_000u64), ("w2", 2_000_000_000u64)] {
        let mut registration = worker(&plans[0], id, 1);
        registration["resource_capacity"] = resources(4.0, memory);
        repo.register_worker(&registration).unwrap();
        let mut heartbeat = hb(id, 1);
        heartbeat["available_resources"] =
            json!({"memory_bytes": if id == "w1" { 1_000_000_000u64 } else { memory }});
        schema().validate("Heartbeat", &heartbeat).unwrap();
        repo.heartbeat_worker(&heartbeat, now).unwrap();
        let selection = uenv_common::preparation::selection(&plan).unwrap().unwrap();
        let key = uenv_common::preparation::key(&selection).unwrap();
        let request = json!({"preparation_id":key,"worker_id":id,"worker_instance":format!("{id}-boot"),"generation":1,"selection":selection,"deadline_at_ms":plan["deadline_at_ms"]});
        rusqlite::Connection::open(&path)
            .unwrap()
            .execute(
                "INSERT INTO preparations VALUES(?,?,?,?,?,'ready',NULL,?)",
                rusqlite::params![key, id, format!("{id}-boot"), 1, request.to_string(), now],
            )
            .unwrap();
    }
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    let assigned = repo.assigned("w1").unwrap();
    assert!(assigned.is_empty());
    let assigned = repo.assigned("w2").unwrap();
    assert_eq!(assigned.len(), 1);
    assert_eq!(
        assigned[0].0["scheduling_estimate"]["resources"]["memory_bytes"],
        1_500_000_000u64
    );
    let db = rusqlite::Connection::open(&path).unwrap();
    let observations: Vec<(String, bool, bool, Option<String>, bool)> = db
        .prepare(
            "SELECT worker_id,static_fit,estimate_fit,estimate_rejection,clamp_only FROM placement_shadow_observations \
             WHERE worker_id IN ('w1','w2') ORDER BY worker_id",
        )
        .unwrap()
        .query_map([], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?))
        })
        .unwrap()
        .collect::<std::result::Result<_, _>>()
        .unwrap();
    assert_eq!(
        observations,
        vec![
            ("w1".into(), true, false, Some("memory_bytes".into()), true),
            ("w2".into(), true, true, None, false)
        ]
    );
}

#[test]
fn shadow_degradation_does_not_block_estimate_reservation() {
    // The shadow gate is a monitoring projection only: degraded shadow
    // evidence must not close dynamic placement. The operator kill switch
    // (resource_estimate=false) is the only manual off-ramp.
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("closed-shadow-gate.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let mut plan = plans[0].clone();
    plan["scheduling_resources"] = resources(1.0, 1_500_000_000);
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&plan).unwrap(),
                plan["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    pass_shadow_gate(&path);
    let db = rusqlite::Connection::open(&path).unwrap();
    for index in 0..6 {
        db.execute("INSERT INTO placement_shadow_observations(episode_id,attempt_id,worker_id,profile_key,static_fit,estimate_fit,selected,static_resources,estimate_resources,scheduling_us,created_at_ms) VALUES(?,1,?,'profile',1,0,0,'{}','{\"memory_bytes\":200}',100,?)", rusqlite::params![format!("false-{index}"),format!("false-worker-{index}"),200 + index]).unwrap();
    }
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut registration = worker(&plans[0], "w1", 1);
    registration["resource_capacity"] = resources(4.0, 4_000_000_000);
    repo.register_worker(&registration).unwrap();
    let mut heartbeat = hb("w1", 1);
    heartbeat["available_resources"] = json!({"memory_bytes":100});
    repo.heartbeat_worker(&heartbeat, now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    // With estimates on, the 1.5 GB request estimate does not fit the
    // worker's 100-byte available memory, so the episode stays queued:
    // degraded shadow evidence no longer forces a static fallback dispatch.
    assert!(repo.assigned("w1").unwrap().is_empty());
    // The kill switch still forces a static reservation.
    let tmp2 = tempfile::tempdir().unwrap();
    let path2 = tmp2.path().join("kill-switch.db");
    let mut repo2 = EpisodeRepository::open(&path2, 10).unwrap();
    let plans2 = enqueue(&mut repo2, 1);
    let now2 = plans2[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo2, &plans2[0], "w1", 1, now2);
    repo2
        .reserve_waiting(Strategy::LeastLoaded, false, true, 0.15, 1, now2, 1000)
        .unwrap();
    let dispatch2 = repo2.assigned("w1").unwrap().remove(0).0;
    assert_eq!(
        dispatch2["scheduling_estimate"]["source"],
        "execution_resources"
    );
}

#[test]
fn legacy_profile_without_current_evidence_falls_back_to_budget() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("online-profile.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let key = uenv_server::domain::resource_estimate::profile_key(&plans[0]).unwrap();
    rusqlite::Connection::open(&path).unwrap().execute(
        "INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,memory_learned) VALUES(?,10,2147483648,2147483648,4,1,1)",
        [key],
    ).unwrap();
    let mut w = worker(&plans[0], "w1", 1);
    w["resource_capacity"] = resources(4.0, 3_000_000_000);
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), now).unwrap();
    complete_preparations(&mut repo, now);
    pass_shadow_gate(&path);

    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    let dispatch = repo.assigned("w1").unwrap().remove(0).0;
    assert_eq!(
        dispatch["scheduling_estimate"]["source"],
        "online_profile_provisional"
    );
    assert_eq!(
        dispatch["scheduling_estimate"]["resources"]["memory_bytes"],
        12u64
    );
    assert_eq!(dispatch["scheduling_estimate"]["profile_version"], 4);
    assert_eq!(dispatch["plan"]["backend"]["resources"]["memory_bytes"], 12);
}

// A legacy 1-GiB profile seed must not reserve twice a 512-MiB hard
// limit when no observation or declared prior supports that larger budget.
// Exercise the real transactional placement path, including the 33rd task.
fn bounded_profile_dispatch_count(lower: u64, peak: u64, frozen: bool, prior: bool) -> usize {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("bounded-profile.db");
    let mut repo = EpisodeRepository::open(&path, 64).unwrap();
    let mut plans = enqueue(&mut repo, 33);
    let db = rusqlite::Connection::open(&path).unwrap();
    for plan in &mut plans {
        plan["backend"]["resources"] = json!({"cpu_cores":0.125,"memory_bytes":536870912u64,"disk_bytes":536870912u64,"process_limit":32});
        if prior {
            plan["scheduling_prior"] = plan["backend"]["resources"].clone();
            plan["scheduling_prior"]["memory_bytes"] = json!(1073741824u64);
        }
        plan.as_object_mut().unwrap().remove("plan_digest");
        plan["plan_digest"] = json!(uenv_contracts::digest(plan).unwrap());
        db.execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![plan.to_string(), plan["episode_id"].as_str().unwrap()],
        )
        .unwrap();
    }
    let key = uenv_server::domain::resource_estimate::profile_key(&plans[0]).unwrap();
    db.execute("INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,failure_lower_bound_memory_bytes,observed_peak_memory_bytes,frozen) VALUES(?,32,1073741824,?,33,1,?,?,?)", rusqlite::params![key,peak,lower,peak,frozen]).unwrap();
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut registration = worker(&plans[0], "w1", 33);
    registration["resource_capacity"] = json!({"cpu_cores":4,"memory_bytes":17179869184u64,"disk_bytes":17179869184u64,"process_limit":1024});
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w1", 33), now).unwrap();
    complete_preparations(&mut repo, now);
    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    let assigned = repo.assigned("w1").unwrap();
    for (dispatch, _, _) in &assigned {
        assert_eq!(
            dispatch["plan"]["backend"]["resources"],
            plans[0]["backend"]["resources"]
        );
    }
    // A projection must not rewrite historical profile evidence.
    let retained: u64 = db
        .query_row(
            "SELECT effective_memory_bytes FROM online_profiles WHERE profile_key=?",
            [key],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(retained, 1073741824);
    assigned.len()
}

#[test]
fn legacy_profile_seed_respects_acknowledged_budget_without_overbooking() {
    assert_eq!(
        bounded_profile_dispatch_count(0, 65_000_000, false, false),
        27
    );
}

#[test]
fn profile_budget_projection_preserves_risk_freeze_and_explicit_prior() {
    assert_eq!(
        bounded_profile_dispatch_count(1073741824, 65_000_000, false, false),
        13
    );
    assert_eq!(
        bounded_profile_dispatch_count(0, 1073741824, false, false),
        13
    );
    assert_eq!(
        bounded_profile_dispatch_count(0, 65_000_000, true, false),
        13
    );
    assert_eq!(
        bounded_profile_dispatch_count(0, 65_000_000, false, true),
        13
    );
}

#[test]
fn provisional_profile_reserves_from_observed_peak_before_trust_threshold() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("provisional-profile.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    // Give the Plan a realistic acknowledged budget (its execution
    // resources); the profile key covers backend resources, so recompute it
    // for the modified Plan.
    let mut plan = plans[0].clone();
    plan["backend"]["resources"] = resources(1.0, 2_000_000_000);
    plan.as_object_mut().unwrap().remove("plan_digest");
    plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
    rusqlite::Connection::open(&path)
        .unwrap()
        .execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            rusqlite::params![
                serde_json::to_string(&plan).unwrap(),
                plan["episode_id"].as_str().unwrap()
            ],
        )
        .unwrap();
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    let key = uenv_server::domain::resource_estimate::profile_key(&plan).unwrap();
    rusqlite::Connection::open(&path).unwrap().execute(
        "INSERT INTO online_profiles(profile_key,trusted_count,effective_memory_bytes,p95_memory_bytes,version,updated_at_ms,observed_peak_memory_bytes) VALUES(?,3,1073741824,0,2,1,800000000)",
        [&key],
    ).unwrap();
    let db = rusqlite::Connection::open(&path).unwrap();
    for index in 0..3 {
        db.execute("INSERT INTO resource_samples(profile_key,episode_id,attempt_id,memory_peak_bytes,memory_trusted,duration_ms,created_at_ms,memory_evidence_version) VALUES(?,?,1,800000000,1,100,?,1)",rusqlite::params![key,format!("sample-{index}"),now]).unwrap();
    }
    let mut w = worker(&plan, "w1", 1);
    w["resource_capacity"] = resources(4.0, 4_000_000_000);
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("w1", 1), now).unwrap();
    complete_preparations(&mut repo, now);

    repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
        .unwrap();
    let dispatch = repo.assigned("w1").unwrap().remove(0).0;
    // 800 MB fully observed peak + 25% margin, below the 2 GB ceiling.
    assert_eq!(
        dispatch["scheduling_estimate"]["source"],
        "online_profile_provisional"
    );
    assert_eq!(
        dispatch["scheduling_estimate"]["resources"]["memory_bytes"],
        1_000_000_000u64
    );
    assert_eq!(dispatch["scheduling_estimate"]["profile_version"], 3);
    // Execution limits are untouched by the scheduling estimate.
    assert_eq!(
        dispatch["plan"]["backend"]["resources"]["memory_bytes"],
        2_000_000_000u64
    );
}

#[test]
fn concurrent_scheduling_passes_do_not_overreserve_resources() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("batch.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 3);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    let a = EpisodeRepository::open(&path, 10).unwrap();
    let b = EpisodeRepository::open(&path, 10).unwrap();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
    let threads = [a, b]
        .into_iter()
        .map(|mut db| {
            let barrier = barrier.clone();
            std::thread::spawn(move || {
                barrier.wait();
                db.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 1000)
                    .unwrap();
            })
        })
        .collect::<Vec<_>>();
    for thread in threads {
        thread.join().unwrap();
    }
    assert_eq!(repo.assigned("w1").unwrap().len(), 1);
}

#[test]
fn ratio_compares_post_assignment_load_and_rotates_ties_without_float() {
    let c = |id: &str, n, load| Candidate {
        registration: json!({"worker_id":id,"capacity":n}),
        effective_load: load,
        projected_resource_utilization: resource_fit::dominant_utilization(
            &resources(1.0, 1),
            &[resources(0.0, 0)],
        )
        .unwrap(),
        preparation_ready: false,
    };
    assert_eq!(
        rank_candidates(&[c("a", 4, 2), c("b", 16, 3)], Strategy::LeastLoaded, None),
        vec!["b", "a"]
    );
    assert_eq!(
        rank_candidates(
            &[c("a", 4, 0), c("b", 4, 0)],
            Strategy::LeastLoaded,
            Some("a")
        ),
        vec!["b", "a"]
    );
    assert_eq!(
        rank_candidates(
            &[c("a", 4, 0), c("b", 100, 0)],
            Strategy::RoundRobin,
            Some("b")
        ),
        vec!["a", "b"]
    );
    assert_eq!(
        rank_candidates(
            &[
                c("a", u64::MAX, u64::MAX - 2),
                c("b", u64::MAX, u64::MAX - 1)
            ],
            Strategy::LeastLoaded,
            None
        ),
        vec!["a", "b"]
    );
}
#[test]
fn resources_use_exact_decimal_and_integer_arithmetic() {
    assert_eq!(
        resource_fit::sum_cpu_cores(&[resources(0.1, 0), resources(0.2, 0)]).unwrap(),
        "0.3"
    );
    assert!(
        resource_fit::fits(&resources(0.3, 10), &[resources(0.1, 4), resources(0.2, 6)]).is_ok()
    );
    let mut a = resources(0.1, 4);
    let mut b = resources(0.2, 6);
    a["disk_bytes"] = json!(0);
    b["disk_bytes"] = json!(0);
    a["process_limit"] = json!(0);
    b["process_limit"] = json!(0);
    assert!(resource_fit::fits(&resources(0.3, 10), &[a.clone(), b.clone()]).unwrap());
    b["cpu_cores"] = json!(0.20000000000000004);
    assert!(!resource_fit::fits(&resources(0.3, 10), &[a, b]).unwrap());
    let mut exact = resources(1.0, 9007199254740993);
    let mut above = exact.clone();
    above["memory_bytes"] = json!(9007199254740994u64);
    assert!(!resource_fit::fits(&exact, &[above]).unwrap());
    exact["memory_bytes"] = json!(u64::MAX);
    assert!(!resource_fit::fits(&exact, &[exact.clone(), exact.clone()]).unwrap());
}
#[test]
fn failed_cleanup_retains_reservation_across_restart_and_reregistration() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    let first = reserve(&mut repo, "e-0", now).unwrap();
    assert!(reserve(&mut repo, "e-1", now).is_none());
    let result = json!({"run_id":plans[0]["run_id"],"episode_id":"e-0","attempt_id":1,"dataset":plans[0]["task"]["dataset"],"sample_id":plans[0]["task"]["sample_id"],"execution_status":"timeout","cleanup_status":"failed","finished_at_ms":now+1,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    repo.accept_result(
        &json!({"lease":first["lease"],"result":result}),
        &schema(),
        now + 2,
    )
    .unwrap();
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    register(&mut repo, &plans[0], "w1", 4, now + 3);
    assert!(reserve(&mut repo, "e-1", now + 3).is_none());
    let c = json!({"episode_id":"e-0","attempt_id":1,"lease":first["lease"]});
    assert!(repo.confirm_cleanup("wrong", &c, now + 4).is_err());
    let mut forged = c.clone();
    forged["lease"]["worker_id"] = json!("wrong");
    assert!(repo.confirm_cleanup("w1", &forged, now + 4).is_err());
    assert!(repo.confirm_cleanup("w1", &c, now + 4).unwrap());
    assert!(!repo.confirm_cleanup("w1", &c, now + 4).unwrap());
    assert!(reserve(&mut repo, "e-1", now + 4).is_some());
}
#[test]
fn concurrent_connections_cannot_reserve_same_remaining_resources() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    let a = EpisodeRepository::open(&path, 10).unwrap();
    let b = EpisodeRepository::open(&path, 10).unwrap();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
    let threads = [a, b]
        .into_iter()
        .enumerate()
        .map(|(i, mut db)| {
            let barrier = barrier.clone();
            std::thread::spawn(move || {
                barrier.wait();
                reserve(&mut db, &format!("e-{i}"), now).is_some()
            })
        })
        .collect::<Vec<_>>();
    assert_eq!(
        threads
            .into_iter()
            .filter_map(|t| t.join().unwrap().then_some(()))
            .count(),
        1
    );
    assert_eq!(
        repo.workers().unwrap()[0]["reservations"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
}
#[test]
fn ineligible_workers_are_filtered_and_unchanged_heartbeats_do_not_wake() {
    let temp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    assert!(!repo.heartbeat_worker(&hb("w1", 4), now + 1).unwrap());
    let mut resource_signal = hb("w1", 4);
    resource_signal["available_resources"] = json!({"memory_bytes":8});
    let mut overreported = resource_signal.clone();
    overreported["available_resources"]["memory_bytes"] = json!(17);
    assert_eq!(
        repo.heartbeat_worker(&overreported, now + 1)
            .unwrap_err()
            .code,
        "INVALID_REPORTED_RESOURCE_CAPACITY"
    );
    overreported["available_resources"] = json!({"disk_bytes":10_000_000_001u64});
    assert_eq!(
        repo.heartbeat_worker(&overreported, now + 1)
            .unwrap_err()
            .code,
        "INVALID_REPORTED_RESOURCE_CAPACITY"
    );
    assert!(repo.heartbeat_worker(&resource_signal, now + 1).unwrap());
    assert!(!repo.heartbeat_worker(&resource_signal, now + 2).unwrap());
    let mut draining = hb("w1", 4);
    draining["draining"] = json!(true);
    assert!(repo.heartbeat_worker(&draining, now + 1).unwrap());
    assert_eq!(repo.workers().unwrap()[0]["draining"], true);
    assert!(reserve(&mut repo, "e-0", now + 1).is_none());
    repo.heartbeat_worker(&hb("w1", 4), now + 1).unwrap();
    let mut busy = hb("w1", 4);
    busy["active_leases"] = json!(["unknown-b", "unknown-a"]);
    assert!(repo.heartbeat_worker(&busy, now + 2).unwrap());
    assert!(reserve(&mut repo, "e-0", now + 2).is_none());
    busy["active_leases"] = json!(["unknown-a", "unknown-b"]);
    assert!(!repo.heartbeat_worker(&busy, now + 3).unwrap());
    repo.heartbeat_worker(&hb("w1", 0), now + 4).unwrap();
    assert!(reserve(&mut repo, "e-0", now + 4).is_none());
    repo.heartbeat_worker(&hb("w1", 4), now + 4).unwrap();
    assert!(reserve(&mut repo, "e-0", now + 15005).is_none());
    assert!(repo.heartbeat_worker(&hb("w1", 4), now + 15005).unwrap());
}
#[tokio::test]
async fn registry_notification_preserves_change_before_wait() {
    use uenv_server::application::worker_registry::WorkerRegistry;
    let temp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&temp.path().join("server.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let notify = std::sync::Arc::new(tokio::sync::Notify::new());
    let registry = WorkerRegistry::new(
        std::sync::Arc::new(std::sync::Mutex::new(Box::new(repo))),
        std::sync::Arc::new(schema()),
        notify.clone(),
    );
    registry.register(&worker(&plans[0], "w1", 4)).unwrap();
    tokio::time::timeout(std::time::Duration::from_millis(100), notify.notified())
        .await
        .unwrap();
    registry.heartbeat(&hb("w1", 4), now).unwrap();
    tokio::time::timeout(std::time::Duration::from_millis(100), notify.notified())
        .await
        .unwrap();
    registry.heartbeat(&hb("w1", 4), now + 1).unwrap();
    assert!(
        tokio::time::timeout(std::time::Duration::from_millis(20), notify.notified())
            .await
            .is_err()
    );
    let mut resources_changed = hb("w1", 4);
    resources_changed["available_resources"] = json!({"memory_bytes":8});
    registry.heartbeat(&resources_changed, now + 2).unwrap();
    tokio::time::timeout(std::time::Duration::from_millis(100), notify.notified())
        .await
        .unwrap();
}

#[test]
fn released_history_is_not_loaded_into_scheduling_snapshots() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut repo = EpisodeRepository::open(&path, 100).unwrap();
    register(&mut repo, &fixture("execution_plan"), "worker-a", 4, 100);
    let db = rusqlite::Connection::open(&path).unwrap();
    for number in 0..1000 {
        let payload = json!({"lease":{"lease_id":format!("old-{number}")}});
        db.execute("INSERT INTO dispatches(episode_id,attempt_id,worker_id,payload,released_at_ms) VALUES (?,1,'worker-a',?,100)",
            rusqlite::params![format!("old-episode-{number}"), payload.to_string()]).unwrap();
    }
    assert_eq!(repo.workers().unwrap()[0]["known_leases"], json!([]));
    let mut heartbeat = hb("worker-a", 3);
    heartbeat["active_leases"] = json!(["old-999", "unknown"]);
    repo.heartbeat_worker(&heartbeat, 101).unwrap();
    let snapshot = repo.workers().unwrap().remove(0);
    assert_eq!(snapshot["known_leases"], json!(["old-999"]));
    assert_eq!(snapshot["reservations"], json!([]));
}

#[test]
fn resource_readiness_breaks_load_ties_but_does_not_override_load() {
    let c = |id: &str, load, preparation_ready| Candidate {
        registration: json!({"worker_id":id,"capacity":4}),
        effective_load: load,
        projected_resource_utilization: resource_fit::dominant_utilization(
            &resources(1.0, 1),
            &[resources(0.0, 0)],
        )
        .unwrap(),
        preparation_ready,
    };
    for strategy in [Strategy::RoundRobin, Strategy::LeastLoaded] {
        assert_eq!(
            rank_candidates(&[c("a", 0, false), c("b", 0, true)], strategy, None),
            vec!["b", "a"]
        );
        assert_eq!(
            rank_candidates(&[c("a", 0, false), c("b", 2, true)], strategy, None),
            vec!["a", "b"]
        );
    }
}

#[test]
fn least_loaded_uses_projected_dominant_resources_before_resource_readiness() {
    let candidate = |id: &str, memory: u64, preparation_ready: bool| Candidate {
        registration: json!({"worker_id":id,"capacity":4}),
        effective_load: 0,
        projected_resource_utilization: resource_fit::dominant_utilization(
            &json!({"cpu_cores":4,"memory_bytes":100,"disk_bytes":100,"process_limit":100}),
            &[json!({"cpu_cores":1,"memory_bytes":memory,"disk_bytes":0,"process_limit":0})],
        )
        .unwrap(),
        preparation_ready,
    };
    assert_eq!(
        rank_candidates(
            &[candidate("a", 80, true), candidate("b", 25, false)],
            Strategy::LeastLoaded,
            None,
        ),
        vec!["b", "a"]
    );
    assert_eq!(
        rank_candidates(
            &[candidate("a", 25, false), candidate("b", 25, true)],
            Strategy::LeastLoaded,
            None,
        ),
        vec!["b", "a"]
    );
}

#[test]
fn heartbeat_cache_hint_cannot_replace_an_exact_preparation_report() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("state.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    repo.register_worker(&worker(&plans[0], "worker", 4))
        .unwrap();
    let mut heartbeat = hb("worker", 4);
    let selection = uenv_common::preparation::selection(&plans[0])
        .unwrap()
        .unwrap();
    heartbeat["ready_preparations"] = json!([uenv_common::preparation::key(&selection).unwrap()]);
    repo.heartbeat_worker(&heartbeat, now).unwrap();
    assert!(reserve(&mut repo, "e-0", now).is_none());
    complete_preparations(&mut repo, now);
    // Full, draining and stale nodes stay unavailable despite exact readiness.
    for (slots, draining, at) in [(0, false, now), (4, true, now), (4, false, now - 16000)] {
        let mut heartbeat = hb("worker", slots);
        heartbeat["draining"] = json!(draining);
        repo.heartbeat_worker(&heartbeat, at).unwrap();
        assert!(reserve(&mut repo, "e-0", now).is_none());
    }
    repo.heartbeat_worker(&hb("worker", 4), now).unwrap();
    assert!(reserve(&mut repo, "e-0", now).is_some());
}

#[test]
fn legacy_deployment_drain_flag_does_not_override_worker_heartbeat() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("server.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    register(&mut repo, &plans[0], "w1", 4, now);
    let old = rusqlite::Connection::open(&path).unwrap();
    old.execute_batch("ALTER TABLE workers ADD COLUMN draining INTEGER NOT NULL DEFAULT 1")
        .unwrap();
    drop(old);
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    assert_eq!(repo.workers().unwrap()[0]["draining"], false);
    assert!(reserve(&mut repo, "e-0", now + 1).is_some());
}

#[test]
fn workspace_queue_is_transactional_and_dispatch_is_fair() {
    use uenv_server::domain::run_management::RunManagementRepository;
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("quota.db"), 100).unwrap();
    let policy = json!({"max_pending_runs":10,"max_queued_episodes":2,"max_running_episodes":3,"max_preparing_episodes":3,"max_upload_bytes":1000,"max_stored_bytes":10000,"max_transfers":2});
    let mut saved_plan = Value::Null;
    for (space, count) in [("a", 3), ("b", 1)] {
        repo.workspace_quota(&json!({"workspace_id":space,"policy":policy}))
            .unwrap();
        let mut batch = fixture("batch_request");
        batch["batch_id"] = json!(format!("batch-{space}"));
        batch["run_spec"]["run_id"] = json!(format!("run-{space}"));
        let template = batch["episodes"][0].clone();
        batch["episodes"] = json!(
            (0..count)
                .map(|i| {
                    let mut e = template.clone();
                    e["batch_id"] = batch["batch_id"].clone();
                    e["episode_id"] = json!(format!("{space}-{i}"));
                    e["request_id"] = json!(format!("{space}-{i}"));
                    e["sample_index"] = json!(i);
                    e
                })
                .collect::<Vec<_>>()
        );
        let registration = json!({"run_id":batch["run_spec"]["run_id"],"name":"","purpose":batch["run_spec"]["purpose"],"planned_episodes":count,"dataset_package":batch["run_spec"]["dataset_package"],"datasets":[template["task"]["dataset"]],"workspace_id":space,"submitted_by":"user"});
        repo.register_managed("run", &registration, 1).unwrap();
        let resolve = |e: &Value, run: &Value| {
            let mut p = fixture("execution_plan");
            p["run_id"] = run["run_id"].clone();
            p["episode_id"] = e["episode_id"].clone();
            p["backend"]["resources"] = resources(1.0, 12);
            p.as_object_mut().unwrap().remove("plan_digest");
            p["plan_digest"] = json!(uenv_contracts::digest(&p).unwrap());
            Ok(p)
        };
        if space == "a" {
            assert_eq!(
                repo.submit(&batch, &schema(), &resolve).unwrap_err().code,
                "WORKSPACE_QUEUE_QUOTA"
            );
            assert_eq!(
                repo.workspace_quota(&json!({"workspace_id":space}))
                    .unwrap()["queued_episodes"],
                0
            );
            let mut larger = policy.clone();
            larger["max_queued_episodes"] = json!(4);
            repo.workspace_quota(&json!({"workspace_id":space,"policy":larger}))
                .unwrap();
        }
        let receipt = repo.submit(&batch, &schema(), &resolve).unwrap();
        assert_eq!(repo.submit(&batch, &schema(), &resolve).unwrap(), receipt);
        saved_plan = resolve(&batch["episodes"][0], &batch["run_spec"]).unwrap();
    }
    let mut w = worker(&saved_plan, "shared", 2);
    w["resource_capacity"] = resources(16.0, 32);
    w["resource_capacity"]["disk_bytes"] = json!(30000000000u64);
    w["resource_capacity"]["process_limit"] = json!(4096);
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("shared", 2), 1).unwrap();
    complete_preparations(&mut repo, 1);
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, 2, 10000)
        .unwrap();
    for space in ["a", "b"] {
        assert_eq!(
            repo.workspace_quota(&json!({"workspace_id":space}))
                .unwrap()["running_episodes"],
            1
        );
    }
    repo.cancel_run("run-a", 3).unwrap();
    let usage = repo.workspace_quota(&json!({"workspace_id":"a"})).unwrap();
    assert_eq!(usage["queued_episodes"], 0);
    assert_eq!(usage["running_episodes"], 1); // The original reservation lives until cleanup.
}

#[test]
fn workspace_preparation_budget_defers_cold_work_until_worker_reports_ready() {
    use uenv_server::domain::run_management::RunManagementRepository;
    let temp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&temp.path().join("quota.db"), 100).unwrap();
    let policy = json!({"max_pending_runs":10,"max_queued_episodes":10,"max_running_episodes":2,"max_preparing_episodes":1,"max_upload_bytes":1000,"max_stored_bytes":10000,"max_transfers":2});
    repo.workspace_quota(&json!({"workspace_id":"space","policy":policy}))
        .unwrap();
    let batch = fixture("batch_request");
    let registration = json!({"run_id":batch["run_spec"]["run_id"],"name":"","purpose":batch["run_spec"]["purpose"],
        "dataset_package":batch["run_spec"]["dataset_package"],"datasets":[batch["episodes"][0]["task"]["dataset"]],
        "planned_episodes":2,"workspace_id":"space","submitted_by":"user"});
    repo.register_managed("run", &registration, 1).unwrap();
    let plans = enqueue(&mut repo, 2);
    let key = format!("sha256:{}", "a".repeat(64));
    let db = rusqlite::Connection::open(temp.path().join("quota.db")).unwrap();
    for mut plan in plans.clone() {
        plan["preparation_key"] = json!(key);
        plan.as_object_mut().unwrap().remove("plan_digest");
        plan["plan_digest"] = json!(uenv_contracts::digest(&plan).unwrap());
        db.execute(
            "UPDATE episodes SET plan=? WHERE episode_id=?",
            [
                plan.to_string(),
                plan["episode_id"].as_str().unwrap().to_owned(),
            ],
        )
        .unwrap();
    }
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut w = worker(&plans[0], "worker", 2);
    w["resource_capacity"] =
        json!({"cpu_cores":16,"memory_bytes":32,"disk_bytes":30000000000u64,"process_limit":4096});
    repo.register_worker(&w).unwrap();
    repo.heartbeat_worker(&hb("worker", 2), now).unwrap();
    repo.prepare_waiting(now).unwrap();
    assert_eq!(
        db.query_row("SELECT count(*) FROM preparation_waiters", [], |r| r
            .get::<_, u64>(0))
            .unwrap(),
        1
    );
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now, 10000)
        .unwrap();
    assert!(repo.assigned("worker").unwrap().is_empty());
    complete_preparations(&mut repo, now + 1);
    repo.prepare_waiting(now + 1).unwrap();
    repo.reserve_waiting(Strategy::LeastLoaded, false, false, 0.15, 1, now + 1, 10000)
        .unwrap();
    assert_eq!(repo.assigned("worker").unwrap().len(), 2);
}

#[test]
fn preparation_is_shared_durable_and_independent_of_execution_slots() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("preparation.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plans = enqueue(&mut repo, 2);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut registration = worker(&plans[0], "w", 2);
    registration["datasets"] = json!([]);
    registration["components"] = json!([plans[0]["backend"]["implementation"]]);
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w", 0), now).unwrap();
    repo.prepare_waiting(now).unwrap();
    let commands = repo.preparation_commands("w").unwrap();
    assert_eq!(commands.len(), 1); // Two episodes, one immutable selection.
    assert!(!commands[0].1);
    assert!(repo.assigned("w").unwrap().is_empty());
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    assert_eq!(repo.preparation_commands("w").unwrap(), commands);
    repo.cancel_episode(&json!({"episode_id":"e-0","reason":"user"}), now + 1)
        .unwrap();
    repo.prepare_waiting(now + 1).unwrap();
    assert!(!repo.preparation_commands("w").unwrap()[0].1);
    repo.cancel_episode(&json!({"episode_id":"e-1","reason":"user"}), now + 2)
        .unwrap();
    repo.prepare_waiting(now + 2).unwrap();
    assert!(repo.preparation_commands("w").unwrap()[0].1);
    let mut report = commands[0].0.clone();
    report.as_object_mut().unwrap().remove("selection");
    report.as_object_mut().unwrap().remove("deadline_at_ms");
    report["state"] = json!("ready");
    repo.report_preparation("w", &report, now + 3).unwrap();
    assert!(repo.preparation_commands("w").unwrap()[0].1); // Late success cannot undo cancel.
    report["state"] = json!("cancelled");
    repo.report_preparation("w", &report, now + 4).unwrap();
    assert!(repo.preparation_commands("w").unwrap().is_empty());
    assert!(repo.assigned("w").unwrap().is_empty());
}

#[test]
fn restarted_worker_cannot_become_ready_from_a_previous_instance_report() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("restart.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    let mut registration = worker(&plans[0], "w", 2);
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w", 2), now).unwrap();
    repo.prepare_waiting(now).unwrap();
    let mut stale = repo.preparation_commands("w").unwrap()[0].0.clone();
    registration["instance_id"] = json!("new-boot");
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w", 2), now + 1).unwrap();
    repo.prepare_waiting(now + 1).unwrap();
    let current = repo.preparation_commands("w").unwrap()[0].0.clone();
    assert!(current["generation"].as_u64().unwrap() > stale["generation"].as_u64().unwrap());
    stale.as_object_mut().unwrap().remove("selection");
    stale.as_object_mut().unwrap().remove("deadline_at_ms");
    stale["state"] = json!("ready");
    repo.report_preparation("w", &stale, now + 2).unwrap();
    assert!(reserve(&mut repo, "e-0", now + 2).is_none());
    complete_preparations(&mut repo, now + 3);
    assert!(reserve(&mut repo, "e-0", now + 3).is_some());
}

#[test]
fn dispatched_preparation_invalidation_recovers_on_the_reserved_worker() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("dispatched-preparation.db");
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    let plan = enqueue(&mut repo, 1).remove(0);
    let now = plan["deadline_at_ms"].as_u64().unwrap() - 10000;
    repo.register_worker(&worker(&plan, "w", 1)).unwrap();
    repo.heartbeat_worker(&hb("w", 1), now).unwrap();
    repo.prepare_waiting(now).unwrap();
    let mut report = repo.preparation_commands("w").unwrap()[0].0.clone();
    report.as_object_mut().unwrap().remove("selection");
    report.as_object_mut().unwrap().remove("deadline_at_ms");
    report["state"] = json!("ready");
    repo.report_preparation("w", &report, now).unwrap();
    assert!(reserve(&mut repo, "e-0", now).is_some());
    let assigned = repo.assigned("w").unwrap();
    assert_eq!(assigned.len(), 1);
    // A free alternative must not take over an existing reservation.
    repo.register_worker(&worker(&plan, "a", 1)).unwrap();
    repo.heartbeat_worker(&hb("a", 1), now).unwrap();
    repo.prepare_waiting(now + 1).unwrap();
    report["state"] = json!("failed");
    report["error_code"] = json!("RESOURCE_CACHE_INVALIDATED");
    repo.report_preparation("w", &report, now + 2).unwrap();
    drop(repo);
    let mut repo = EpisodeRepository::open(&path, 10).unwrap();
    repo.prepare_waiting(now + 1001).unwrap();
    assert!(repo.preparation_commands("w").unwrap().is_empty());
    repo.prepare_waiting(now + 1002).unwrap();
    let commands = repo.preparation_commands("w").unwrap();
    assert_eq!(commands.len(), 1);
    assert!(!commands[0].1);
    assert_eq!(
        commands[0].0["generation"].as_u64().unwrap(),
        report["generation"].as_u64().unwrap() + 1
    );
    assert_eq!(commands[0].0["deadline_at_ms"], plan["deadline_at_ms"]);
    assert!(repo.preparation_commands("a").unwrap().is_empty());
    report["state"] = json!("ready");
    report.as_object_mut().unwrap().remove("error_code");
    repo.report_preparation("w", &report, now + 1003).unwrap();
    assert_eq!(repo.preparation_commands("w").unwrap(), commands);
    complete_preparations(&mut repo, now + 1004);
    assert!(repo.preparation_commands("w").unwrap().is_empty());
    assert_eq!(repo.assigned("w").unwrap(), assigned);
    assert!(repo.assigned("a").unwrap().is_empty());
    // Cancellation removes demand; it must not trigger another preparation.
    report["generation"] = commands[0].0["generation"].clone();
    report["state"] = json!("failed");
    report["error_code"] = json!("RESOURCE_CACHE_INVALIDATED");
    repo.report_preparation("w", &report, now + 1005).unwrap();
    repo.cancel_episode(&json!({"episode_id":"e-0","reason":"user"}), now + 1006)
        .unwrap();
    repo.prepare_waiting(now + 2006).unwrap();
    assert!(repo.preparation_commands("w").unwrap().is_empty());
}

#[test]
fn warmup_cache_invalidation_reuses_the_generation_fenced_queue() {
    use uenv_common::ports::{Clock, SystemClock};
    let now = SystemClock.unix_time_ms();
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("warm-invalidation.db"), 10).unwrap();
    let plan = fixture("execution_plan");
    repo.register_worker(&worker(&plan, "w", 1)).unwrap();
    repo.heartbeat_worker(&hb("w", 0), now).unwrap();
    let selection = uenv_common::preparation::selection(&plan).unwrap().unwrap();
    repo.warm_resources(
        &json!({"intent_id":"cache-invalidation","worker_ids":["w"],"selections":[selection]}),
        now,
    )
    .unwrap();
    repo.prepare_waiting(now).unwrap();
    let mut report = repo.preparation_commands("w").unwrap()[0].0.clone();
    report.as_object_mut().unwrap().remove("selection");
    report.as_object_mut().unwrap().remove("deadline_at_ms");
    report["state"] = json!("ready");
    repo.report_preparation("w", &report, now).unwrap();
    report["state"] = json!("failed");
    report["error_code"] = json!("RESOURCE_CACHE_INVALIDATED");
    repo.report_preparation("w", &report, now + 1).unwrap();
    assert_eq!(
        repo.warmup_status("cache-invalidation").unwrap()["preparations"][0]["state"],
        "pending"
    );
    repo.prepare_waiting(now + 1000).unwrap();
    assert!(repo.preparation_commands("w").unwrap().is_empty());
    repo.prepare_waiting(now + 1001).unwrap();
    let commands = repo.preparation_commands("w").unwrap();
    assert_eq!(commands.len(), 1);
    assert_eq!(
        commands[0].0["generation"].as_u64().unwrap(),
        report["generation"].as_u64().unwrap() + 1
    );
    assert!(repo.assigned("w").unwrap().is_empty());
}

#[test]
fn admin_warmup_shares_queue_and_restarts_with_the_registered_process() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("warmup.db"), 10).unwrap();
    let plan = fixture("execution_plan");
    let mut registration = worker(&plan, "w", 1);
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w", 0), 1).unwrap();
    let selection = uenv_common::preparation::selection(&plan).unwrap().unwrap();
    let request = json!({"intent_id":"operator-1","worker_ids":["w"],"selections":[selection.clone(),selection]});
    repo.warm_resources(&request, 1).unwrap();
    assert!(repo.preparation_commands("w").unwrap().is_empty());
    repo.prepare_waiting(1).unwrap();
    let old = repo.preparation_commands("w").unwrap();
    assert_eq!(old.len(), 1);
    assert!(repo.assigned("w").unwrap().is_empty());
    assert!(repo.warm_resources(&request, 2).is_ok());
    // Reopening a populated database upgrades the reverse warmup lookup while
    // preserving the intent and its restart generation semantics.
    drop(repo);
    let db = rusqlite::Connection::open(tmp.path().join("warmup.db")).unwrap();
    db.execute_batch("DROP INDEX resource_warmup_dependency_selection")
        .unwrap();
    drop(db);
    let mut repo = EpisodeRepository::open(&tmp.path().join("warmup.db"), 10).unwrap();
    let db = rusqlite::Connection::open(tmp.path().join("warmup.db")).unwrap();
    let mut query = db.prepare("EXPLAIN QUERY PLAN SELECT 1 FROM resource_warmup_dependencies d JOIN resource_warmups r ON r.intent_id=d.intent_id WHERE d.preparation_id=? AND d.worker_id=? AND r.deadline_at_ms>?").unwrap();
    let plan = query
        .query_map(rusqlite::params!["preparation", "w", 3], |r| {
            r.get::<_, String>(3)
        })
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert!(
        plan.iter()
            .any(|step| step.contains("SEARCH d USING COVERING INDEX")),
        "{plan:?}"
    );
    registration["instance_id"] = json!("replacement");
    repo.register_worker(&registration).unwrap();
    repo.heartbeat_worker(&hb("w", 0), 3).unwrap();
    repo.prepare_waiting(3).unwrap();
    let current = repo.preparation_commands("w").unwrap();
    assert_eq!(current.len(), 1);
    assert_eq!(current[0].0["worker_instance"], "replacement");
    assert!(
        current[0].0["generation"].as_u64().unwrap() > old[0].0["generation"].as_u64().unwrap()
    );
}

#[test]
fn a_local_preparation_failure_can_move_to_another_compatible_worker() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("retry.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
    for id in ["a", "b"] {
        repo.register_worker(&worker(&plans[0], id, 1)).unwrap();
        repo.heartbeat_worker(&hb(id, 1), now).unwrap();
    }
    repo.prepare_waiting(now).unwrap();
    let mut failed = repo.preparation_commands("a").unwrap()[0].0.clone();
    failed.as_object_mut().unwrap().remove("selection");
    failed.as_object_mut().unwrap().remove("deadline_at_ms");
    failed["state"] = json!("failed");
    failed["error_code"] = json!("COMPONENT_ROLE_LOAD_FAILED");
    repo.report_preparation("a", &failed, now + 1).unwrap();
    let status = repo
        .run_status(plans[0]["run_id"].as_str().unwrap())
        .unwrap();
    assert_eq!(
        status["preparation_counts"][0]["error_code"],
        "COMPONENT_ROLE_LOAD_FAILED"
    );
    assert_eq!(status["preparation_counts"][0]["failure_count"], 1);
    repo.prepare_waiting(now + 2).unwrap();
    assert_eq!(repo.preparation_commands("b").unwrap().len(), 1);
    complete_preparations(&mut repo, now + 3);
    assert!(reserve(&mut repo, "e-0", now + 3).is_some());
}

#[test]
fn warmup_status_remains_pending_during_bounded_transient_retry() {
    use uenv_common::ports::{Clock, SystemClock};
    let now = SystemClock.unix_time_ms();
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("warm-retry.db"), 10).unwrap();
    let plan = fixture("execution_plan");
    repo.register_worker(&worker(&plan, "w", 1)).unwrap();
    repo.heartbeat_worker(&hb("w", 0), now).unwrap();
    let selection = uenv_common::preparation::selection(&plan).unwrap().unwrap();
    repo.warm_resources(
        &json!({"intent_id":"retry-observer","worker_ids":["w"],"selections":[selection]}),
        now,
    )
    .unwrap();
    repo.prepare_waiting(now).unwrap();
    for failure in 1..=3 {
        let mut report = repo.preparation_commands("w").unwrap()[0].0.clone();
        report.as_object_mut().unwrap().remove("selection");
        report.as_object_mut().unwrap().remove("deadline_at_ms");
        report["state"] = json!("failed");
        report["error_code"] = json!("IMAGE_PREPARATION_FAILED");
        report["updated_at_ms"] = json!(now);
        repo.report_preparation("w", &report, now).unwrap();
        assert_eq!(
            repo.warmup_status("retry-observer").unwrap()["preparations"][0]["state"],
            if failure < 3 { "pending" } else { "failed" }
        );
        repo.prepare_waiting(now + 1001).unwrap();
    }
}

#[test]
fn queue_timeout_preserves_the_preparation_failure() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("failure.db"), 10).unwrap();
    let plan = enqueue(&mut repo, 1).remove(0);
    let deadline = plan["deadline_at_ms"].as_u64().unwrap();
    let now = deadline - 10000;
    repo.register_worker(&worker(&plan, "w", 1)).unwrap();
    repo.heartbeat_worker(&hb("w", 1), now).unwrap();
    repo.prepare_waiting(now).unwrap();
    let mut report = repo.preparation_commands("w").unwrap()[0].0.clone();
    report.as_object_mut().unwrap().remove("selection");
    report.as_object_mut().unwrap().remove("deadline_at_ms");
    report["state"] = json!("failed");
    report["error_code"] = json!("PREPARATION_DISK_FULL");
    repo.report_preparation("w", &report, now + 1).unwrap();
    repo.expire_deadlines(deadline).unwrap();
    let result = repo
        .results(plan["run_id"].as_str().unwrap())
        .unwrap()
        .remove(0);
    assert_eq!(result["error"]["code"], "PREPARATION_DISK_FULL");
    assert_eq!(result["execution_status"], "timeout");
    assert_eq!(result["usage"]["generation_count"], 0);
}

#[test]
fn upgraded_tmpfs_workers_admit_by_memory_without_rewriting_file_limits() {
    for upgraded in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let mut repo = EpisodeRepository::open(&tmp.path().join("tmpfs.db"), 10).unwrap();
        let plans = enqueue(&mut repo, 3);
        assert_eq!(
            plans[0]["backend"]["implementation"]["id"],
            "backends/process"
        );
        let now = plans[0]["deadline_at_ms"].as_u64().unwrap() - 10000;
        let mut w = worker(&plans[0], "w1", 3);
        w["resource_capacity"] = resources(16.0, 30);
        w["resource_capacity"]["disk_bytes"] = json!(1);
        w["resource_capacity"]["process_limit"] = json!(4096);
        if upgraded {
            w["workspace_memory_accounting"] = json!("task_cgroup_v1");
        }
        schema().validate("WorkerRegistration", &w).unwrap();
        repo.register_worker(&w).unwrap();
        repo.heartbeat_worker(&hb("w1", 3), now).unwrap();
        complete_preparations(&mut repo, now);
        repo.reserve_waiting(Strategy::LeastLoaded, true, true, 0.15, 1, now, 1000)
            .unwrap();
        let assigned = repo.assigned("w1").unwrap();
        assert_eq!(assigned.len(), if upgraded { 2 } else { 0 });
        for (dispatch, _, _) in assigned {
            assert_eq!(
                dispatch["plan"]["backend"]["resources"]["disk_bytes"],
                10000000000u64
            );
            assert_eq!(
                dispatch["scheduling_estimate"]["resources"]["disk_bytes"],
                10000000000u64
            );
            assert_eq!(
                dispatch["scheduling_estimate"]["resources"]["memory_bytes"],
                12
            );
            uenv_common::lease::verify("w1", &dispatch, 1, now).unwrap();
        }
    }
}

#[test]
fn memory_observation_rejects_replay_foreign_instance_and_unobserved_lease_credit() {
    let tmp = tempfile::tempdir().unwrap();
    let mut repo = EpisodeRepository::open(&tmp.path().join("obs.db"), 10).unwrap();
    let plans = enqueue(&mut repo, 1);
    let mut w = worker(&plans[0], "w", 1);
    w["instance_id"] = json!("i");
    w["capabilities"].as_array_mut().unwrap().extend([
        json!("resource_observation.v1"),
        json!("resource_admission.v2"),
    ]);
    repo.register_worker(&w).unwrap();
    let mut heartbeat = hb("w", 1);
    heartbeat["resource_observation"] = json!({"worker_instance":"i","sequence":1,"age_ms":0,"state":"normal","available_bytes":1,"observed_leases":[]});
    repo.heartbeat_worker(&heartbeat, 1000).unwrap();
    assert_eq!(
        repo.heartbeat_worker(&heartbeat, 2000).unwrap_err().code,
        "WORKER_OBSERVATION_STALE"
    );
    heartbeat["resource_observation"]["sequence"] = json!(2);
    heartbeat["resource_observation"]["worker_instance"] = json!("old");
    assert_eq!(
        repo.heartbeat_worker(&heartbeat, 2000).unwrap_err().code,
        "WORKER_OBSERVATION_IDENTITY_MISMATCH"
    );
    heartbeat["resource_observation"]["worker_instance"] = json!("i");
    heartbeat["resource_observation"]["observed_leases"] = json!(["invented"]);
    assert_eq!(
        repo.heartbeat_worker(&heartbeat, 2000).unwrap_err().code,
        "INVALID_OBSERVED_LEASE"
    );
    heartbeat["resource_observation"]["observed_leases"] = json!([]);
    repo.heartbeat_worker(&heartbeat, 2000).unwrap();
}
