#![cfg(target_os = "linux")]
use serde_json::json;
use std::path::Path;
use std::path::PathBuf;
use std::process::Command;
use uenv_runtime::backends::Engine;
use uenv_runtime::backends::HostIsolation;
use uenv_runtime::backends::LinuxBackend;
use uenv_runtime::ports::Backend;
use uenv_runtime::process::run;

fn shell(script: &str) -> Vec<String> {
    vec!["/bin/sh".into(), "-c".into(), script.into()]
}

#[test]
fn process_supervisor_enforces_timeout_and_output_bound() {
    let mut cmd = Command::new("/bin/sh");
    cmd.args(["-c", "sleep 30 & wait"]);
    let start = std::time::Instant::now();
    assert_eq!(
        run(&mut cmd, 100, 4096).unwrap_err().code,
        "PROCESS_TIMEOUT"
    );
    assert!(start.elapsed().as_secs() < 3);
    let mut cmd = Command::new("/bin/sh");
    cmd.args([
        "-c",
        "while true; do printf 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'; done",
    ]);
    assert_eq!(
        run(&mut cmd, 3000, 4096).unwrap_err().code,
        "PROCESS_OUTPUT_LIMIT"
    );
}

fn real_fixture(
    online: bool,
) -> (
    PathBuf,
    String,
    LinuxBackend,
    serde_json::Value,
    Option<serde_json::Value>,
) {
    let base =
        PathBuf::from(std::env::var("UENV_BACKEND_TEST_ROOT").expect("explicit test directory"));
    let mode = std::env::var("UENV_BACKEND_TEST_ENGINE").unwrap_or("process".into());
    let (engine, id, runtime) = match mode.as_str() {
        "process" => (
            Engine::Process {
                profile_id: "test".into(),
                rootfs: base.join(if online { "rootfs-python" } else { "rootfs" }),
                bubblewrap: base.join("tools/usr/bin/bwrap"),
                cgroup_parent: PathBuf::from(
                    std::env::var("UENV_BACKEND_TEST_CGROUP")
                        .expect("dedicated delegated test cgroup"),
                ),
            },
            "backends/process",
            None,
        ),
        "docker" => (
            Engine::Docker {
                executable: std::env::var_os("UENV_TEST_TOOLS_ROOT")
                    .map(PathBuf::from)
                    .unwrap_or_else(|| base.join("../.tools"))
                    .join("docker/docker"),
                socket: base.join("dkr/docker.sock"),
                isolation: HostIsolation {
                    bubblewrap: base.join("tools/usr/bin/bwrap"),
                    cgroup_parent: std::env::var("UENV_BACKEND_TEST_CGROUP")
                        .expect("dedicated delegated test cgroup")
                        .into(),
                },
            },
            "backends/docker",
            Some(json!({"image":std::env::var("UENV_BACKEND_TEST_IMAGE").unwrap()})),
        ),
        "podman" => (
            Engine::Podman {
                executable: base.join("pdm/podman"),
                isolation: HostIsolation {
                    bubblewrap: base.join("tools/usr/bin/bwrap"),
                    cgroup_parent: std::env::var("UENV_BACKEND_TEST_CGROUP")
                        .expect("dedicated delegated test cgroup")
                        .into(),
                },
            },
            "backends/podman",
            Some(json!({"image":std::env::var("UENV_BACKEND_TEST_IMAGE").unwrap()})),
        ),
        _ => panic!("unknown engine"),
    };
    // Container clients also run inside the task's resource group; allow their
    // runtime threads while retaining the smaller Process-specific limit test.
    let (memory, pids) = if mode == "process" {
        (134217728_u64, 24)
    } else {
        (2147483648_u64, 128)
    };
    let spec = json!({"implementation":{"id":id},
        "resources":{"cpu_cores":0.5,"memory_bytes":memory,"process_limit":pids,"disk_bytes":4194304}});
    let session_parent = base.join(if mode == "docker" {
        "docker-sessions"
    } else {
        "sessions"
    });
    let mut backend = LinuxBackend::new(engine, &session_parent).unwrap();
    if let Some(path) = std::env::var_os("UENV_BACKEND_TEST_PREPARED_IMAGES") {
        let archives = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        backend = backend.with_prepared_images(archives);
    }
    (base, mode, backend, spec, runtime)
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn startup_probe_checks_actual_workspace_and_cleans_failed_attempts() {
    for outcome in ["ready", "wrong_workspace", "timeout", "cancelled"] {
        let (base, mode, mut backend, spec, runtime) = real_fixture(false);
        let result = backend.open_with_workspace_probe(
            &spec,
            runtime.as_ref(),
            false,
            10000,
            None,
            |backend, _, ms| {
                let argv = match outcome {
                    "ready" => shell("cat /workspace/.uenv-mount-owner"),
                    "wrong_workspace" => shell("printf other-attempt"),
                    _ => shell("sleep 30"),
                };
                let mut command = backend.role_command(
                    "agent",
                    &base.join("rootfs"),
                    Path::new("/packages/test"),
                    &argv,
                    "{}",
                    ms,
                )?;
                if outcome == "cancelled" {
                    use uenv_runtime::rpc::{RpcCancellation, RpcProcess};
                    let cancel = RpcCancellation::default();
                    let process =
                        RpcProcess::spawn_with_cancellation(&mut command, cancel.clone())?;
                    let trigger = std::thread::spawn(move || {
                        std::thread::sleep(std::time::Duration::from_millis(50));
                        cancel.cancel();
                    });
                    let result = process.call("host.workspace_probe", json!({}), ms);
                    trigger.join().unwrap();
                    process.close();
                    return result.map(|_| Vec::new());
                }
                let output = run(
                    &mut command,
                    if outcome == "timeout" { 100 } else { ms },
                    4096,
                )?;
                assert_eq!(output.exit_code, 0);
                Ok(output.stdout)
            },
        );
        match outcome {
            "ready" => {
                let session = result.unwrap();
                let parent = base.join(if mode == "docker" {
                    "docker-sessions"
                } else {
                    "sessions"
                });
                assert!(
                    !parent
                        .join(session["session_id"].as_str().unwrap())
                        .join("workspace/.uenv-mount-owner")
                        .exists()
                );
            }
            "wrong_workspace" => {
                assert_eq!(result.unwrap_err().code, "BACKEND_WORKSPACE_NOT_VISIBLE")
            }
            "cancelled" => assert_eq!(result.unwrap_err().code, "EPISODE_CANCELLED"),
            _ => assert_eq!(result.unwrap_err().code, "PROCESS_TIMEOUT"),
        }
        backend.close().unwrap();
        backend.close().unwrap();
        let parent = base.join(if mode == "docker" {
            "docker-sessions"
        } else {
            "sessions"
        });
        assert_eq!(std::fs::read_dir(parent).unwrap().count(), 0);
    }
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn grading_files_are_private_bounded_and_cleaned_on_failure() {
    let (base, mode, mut backend, mut spec, runtime) = real_fixture(false);
    spec["resources"]["disk_bytes"] = json!(128 * 1024 * 1024);
    let session = backend.open(&spec, runtime.as_ref(), false, 10000).unwrap();
    let root = base
        .join(if mode == "docker" {
            "docker-sessions"
        } else {
            "sessions"
        })
        .join(session["session_id"].as_str().unwrap());
    backend.freeze(10000).unwrap();
    backend.prepare_scoring(10000).unwrap();
    let data = vec![b'x'; 256 * 1024];
    for index in 0..36 {
        backend
            .scoring_write("request.bin", index * data.len() as u64, &data, 10000)
            .unwrap();
    }
    assert_eq!(backend.scoring_read("request.bin", 0).unwrap(), data);
    backend
        .scoring_write("editable.txt", 0, b"before", 10000)
        .unwrap();
    let mut command = backend
        .role_command(
            "sandbox",
            &base.join("rootfs"),
            Path::new("/packages/test"),
            &shell("printf after >> editable.txt"),
            "{}",
            10000,
        )
        .unwrap();
    let result = run(&mut command, 10000, 4096).unwrap();
    assert_eq!(
        result.exit_code,
        0,
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        backend.scoring_read("editable.txt", 0).unwrap(),
        b"beforeafter"
    );

    assert!(backend.scoring_read("../workspace/secret", 0).is_err());
    std::os::unix::fs::symlink("/etc/passwd", root.join("scoring/link")).unwrap();
    assert!(backend.scoring_read("link", 0).is_err());
    backend.close_scoring().unwrap();
    assert!(!root.join("scoring").exists());
    backend.prepare_scoring(10000).unwrap();
    assert!(backend.scoring_read("request.bin", 0).is_err());
    backend.close().unwrap();
    assert!(!root.exists());
}

/// Opt-in: uses only the administrator supplied independent session directory,
/// a curated test rootfs and delegated cgroup parent. No production services.
#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn real_backends_isolate_files_network_processes_and_freeze() {
    let (base, mode, mut backend, spec, runtime) = real_fixture(false);
    let session_parent = base.join(if mode == "docker" {
        "docker-sessions"
    } else {
        "sessions"
    });
    let command_timeout = if mode == "podman" { 10000 } else { 3000 };
    let sentinel = base.join("host-private-sentinel");
    std::fs::write(&sentinel, "test-only, not a real secret").unwrap();
    let session = backend.open(&spec, runtime.as_ref(), false, 10000).unwrap();
    let thread_probe = shell(
        "test \"$OMP_NUM_THREADS:$OPENBLAS_NUM_THREADS:$MKL_NUM_THREADS:$NUMEXPR_NUM_THREADS\" = 1:1:1:1",
    );
    let output = backend.execute(&thread_probe, command_timeout).unwrap();
    assert_eq!(output.exit_code, 0);
    let mut role = backend
        .role_command(
            "agent",
            &base.join("rootfs"),
            Path::new("/packages/test"),
            &thread_probe,
            "{}",
            command_timeout,
        )
        .unwrap();
    assert_eq!(run(&mut role, command_timeout, 4096).unwrap().exit_code, 0);
    if mode == "process" {
        let group = PathBuf::from(
            std::env::var("UENV_BACKEND_TEST_CGROUP").expect("dedicated delegated test cgroup"),
        )
        .join(session["session_id"].as_str().unwrap());
        for (field, expected) in [
            ("cpu.max", "50000 100000"),
            ("memory.max", "134217728"),
            ("memory.swap.max", "0"),
            ("pids.max", "24"),
        ] {
            assert_eq!(
                std::fs::read_to_string(group.join(field)).unwrap().trim(),
                expected
            );
        }
    }
    if mode == "process" {
        let probe = shell(
            "set -e; test \"$HOME\" = /tmp; test \"$XDG_CACHE_HOME\" = /tmp/cache; echo ready > \"$HOME/role-home-probe\"; cat /sys/fs/cgroup/cpu.max; cat /sys/fs/cgroup/memory.max; cat /sys/fs/cgroup/memory.swap.max; cat /sys/fs/cgroup/pids.max; test ! -e /sys/fs/cgroup/cgroup.procs; if echo max > /sys/fs/cgroup/cpu.max 2>/dev/null; then exit 1; fi",
        );
        let expected = b"50000 100000\n134217728\n0\n24\n";
        let result = backend.execute(&probe, command_timeout).unwrap();
        assert_eq!(result.exit_code, 0);
        assert_eq!(result.stdout, expected);
        for role in ["agent", "environment", "scorer"] {
            let mut command = backend
                .role_command(
                    role,
                    &base.join("rootfs"),
                    Path::new("/packages/test"),
                    &probe,
                    "{}",
                    5000,
                )
                .unwrap();
            let result = run(&mut command, 5000, 4096).unwrap();
            assert_eq!(result.exit_code, 0, "{role}: {:?}", result.stderr);
            assert_eq!(result.stdout, expected, "{role}");
        }
    }
    let home_probe = shell(
        "set -e; test \"$HOME\" = /tmp; test \"$XDG_CACHE_HOME\" = /tmp/cache; mkdir -p \"$XDG_CACHE_HOME\"; echo task-cache > \"$XDG_CACHE_HOME/probe\"; cat \"$XDG_CACHE_HOME/probe\"",
    );
    let result = backend.execute(&home_probe, command_timeout).unwrap();
    assert_eq!(result.exit_code, 0, "{:?}", result.stderr);
    assert_eq!(result.stdout, b"task-cache\n");
    // A short-lived command must never kill the Agent, Environment, Scorer
    // or trusted model transport sharing this attempt's aggregate limits.
    let mut peers = Vec::new();
    if mode == "process" {
        for role in ["agent", "environment", "scorer"] {
            let mut command = backend
                .role_command(
                    role,
                    &base.join("rootfs"),
                    Path::new("/packages/test"),
                    &shell("sleep 30"),
                    "{}",
                    5000,
                )
                .unwrap();
            command
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null());
            peers.push(command.spawn().unwrap());
        }
        peers.push(
            backend
                .managed_command(&shell("sleep 30"))
                .unwrap()
                .spawn()
                .unwrap(),
        );
    }
    let hidden = backend
        .execute(
            &[
                "/bin/test".into(),
                "!".into(),
                "-e".into(),
                sentinel.to_string_lossy().into_owned(),
            ],
            command_timeout,
        )
        .unwrap();
    assert_eq!(hidden.exit_code, 0, "host files must not be visible");
    let output = backend.execute(&shell("set -e; id -u; cat /proc/self/status | grep '^CapEff:'; test ! -e /var/run/docker.sock; test ! -w /sys/fs/cgroup/cgroup.procs"), command_timeout).unwrap();
    assert_eq!(output.exit_code, 0);
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(text.starts_with("65534\n"), "{text}");
    assert!(text.contains("CapEff:\t0000000000000000"), "{text}");
    let output = backend
        .execute(&shell("cat /proc/net/route"), command_timeout)
        .unwrap();
    assert_eq!(output.exit_code, 0);
    assert_eq!(String::from_utf8(output.stdout).unwrap().lines().count(), 1);
    assert_eq!(
        backend
            .execute(
                &shell("printf candidate > answer; chmod 600 answer; ln -s answer alias"),
                command_timeout
            )
            .unwrap()
            .exit_code,
        0
    );
    assert_ne!(
        backend
            .execute(
                &shell("dd if=/dev/zero of=too-large bs=1048576 count=8 2>/dev/null"),
                command_timeout
            )
            .unwrap()
            .exit_code,
        0
    );
    backend
        .execute(&shell("rm -f too-large"), command_timeout)
        .unwrap();
    // Include namespace startup in the budget, but let the delayed child outlive
    // that budget. The marker proves the command actually ran before timeout.
    let cancellation_timeout = if mode == "process" { 1000 } else { 5000 };
    let child_delay = if mode == "process" { 3 } else { 6 };
    backend.execute(&shell(&format!("printf started > command-started; setsid sh -c 'sleep {child_delay}; echo leaked > late' >/dev/null 2>&1 & sleep 30")), cancellation_timeout).unwrap_err();
    let workspace = session_parent
        .join(session["session_id"].as_str().unwrap())
        .join("workspace");
    assert!(
        workspace.join("command-started").exists(),
        "timeout test must reach the running command, not just image creation"
    );
    std::thread::sleep(std::time::Duration::from_millis(if mode == "process" {
        3200
    } else {
        6500
    }));
    let late = backend
        .execute(&shell("test ! -e late"), command_timeout)
        .unwrap();
    assert_eq!(
        late.exit_code,
        0,
        "{}",
        String::from_utf8_lossy(&late.stderr)
    );
    for peer in &mut peers {
        assert!(
            peer.try_wait().unwrap().is_none(),
            "command cleanup killed a role"
        );
    }
    // Freezing must revoke writes in existing Environment mount namespaces,
    // not just expose a second read-only copy to the Scorer.
    let workspace = session_parent
        .join(session["session_id"].as_str().unwrap())
        .join("workspace");
    assert_eq!(
        backend
            .execute(
                &shell("dd if=/dev/zero of=occupied bs=1048576 count=1 2>/dev/null"),
                command_timeout
            )
            .unwrap()
            .exit_code,
        0
    );
    let before = std::fs::metadata(workspace.join("answer")).unwrap();
    backend.freeze(5000).unwrap();
    use std::os::unix::fs::MetadataExt;
    let after = std::fs::metadata(workspace.join("answer")).unwrap();
    assert_eq!((before.dev(), before.ino()), (after.dev(), after.ino()));
    if mode == "process" {
        let mut cmd = backend
            .role_command(
                "environment",
                &base.join("rootfs"),
                Path::new("/packages/test"),
                &shell("echo forbidden > answer"),
                "{}",
                5000,
            )
            .unwrap();
        let output = cmd.output().unwrap();
        assert!(
            !output.status.success(),
            "existing workspace must be read-only for the Environment"
        );
    }
    assert_eq!(
        backend.execute(&shell("true"), 1000).unwrap_err().code,
        "BACKEND_FROZEN"
    );
    backend.prepare_scoring(5000).unwrap();
    let mut grading = backend.role_command(
        "sandbox", &base.join("rootfs"), Path::new("/packages/test"),
        &shell("set -e; test ! -e /tmp/uenv-candidate; test ! -e /workspace/answer; dd if=/dev/zero of=within-budget bs=1048576 count=2 2>/dev/null; ! dd if=/dev/zero of=exceeds-budget bs=1048576 count=2 2>/dev/null"),
        "{}", 5000,
    ).unwrap();
    let result = run(&mut grading, 5000, 4096).unwrap();
    assert_eq!(
        result.exit_code,
        0,
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    if mode == "process" {
        let mut grading = backend
            .role_command(
                "sandbox",
                &base.join("rootfs"),
                Path::new("/packages/test"),
                &shell("sleep 30 & wait"),
                "{}",
                5000,
            )
            .unwrap();
        assert_eq!(
            run(&mut grading, 100, 4096).unwrap_err().code,
            "PROCESS_TIMEOUT"
        );
    }
    backend.close().unwrap();
    for peer in &mut peers {
        peer.wait().unwrap();
    }
    backend.close().unwrap();
}

#[test]
fn unavailable_podman_is_rejected_before_starting_resources() {
    let parent = std::env::temp_dir().join(format!("uenv-podman-admission-{}", std::process::id()));
    std::fs::create_dir(&parent).unwrap();
    {
        let mut backend = LinuxBackend::new(
            Engine::Podman {
                executable: PathBuf::from("/nonexistent/podman"),
                isolation: HostIsolation {
                    bubblewrap: "/nonexistent/bwrap".into(),
                    cgroup_parent: parent.clone(),
                },
            },
            &parent,
        )
        .unwrap();
        assert_eq!(
            backend
                .open(&json!({}), None, false, 1000)
                .unwrap_err()
                .code,
            "PODMAN_RUNTIME_UNAVAILABLE"
        );
        backend.close().unwrap();
    }
    assert_eq!(std::fs::read_dir(&parent).unwrap().count(), 0);
    std::fs::remove_dir(parent).unwrap();
}

#[test]
fn recovery_checks_owner_and_does_not_adopt_another_attempt() {
    use uenv_runtime::backends::Engine;
    use uenv_runtime::backends::LinuxBackend;
    let temp = tempfile::tempdir().unwrap();
    let sessions = temp.path().join("sessions");
    std::fs::create_dir(&sessions).unwrap();
    let groups = temp.path().join("groups");
    std::fs::create_dir(&groups).unwrap();
    let engine = || Engine::Process {
        profile_id: "test".into(),
        rootfs: temp.path().into(),
        bubblewrap: temp.path().join("bwrap"),
        cgroup_parent: groups.clone(),
    };
    let plan = serde_json::json!({"plan_digest":"original","attempt_id":1});
    let backend = LinuxBackend::for_attempt(engine(), &sessions, &plan).unwrap();
    std::mem::forget(backend);
    let directory = std::fs::read_dir(&sessions)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    let marker = directory.join("owner.json");
    let original = std::fs::read(&marker).unwrap();
    std::fs::write(&marker, b"{}").unwrap();
    assert!(LinuxBackend::recover_attempt(engine(), &sessions, &plan).is_err());
    assert!(directory.exists());
    let other = serde_json::json!({"plan_digest":"different","attempt_id":1});
    LinuxBackend::recover_attempt(engine(), &sessions, &other).unwrap();
    assert!(directory.exists());
    std::fs::write(marker, original).unwrap();
    LinuxBackend::recover_attempt(engine(), &sessions, &plan).unwrap();
    assert!(!directory.exists());
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn recovery_removes_private_grading_mount_after_interruption() {
    let base =
        PathBuf::from(std::env::var("UENV_BACKEND_TEST_ROOT").expect("explicit test directory"));
    let parent = base.join("grading-recovery");
    std::fs::create_dir_all(&parent).unwrap();
    let engine = || Engine::Process {
        profile_id: "test".into(),
        rootfs: base.join("rootfs"),
        bubblewrap: base.join("tools/usr/bin/bwrap"),
        cgroup_parent: std::env::var("UENV_BACKEND_TEST_CGROUP")
            .expect("dedicated delegated test cgroup")
            .into(),
    };
    let plan = json!({"plan_digest":"grading-recovery-test","attempt_id":1});
    let mut backend = LinuxBackend::for_attempt(engine(), &parent, &plan).unwrap();
    let spec = json!({"implementation":{"id":"backends/process"},
        "resources":{"cpu_cores":0.5,"memory_bytes":134217728,"process_limit":24,"disk_bytes":4194304}});
    backend.open(&spec, None, false, 5000).unwrap();
    backend.freeze(5000).unwrap();
    backend.prepare_scoring(5000).unwrap();
    std::mem::forget(backend);
    LinuxBackend::recover_attempt(engine(), &parent, &plan).unwrap();
    assert_eq!(std::fs::read_dir(&parent).unwrap().count(), 0);
    std::fs::remove_dir(parent).unwrap();
}

fn probe_crash_engine(base: &Path) -> Engine {
    Engine::Process {
        profile_id: "probe-crash-test".into(),
        rootfs: base.join("rootfs"),
        bubblewrap: base.join("tools/usr/bin/bwrap"),
        cgroup_parent: std::env::var("UENV_BACKEND_TEST_CGROUP")
            .expect("dedicated delegated test cgroup")
            .into(),
    }
}

#[test]
#[ignore = "helper subprocess for durable_probe_recovers_after_actual_sigkill"]
fn durable_probe_sigkill_child() {
    let Some(root) = std::env::var_os("UENV_PROBE_SIGKILL_CHILD") else {
        return;
    };
    let root = PathBuf::from(root);
    let base = PathBuf::from(std::env::var_os("UENV_BACKEND_TEST_ROOT").unwrap());
    let mut backend =
        LinuxBackend::for_probe(probe_crash_engine(&base), &root.join("sessions")).unwrap();
    backend.open(&json!({"implementation":{"id":"backends/process"},
        "resources":{"cpu_cores":0.5,"memory_bytes":134217728,"process_limit":24,"disk_bytes":4194304}}),
        None, false, 5000).unwrap();
    // Keep a real resource-group descendant alive when the owning Worker-like
    // process dies. Recovery must kill it, then unmount/remove the session.
    let mut process = backend
        .managed_command(&shell("sleep 120"))
        .unwrap()
        .spawn()
        .unwrap();
    let session = std::fs::read_dir(root.join("sessions"))
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .file_name();
    let group = PathBuf::from(std::env::var_os("UENV_BACKEND_TEST_CGROUP").unwrap()).join(session);
    let joined = std::time::Instant::now();
    while !std::fs::read_to_string(group.join("roles/cgroup.procs"))
        .unwrap()
        .lines()
        .any(|pid| pid == process.id().to_string())
    {
        assert!(
            joined.elapsed().as_secs() < 5,
            "descendant did not enter probe cgroup"
        );
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
    fs_write_ready(
        &root.join("ready.json"),
        &json!({"descendant_pid":process.id()}),
    );
    let _ = process.wait();
    std::thread::sleep(std::time::Duration::from_secs(120));
}

fn fs_write_ready(path: &Path, value: &serde_json::Value) {
    uenv_common::storage::write_immutable(path, &serde_json::to_vec(value).unwrap()).unwrap();
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn durable_probe_recovers_after_actual_sigkill() {
    let base = PathBuf::from(std::env::var_os("UENV_BACKEND_TEST_ROOT").expect("explicit fixture"));
    let root = tempfile::tempdir_in(&base).unwrap();
    let sessions = root.path().join("sessions");
    std::fs::create_dir(&sessions).unwrap();
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--ignored",
            "--exact",
            "durable_probe_sigkill_child",
            "--nocapture",
        ])
        .env("UENV_PROBE_SIGKILL_CHILD", root.path())
        .spawn()
        .unwrap();
    let started = std::time::Instant::now();
    let ready = root.path().join("ready.json");
    while !ready.exists() && started.elapsed().as_secs() < 15 {
        if child.try_wait().unwrap().is_some() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    if !ready.exists() {
        let _ = child.kill();
        let _ = child.wait();
        panic!("probe child did not reach the ready boundary");
    }
    let record: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&ready).unwrap()).unwrap();
    let session = std::fs::read_dir(&sessions)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    let owner: serde_json::Value =
        serde_json::from_slice(&std::fs::read(session.join("owner.json")).unwrap()).unwrap();
    assert_eq!(owner["creator"]["pid"], json!(child.id()));
    let group = PathBuf::from(std::env::var_os("UENV_BACKEND_TEST_CGROUP").unwrap())
        .join(session.file_name().unwrap());
    let mounts = std::fs::read_to_string("/proc/self/mountinfo").unwrap();
    assert!(mounts.contains(session.join("workspace").to_str().unwrap()));
    assert!(group.is_dir());
    println!(
        "{}",
        json!({"phase":"before_sigkill", "owner":owner,
        "cgroup":group, "descendant_pid":record["descendant_pid"],
        "cgroup_events":std::fs::read_to_string(group.join("cgroup.events")).unwrap()})
    );
    LinuxBackend::recover_probes(vec![probe_crash_engine(&base)], &sessions).unwrap();
    assert!(session.exists(), "live creator must never be collected");
    child.kill().unwrap();
    child.wait().unwrap();
    LinuxBackend::recover_probes(vec![probe_crash_engine(&base)], &sessions).unwrap();
    assert_eq!(std::fs::read_dir(&sessions).unwrap().count(), 0);
    assert!(!group.exists());
    assert!(
        !std::fs::read_to_string("/proc/self/mountinfo")
            .unwrap()
            .contains(session.to_str().unwrap())
    );
    let descendant = record["descendant_pid"].as_u64().unwrap();
    if let Ok(stat) = std::fs::read_to_string(format!("/proc/{descendant}/stat")) {
        // A zombie can await its host init reaper but cannot retain resources.
        assert_eq!(
            stat.rsplit_once(") ").unwrap().1.split_whitespace().next(),
            Some("Z")
        );
    }
    println!(
        "{}",
        json!({"phase":"recovered", "sessions_remaining":0,
        "cgroup_exists":group.exists(), "session_mounts_remaining":0})
    );
}

/// TCP/UDP on ephemeral non-web ports prove this is full connectivity, rather
/// than an HTTP proxy. The only listeners belong to this test and are joined.
#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test directory"]
fn real_backends_unrestricted_network_preserves_role_and_file_boundaries() {
    use std::io::Read;
    use std::io::Write;
    use std::net::TcpListener;
    use std::net::UdpSocket;
    use std::time::Duration;
    let (base, _, mut backend, spec, runtime) = real_fixture(true);
    let sentinel = tempfile::NamedTempFile::new_in(&base).unwrap();
    let sentinel_path = serde_json::to_string(&sentinel.path()).unwrap();
    backend.open(&spec, runtime.as_ref(), true, 30000).unwrap();
    let tcp = TcpListener::bind("127.0.0.1:0").unwrap();
    let udp = UdpSocket::bind("127.0.0.1:0").unwrap();
    let tcp_port = tcp.local_addr().unwrap().port();
    let udp_port = udp.local_addr().unwrap().port();
    tcp.set_nonblocking(true).unwrap();
    udp.set_read_timeout(Some(Duration::from_secs(30))).unwrap();
    let tcp_thread = std::thread::spawn(move || {
        let started = std::time::Instant::now();
        let (mut peer, _) = loop {
            match tcp.accept() {
                Ok(value) => break value,
                Err(error)
                    if error.kind() == std::io::ErrorKind::WouldBlock
                        && started.elapsed().as_secs() < 30 =>
                {
                    std::thread::sleep(Duration::from_millis(10))
                }
                Err(error) => return Err(error),
            }
        };
        peer.set_read_timeout(Some(Duration::from_secs(5)))?;
        let mut bytes = [0; 4];
        peer.read_exact(&mut bytes)?;
        if &bytes != b"uenv" {
            return Err(std::io::Error::other("unexpected test request"));
        }
        peer.write_all(b"tcp-ok")
    });
    let udp_thread = std::thread::spawn(move || {
        let mut bytes = [0; 32];
        let (count, peer) = udp.recv_from(&mut bytes)?;
        if &bytes[..count] != b"uenv" {
            return Err(std::io::Error::other("unexpected test datagram"));
        }
        udp.send_to(b"udp-ok", peer).map(|_| ())
    });
    // Use the portable Python installed in the platform rootfs; it does not
    // depend on Python or networking utilities in the task image.
    let public_test = u8::from(std::env::var("UENV_NETWORK_TEST_PUBLIC").as_deref() == Ok("1"));
    let probe = format!(
        r#"
import socket, pathlib, os
with socket.create_connection(("127.0.0.1", {tcp_port}), timeout=5) as s:
    s.sendall(b"uenv")
    assert s.recv(16) == b"tcp-ok"
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    s.settimeout(5); s.sendto(b"uenv", ("127.0.0.1", {udp_port}))
    assert s.recv(16) == b"udp-ok"
assert os.environ.get("HF_HUB_OFFLINE") != "1"
assert not pathlib.Path({sentinel_path}).exists()
assert not pathlib.Path("/var/run/docker.sock").exists()
if {public_test}:
    import ssl, urllib.request
    ctx=ssl.create_default_context(cafile="/opt/uenv/python/certifi/cacert.pem")
    with urllib.request.urlopen("https://pypi.org/simple/", context=ctx, timeout=15) as response:
        assert response.status == 200
        assert response.read(64)
    print("public-dns-https-ok")
print("tcp-udp-online-files-isolated")
"#
    );
    let argv = vec!["/opt/uenv/runtime/bin/python3".into(), "-c".into(), probe];
    let mut cmd = backend
        .role_command(
            "environment",
            &base.join("rootfs-python"),
            Path::new("/packages/test"),
            &argv,
            "{}",
            30000,
        )
        .unwrap();
    let output = run(&mut cmd, 30000, 4096);
    let tcp_result = tcp_thread.join().unwrap();
    let udp_result = udp_thread.join().unwrap();
    let output = output.unwrap();
    assert_eq!(
        output.exit_code,
        0,
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    tcp_result.unwrap();
    udp_result.unwrap();
    assert!(String::from_utf8_lossy(&output.stdout).contains("tcp-udp-online-files-isolated"));

    // Keep this listener alive: connection failure must be due to isolation,
    // not because the target listener has already closed.
    let isolation_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let isolation_port = isolation_listener.local_addr().unwrap().port();
    // Agent shares the online task environment with its local tools.
    // The private Scorer process remains offline.
    for role in ["agent", "scorer"] {
        let online = if role == "agent" { "True" } else { "False" };
        let check = format!(
            r#"
import socket
s=socket.socket(); s.settimeout(1)
assert (s.connect_ex(("127.0.0.1", {isolation_port})) == 0) == {online}
print("role-network-checked")
"#
        );
        let mut cmd = backend
            .role_command(
                role,
                &base.join("rootfs-python"),
                Path::new("/packages/test"),
                &["/opt/uenv/runtime/bin/python3".into(), "-c".into(), check],
                "{}",
                30000,
            )
            .unwrap();
        let output = run(&mut cmd, 30000, 4096).unwrap();
        assert_eq!(
            output.exit_code,
            0,
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    backend.close().unwrap();
}

#[test]
fn supervised_file_transfer_handles_large_input_and_timeout() {
    let dir = tempfile::tempdir().unwrap();
    let file = std::fs::File::create(dir.path().join("out")).unwrap();
    let bytes = vec![42; 2 * 1024 * 1024];
    let mut command = Command::new("/bin/cat");
    uenv_runtime::process::write_to_file(&mut command, file, &bytes, 10000).unwrap();
    assert_eq!(std::fs::read(dir.path().join("out")).unwrap(), bytes);
    let mut command = Command::new("/bin/sh");
    command.args(["-c", "sleep 30"]);
    let file = std::fs::File::create(dir.path().join("blocked")).unwrap();
    assert_eq!(
        uenv_runtime::process::write_to_file(&mut command, file, &bytes, 50)
            .unwrap_err()
            .code,
        "PROCESS_TIMEOUT"
    );
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test cgroup"]
fn workspace_restore_and_scoring_pages_share_attempt_memory() {
    let (base, mode, mut backend, mut spec, runtime) = real_fixture(false);
    spec["resources"]["disk_bytes"] = json!(64 * 1024 * 1024);
    let session = backend.open(&spec, runtime.as_ref(), false, 10000).unwrap();
    let root = base
        .join(if mode == "docker" {
            "docker-sessions"
        } else {
            "sessions"
        })
        .join(session["session_id"].as_str().unwrap());
    let cgroup = PathBuf::from(std::env::var("UENV_BACKEND_TEST_CGROUP").unwrap())
        .join(session["session_id"].as_str().unwrap());
    let shmem = || -> u64 {
        std::fs::read_to_string(cgroup.join("memory.stat"))
            .unwrap()
            .lines()
            .find_map(|line| line.strip_prefix("shmem ").map(|n| n.parse().unwrap()))
            .unwrap()
    };
    let baseline = shmem();
    // Actual backend execution writes the ordinary workspace.
    let result = backend
        .execute(
            &[
                "/usr/bin/python3".into(),
                "-c".into(),
                "open('/workspace/task.bin', 'wb').write(b'x' * (4 * 1024 * 1024))".into(),
            ],
            10000,
        )
        .unwrap();
    assert_eq!(result.exit_code, 0);
    assert!(shmem() >= baseline + 4 * 1024 * 1024);
    let archive_root = tempfile::tempdir().unwrap();
    std::fs::write(
        archive_root.path().join("restored.bin"),
        vec![42; 4 * 1024 * 1024],
    )
    .unwrap();
    let mut snapshot_files = uenv_common::test_support::MemoryFileStore::default();
    let snapshot = uenv_runtime::checkpoint::snapshot_directory(
        archive_root.path(),
        &mut snapshot_files,
        std::time::Instant::now() + std::time::Duration::from_secs(10),
    )
    .unwrap();
    backend
        .restore_workspace(&snapshot, &snapshot_files, 10000)
        .unwrap();
    assert!(!root.join("workspace/task.bin").exists());
    assert!(shmem() >= baseline + 4 * 1024 * 1024);
    backend.freeze(10000).unwrap();
    backend.prepare_scoring(10000).unwrap();
    let chunk = vec![17; 256 * 1024];
    for index in 0..16 {
        backend
            .scoring_write("score.bin", index * chunk.len() as u64, &chunk, 10000)
            .unwrap();
    }
    assert!(shmem() >= baseline + 8 * 1024 * 1024);
    assert_eq!(
        std::fs::metadata(root.join("scoring/score.bin"))
            .unwrap()
            .len(),
        4 * 1024 * 1024
    );
    // A late allocation after an earlier observation must appear in the final sample.
    let earlier = backend.resource_sample().unwrap()["memory_peak_bytes"]
        .as_u64()
        .unwrap();
    for index in 0..48 {
        backend
            .scoring_write("late.bin", index * chunk.len() as u64, &chunk, 10000)
            .unwrap();
    }
    backend.close().unwrap();
    let final_sample = backend.resource_sample().unwrap();
    assert!(final_sample["memory_peak_bytes"].as_u64().unwrap() >= 24 * 1024 * 1024);
    assert!(final_sample["memory_peak_bytes"].as_u64().unwrap() >= earlier);
    assert_eq!(
        final_sample["workspace_memory_accounting"],
        "task_cgroup_v1"
    );
    assert!(!cgroup.exists());
    assert!(!root.exists());
}

#[test]
#[ignore = "requires Linux sandbox tools and a dedicated test cgroup"]
fn scoring_upload_cannot_escape_task_memory_limit() {
    let (_, _, mut backend, mut spec, runtime) = real_fixture(false);
    spec["resources"]["memory_bytes"] = json!(16 * 1024 * 1024);
    spec["resources"]["disk_bytes"] = json!(64 * 1024 * 1024);
    backend.open(&spec, runtime.as_ref(), false, 10000).unwrap();
    backend.freeze(10000).unwrap();
    backend.prepare_scoring(10000).unwrap();
    let bytes = vec![0; 256 * 1024];
    let mut rejected = false;
    for index in 0..128 {
        if backend
            .scoring_write("bounded.bin", index * bytes.len() as u64, &bytes, 10000)
            .is_err()
        {
            rejected = true;
            break;
        }
    }
    assert!(
        rejected,
        "32 MiB of uploaded files must not fit into 16 MiB of task RAM"
    );
    backend.close().unwrap();
    assert_eq!(backend.resource_sample().unwrap()["oom_killed"], true);
}
