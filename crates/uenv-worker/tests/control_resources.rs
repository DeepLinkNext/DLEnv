use uenv_worker::bootstrap::{control_resources, control_resources_with_workspace};

#[test]
fn control_budget_scales_without_host_sized_thread_pools() {
    let small = control_resources(1).unwrap();
    let large = control_resources(64).unwrap();
    assert_eq!(small["cpu_cores"], 1);
    assert_eq!(large["cpu_cores"], 8);
    assert!(large["memory_bytes"].as_u64().unwrap() > small["memory_bytes"].as_u64().unwrap());
    assert!(large["process_limit"].as_u64().unwrap() > 2048);
    assert_eq!(control_resources(512).unwrap()["cpu_cores"], 8);
    assert!(control_resources(0).is_err());
    assert!(control_resources(u64::MAX).is_err());
}

#[test]
fn scoring_tmpfs_does_not_duplicate_the_task_memory_budget() {
    let baseline = control_resources(1).unwrap()["memory_bytes"]
        .as_u64()
        .unwrap();
    let disk = 32 * 1024 * 1024 * 1024;
    assert_eq!(
        control_resources_with_workspace(1, disk).unwrap()["memory_bytes"],
        baseline
    );
    assert!(control_resources_with_workspace(1, 0).is_err());
    assert_eq!(
        control_resources_with_workspace(1, u64::MAX).unwrap()["memory_bytes"],
        baseline
    );
}
