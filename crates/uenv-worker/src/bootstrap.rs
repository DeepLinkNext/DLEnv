//! Bootstrap for fixed Worker services and their resource isolation.
//! The caller supplies an exclusively delegated cgroup, never a node-wide root.
use serde_json::{Value, json};
use std::fs;
use std::path::{Path, PathBuf};
use uenv_contracts::{ControlError, Result};

/// Budget the daemon and component hosts separately from task execution quotas.
/// Each slot can host Agent, Environment, Tool and Scorer RPC processes.
pub fn control_resources(capacity: u64) -> Result<Value> {
    if capacity == 0 {
        return Err(ControlError::new("INVALID_WORKER_CAPACITY"));
    }
    let memory = capacity
        .checked_mul(96 * 1024 * 1024)
        .and_then(|v| v.checked_add(512 * 1024 * 1024))
        .ok_or_else(|| ControlError::new("INVALID_WORKER_CAPACITY"))?;
    let processes = capacity
        .checked_mul(32)
        .and_then(|v| v.checked_add(128))
        .ok_or_else(|| ControlError::new("INVALID_WORKER_CAPACITY"))?;
    Ok(json!({
        "cpu_cores": capacity.div_ceil(8).clamp(1, 8),
        "memory_bytes": memory.max(1024 * 1024 * 1024),
        "process_limit": processes,
    }))
}

/// Compatibility with installed launchers passing a workspace quota.
/// Workspace pages belong to task memory, never a second daemon reservation.
pub fn control_resources_with_workspace(capacity: u64, disk_bytes: u64) -> Result<Value> {
    if disk_bytes == 0 {
        return Err(ControlError::new("INVALID_WORKER_CAPACITY"));
    }
    control_resources(capacity)
}

/// Use the production driver, quotas and cleanup before advertising tutorial.
pub fn probe_runtime(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    probe_container_engines(settings)?;
    probe(settings, true, &|| Ok(90_000))
}

/// Validate selected role imports before advertising any component on startup.
pub fn probe_components(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    probe_container_engines(settings)?;
    if settings.component_packages.is_empty() {
        return Ok(());
    }
    probe_components_bounded(settings, &|| Ok(90_000))
}

/// Check platform support independently of business publications.
pub fn probe_platform(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    verify_platform(settings)?;
    probe(settings, false, &|| Ok(90_000))
}
pub fn verify_platform(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    probe_container_engines(settings)?;
    for profile in settings.process_profiles.values() {
        if !profile.rootfs.is_dir()
            || !profile.bubblewrap.is_file()
            || !profile.cgroup_parent.is_dir()
        {
            return Err(ControlError::new("PROCESS_PLATFORM_UNAVAILABLE"));
        }
    }
    Ok(())
}
pub fn probe_components_bounded(
    settings: &crate::application::managed_executor::RuntimeSettings,
    remaining: &dyn Fn() -> Result<u64>,
) -> Result<()> {
    remaining()?;
    probe(settings, false, remaining)
}

fn probe_container_engines(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    for (installed, id) in [
        (settings.docker.is_some(), "backends/docker"),
        (settings.podman.is_some(), "backends/podman"),
    ] {
        if installed {
            crate::application::runtime_resources::engine(
                settings,
                &json!({"backend":{"implementation":{"id":id}}}),
            )?
            .validate_container_runtime(10000)?;
        }
    }
    Ok(())
}

/// Recover short-lived probes before startup or explicit deployment probing.
pub fn recover_probes(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    let engines = if settings.process_profiles.is_empty()
        && settings.docker.is_none()
        && settings.podman.is_none()
    {
        Vec::new()
    } else {
        vec![
            probe_engine(settings, false)?,
            probe_engine(settings, true)?,
        ]
    };
    uenv_runtime::backends::LinuxBackend::recover_probes(engines, &settings.session_directory)
}

fn probe_engine(
    settings: &crate::application::managed_executor::RuntimeSettings,
    network: bool,
) -> Result<uenv_runtime::backends::Engine> {
    let profile = if settings.process_profiles.is_empty() {
        None
    } else {
        Some(settings.default_process()?.1.clone())
    }
    .or_else(|| {
        settings.docker.as_ref().map(|driver| {
            crate::application::managed_executor::ProcessProfile {
                rootfs: settings.platform_rootfs.clone(),
                bubblewrap: driver.bubblewrap.clone(),
                cgroup_parent: driver.cgroup_parent.clone(),
            }
        })
    })
    .or_else(|| {
        settings.podman.as_ref().map(|driver| {
            crate::application::managed_executor::ProcessProfile {
                rootfs: settings.platform_rootfs.clone(),
                bubblewrap: driver.bubblewrap.clone(),
                cgroup_parent: driver.cgroup_parent.clone(),
            }
        })
    })
    .ok_or_else(|| ControlError::new("COMPONENT_PROBE_ISOLATION_REQUIRED"))?;
    Ok(uenv_runtime::backends::Engine::Process {
        profile_id: "tutorial".into(),
        rootfs: if network {
            profile.rootfs
        } else {
            settings.platform_rootfs.clone()
        },
        bubblewrap: profile.bubblewrap,
        cgroup_parent: profile.cgroup_parent,
    })
}

fn probe(
    settings: &crate::application::managed_executor::RuntimeSettings,
    network: bool,
    remaining: &dyn Fn() -> Result<u64>,
) -> Result<()> {
    crate::application::package_installation::verified_packages(
        &settings.platform_rootfs,
        &settings.component_packages,
    )?;
    use uenv_runtime::backends::LinuxBackend;
    use uenv_runtime::ports::Backend;
    let mut backend = LinuxBackend::for_probe(
        probe_engine(settings, network)?,
        &settings.session_directory,
    )?;
    let result = (|| {
        backend.open(&json!({"implementation":{"id":"backends/process"},
            "resources":{"cpu_cores":1,"memory_bytes":536870912,"process_limit":64,"disk_bytes":16777216}}), None, true, remaining()?.min(90000))?;
        let mut program = "import pathlib,socket; import uenv.worker.task_host,mcp,uvicorn; from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); p=pathlib.Path('/workspace/deployment-probe'); p.write_text('ok'); assert p.read_text()=='ok'; p.unlink()".to_owned();
        if network {
            program.push_str("; socket.getaddrinfo('pypi.org',443); s=socket.create_connection(('pypi.org',443),10); s.close()");
        }
        let output = backend.execute(
            &[
                "/usr/bin/env".into(),
                "PYTHONPATH=/opt/uenv/python".into(),
                settings.role_python.clone(),
                "-c".into(),
                program,
            ],
            remaining()?.min(90000),
        )?;
        if output.exit_code != 0 {
            eprintln!("Runtime probe: {}", String::from_utf8_lossy(&output.stderr));
            return Err(ControlError::new("RUNTIME_PROBE_FAILED"));
        }
        // Each release gets its own interpreter, as in production role loading.
        // This also prevents one wheel's imports from masking another wheel.
        for package in &settings.component_packages {
            // Selected code and the platform SDK live in the staged platform
            // rootfs, not necessarily in the task's native Process image.
            let mut command = backend.role_command("environment",
                &settings.platform_rootfs, &package.directory, &[
                settings.role_python.clone(), "-I".into(), "-S".into(), "-c".into(),
                "import json,sys; sys.path.insert(0,'/opt/uenv/python'); from uenv.sdk.package_release import load_release; load_release(sys.argv[1],json.loads(sys.argv[2]))".into(),
                package.directory.to_string_lossy().into_owned(),
                package.component.to_string(),
            ], "{}", remaining()?.min(90000))?;
            let output = uenv_runtime::process::run_checked(
                &mut command,
                remaining()?.min(90000),
                1024 * 1024,
                || remaining().map(|_| ()),
            )?;
            if output.exit_code != 0 {
                eprintln!(
                    "Component probe {}: {}",
                    package.component,
                    String::from_utf8_lossy(&output.stderr)
                );
                return Err(ControlError::new("COMPONENT_ROLE_LOAD_FAILED"));
            }
        }
        backend.freeze(remaining()?.min(10000))?;
        Ok(())
    })();
    let cleanup = backend.close();
    result.and(cleanup)
}

fn error() -> ControlError {
    ControlError::new("WORKER_CGROUP_DELEGATION_REQUIRED")
}

pub fn current() -> Result<PathBuf> {
    let membership = fs::read_to_string("/proc/self/cgroup").map_err(|_| error())?;
    let relative = membership
        .lines()
        .find_map(|line| line.strip_prefix("0::"))
        .ok_or_else(error)?;
    if !relative.starts_with('/') || relative.split('/').any(|part| part == "..") {
        return Err(error());
    }
    Ok(Path::new("/sys/fs/cgroup").join(relative.trim_start_matches('/')))
}

fn set_quota(group: &Path, resources: &Value) -> Result<()> {
    let cpu = resources["cpu_cores"]
        .as_f64()
        .filter(|cpu| cpu.is_finite() && *cpu > 0.0)
        .ok_or_else(error)?;
    fs::write(
        group.join("cpu.max"),
        format!("{} 100000", (cpu * 100000.0).ceil() as u64),
    )
    .map_err(|_| error())?;
    for (file, key) in [
        ("memory.max", "memory_bytes"),
        ("pids.max", "process_limit"),
    ] {
        let value = resources[key]
            .as_u64()
            .filter(|value| *value > 0)
            .ok_or_else(error)?;
        fs::write(group.join(file), value.to_string()).map_err(|_| error())?;
    }
    fs::write(group.join("memory.swap.max"), "0").map_err(|_| error())
}

pub fn initialize(root: &Path, control: &Value, capacity: &Value) -> Result<PathBuf> {
    let processes = fs::read_to_string(root.join("cgroup.procs")).map_err(|_| error())?;
    let pid = std::process::id().to_string();
    if !processes.lines().any(|line| line == pid) {
        return Err(error());
    }
    let controllers = fs::read_to_string(root.join("cgroup.controllers")).map_err(|_| error())?;
    if ["cpu", "memory", "pids"]
        .iter()
        .any(|name| !controllers.split_whitespace().any(|value| value == *name))
    {
        return Err(error());
    }
    let daemon = root.join("daemon");
    let tasks = root.join("tasks");
    fs::create_dir_all(&daemon).map_err(|_| error())?;
    fs::create_dir_all(&tasks).map_err(|_| error())?;
    // Worker control processes share the control budget, separate from tasks.
    for pid in processes.lines() {
        if let Err(cause) = fs::write(daemon.join("cgroup.procs"), pid)
            && cause.raw_os_error() != Some(3)
        {
            return Err(error());
        } // An already-exited PID needs no migration.
    }
    fs::write(root.join("cgroup.subtree_control"), "+cpu +memory +pids").map_err(|_| error())?;
    set_quota(&daemon, control)?;
    set_quota(&tasks, capacity)?;
    fs::write(tasks.join("cgroup.subtree_control"), "+cpu +memory +pids").map_err(|_| error())?;
    if controllers.split_whitespace().any(|name| name == "io")
        && fs::write(root.join("cgroup.subtree_control"), "+io").is_ok()
    {
        let _ = fs::write(tasks.join("cgroup.subtree_control"), "+io");
    }
    Ok(tasks)
}

pub fn bind_runtime(config: &mut Value, tasks: &Path) -> Result<()> {
    let runtime = config["runtime"].as_object_mut().ok_or_else(error)?;
    if let Some(profiles) = runtime.get_mut("process_profiles") {
        for profile in profiles.as_object_mut().ok_or_else(error)?.values_mut() {
            profile
                .as_object_mut()
                .ok_or_else(error)?
                .insert("cgroup_parent".into(), json!(tasks));
        }
    }
    for engine in ["docker", "podman"] {
        if let Some(container) = runtime.get_mut(engine).filter(|value| !value.is_null()) {
            container
                .as_object_mut()
                .ok_or_else(error)?
                .insert("cgroup_parent".into(), json!(tasks));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn component_probe_checks_container_engine_even_without_packages() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempfile::tempdir().unwrap();
        let engine = root.path().join("engine");
        fs::write(&engine, "#!/bin/sh\nprintf 'systemd\\n'\n").unwrap();
        fs::set_permissions(&engine, fs::Permissions::from_mode(0o700)).unwrap();
        let mut settings: crate::application::managed_executor::RuntimeSettings = serde_json::from_value(json!({
            "python":"/missing/python", "role_python":"/missing/python", "platform_rootfs":"/missing/root",
            "session_directory":root.path(), "process_profiles":{},
            "docker":{"executable":engine,"socket":root.path().join("socket"),"bubblewrap":"/missing/bwrap","cgroup_parent":root.path()},
        })).unwrap();
        assert_eq!(
            probe_components(&settings).unwrap_err().code,
            "CONTAINER_CGROUP_DRIVER_UNSUPPORTED"
        );
        assert_eq!(
            probe_runtime(&settings).unwrap_err().code,
            "CONTAINER_CGROUP_DRIVER_UNSUPPORTED"
        );
        fs::write(&engine, "#!/bin/sh\nprintf 'cgroupfs\\n'\n").unwrap();
        probe_components(&settings).unwrap();
        settings.docker = None;
        probe_components(&settings).unwrap();
    }

    #[test]
    #[ignore = "requires this test process to run in an exclusively delegated Linux cgroup"]
    fn real_delegation_applies_control_and_task_quotas() {
        let root = current().unwrap();
        assert_eq!(
            root,
            PathBuf::from(std::env::var("UENV_CGROUP_TEST_ROOT").unwrap())
        );
        let control = json!({"cpu_cores":1,"memory_bytes":268435456,"process_limit":64});
        let capacity = json!({"cpu_cores":2,"memory_bytes":536870912,"process_limit":128});
        let tasks = initialize(&root, &control, &capacity).unwrap();
        assert_eq!(current().unwrap(), root.join("daemon"));
        assert_eq!(
            fs::read_to_string(root.join("daemon/cpu.max"))
                .unwrap()
                .trim(),
            "100000 100000"
        );
        assert_eq!(
            fs::read_to_string(tasks.join("cpu.max")).unwrap().trim(),
            "200000 100000"
        );
        assert_eq!(
            fs::read_to_string(tasks.join("memory.max")).unwrap().trim(),
            "536870912"
        );
        assert_eq!(
            fs::read_to_string(tasks.join("pids.max")).unwrap().trim(),
            "128"
        );
        assert!(
            fs::read_to_string(tasks.join("cgroup.procs"))
                .unwrap()
                .is_empty()
        );
    }
    #[test]
    fn every_installed_backend_uses_the_same_delegation() {
        let mut config = json!({"runtime":{"process_profiles":{"a":{"rootfs":"/a"},"b":{"rootfs":"/b"}},"docker":{},"podman":{}}});
        bind_runtime(&mut config, Path::new("/owned/tasks")).unwrap();
        for value in config["runtime"]["process_profiles"]
            .as_object()
            .unwrap()
            .values()
            .chain([&config["runtime"]["docker"], &config["runtime"]["podman"]])
        {
            assert_eq!(value["cgroup_parent"], "/owned/tasks");
        }
    }
    #[test]
    fn unrelated_cgroup_is_rejected_before_mutation() {
        let root = tempfile::tempdir().unwrap();
        fs::write(root.path().join("cgroup.procs"), "0\n").unwrap();
        assert!(initialize(root.path(), &json!({}), &json!({})).is_err());
        assert!(!root.path().join("daemon").exists());
    }
}
