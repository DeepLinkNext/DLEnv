use uenv_worker::bootstrap::control_resources;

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
