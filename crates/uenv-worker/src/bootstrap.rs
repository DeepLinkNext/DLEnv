//! Deployment bootstrap shared by managed systemd units and Worker containers.
//! The caller supplies an exclusively delegated cgroup, never a node-wide root.
use serde_json::{Value, json};
use std::fs;
use std::path::{Path, PathBuf};
use uenv_contracts::{ControlError, Result};

/// Describe drivers compiled into this exact executable. Exporting metadata is
/// not a readiness claim: the installer selects and probes configured drivers.
pub fn backend_index(binary: &Path, names: &[&str]) -> Result<Value> {
    use sha2::{Digest, Sha256};
    use std::io::Read;
    let mut file =
        fs::File::open(binary).map_err(|_| ControlError::new("BACKEND_BINARY_UNREADABLE"))?;
    let mut hash = Sha256::new();
    let mut buffer = [0u8; 65536];
    loop {
        let size = file
            .read(&mut buffer)
            .map_err(|_| ControlError::new("BACKEND_BINARY_UNREADABLE"))?;
        if size == 0 {
            break;
        }
        hash.update(&buffer[..size]);
    }
    let digest = format!("sha256:{:x}", hash.finalize());
    let selected = if names.is_empty() {
        vec!["process", "docker", "podman"]
    } else {
        names.to_vec()
    };
    let mut components = Vec::new();
    for name in selected {
        if !["process", "docker", "podman"].contains(&name)
            || components
                .iter()
                .any(|c: &uenv_common::catalog::ComponentMetadata| {
                    c.component["id"] == format!("backends/{name}")
                })
        {
            return Err(ControlError::new("INVALID_BACKEND_SELECTION"));
        }
        let schema = if name == "process" {
            "ProcessBackendConfig"
        } else {
            "ContainerBackendConfig"
        };
        components.push(uenv_common::catalog::ComponentMetadata {
            component: json!({"id":format!("backends/{name}"),"version":uenv_runtime::backends::BACKEND_VERSION,"digest":digest}),
            roles: ["backend".into()].into(),
            role_config_schemas: [("backend".into(), format!("uenv://schemas/vnext/{schema}"))].into(),
            required_capabilities: Default::default(), task_schemas: Default::default(),
            private_schemas: Default::default(), tool: None,
            requires_internet_access: false, supports_internet_access: true,
        });
    }
    Ok(json!({"components":components,"schemas":[],"agent_profiles":[],"datasets":[]}))
}

/// Use the production driver, quotas and cleanup before advertising tutorial.
pub fn probe_runtime(
    settings: &crate::application::managed_executor::RuntimeSettings,
) -> Result<()> {
    crate::application::package_installation::verified_packages(
        &settings.platform_rootfs,
        &settings.component_packages,
    )?;
    use uenv_runtime::backends::{Engine, LinuxBackend};
    use uenv_runtime::ports::Backend;
    let profile = settings
        .process_profiles
        .get("tutorial")
        .ok_or_else(|| ControlError::new("TUTORIAL_PROFILE_REQUIRED"))?;
    let mut backend = LinuxBackend::new(
        Engine::Process {
            profile_id: "tutorial".into(),
            rootfs: profile.rootfs.clone(),
            bubblewrap: profile.bubblewrap.clone(),
            cgroup_parent: profile.cgroup_parent.clone(),
        },
        &settings.session_directory,
    )?;
    let result = (|| {
        backend.open(&json!({"implementation":{"id":"backends/process"},
            "config":{"data":{"runtime_profile":"tutorial"}},
            "resources":{"cpu_cores":1,"memory_bytes":536870912,"process_limit":64,"disk_bytes":16777216}}), None, true, 90000)?;
        let program = "import pathlib,socket; import uenv.worker.task_host,mcp,uvicorn; from uenv.sdk import SchemaRegistry; SchemaRegistry.bundled(); p=pathlib.Path('/workspace/deployment-probe'); p.write_text('ok'); assert p.read_text()=='ok'; p.unlink(); socket.getaddrinfo('pypi.org',443); s=socket.create_connection(('pypi.org',443),10); s.close()";
        let output = backend.execute(
            &[
                "/usr/bin/env".into(),
                "PYTHONPATH=/opt/uenv/python".into(),
                settings.role_python.clone(),
                "-c".into(),
                program.into(),
            ],
            90000,
        )?;
        if output.exit_code != 0 {
            eprintln!("Runtime probe: {}", String::from_utf8_lossy(&output.stderr));
            return Err(ControlError::new("RUNTIME_PROBE_FAILED"));
        }
        // Each release gets its own interpreter, as in production role loading.
        // This also prevents one wheel's imports from masking another wheel.
        for package in &settings.component_packages {
            let output = backend.execute(&[
                "/usr/bin/env".into(), "PYTHONPATH=/opt/uenv/python".into(),
                settings.role_python.clone(), "-S".into(), "-c".into(),
                "import json,sys; from uenv.sdk.package_release import load_release; load_release(sys.argv[1],json.loads(sys.argv[2]))".into(),
                package.directory.to_string_lossy().into_owned(),
                package.component.to_string(),
            ], 90000)?;
            if output.exit_code != 0 {
                eprintln!(
                    "Component probe {}: {}",
                    package.component,
                    String::from_utf8_lossy(&output.stderr)
                );
                return Err(ControlError::new("COMPONENT_ROLE_LOAD_FAILED"));
            }
        }
        backend.freeze(10000)?;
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
    // A container entrypoint may have started a dedicated engine. Those
    // processes belong to the control budget, not to an episode's task budget.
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
    fn exported_backend_identity_tracks_real_binary_bytes() {
        let temp = tempfile::tempdir().unwrap();
        let binary = temp.path().join("worker");
        fs::write(&binary, b"first build").unwrap();
        let first = backend_index(&binary, &["process"]).unwrap();
        let installed: uenv_common::catalog_loader::InstalledCatalog =
            serde_json::from_value(first.clone()).unwrap();
        installed.resolve().unwrap();
        assert_eq!(first["components"].as_array().unwrap().len(), 1);
        assert_eq!(
            first["components"][0]["component"]["id"],
            "backends/process"
        );
        fs::write(&binary, b"second build").unwrap();
        assert_ne!(
            first["components"][0]["component"]["digest"],
            backend_index(&binary, &["process"]).unwrap()["components"][0]["component"]["digest"]
        );
        assert!(backend_index(&binary, &["unknown"]).is_err());
        assert!(backend_index(&binary, &["process", "process"]).is_err());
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
