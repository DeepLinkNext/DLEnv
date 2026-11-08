//! Exercise RoleBackend cleanup with a live owned RPC process and a fake engine.
//! No Docker daemon, namespace, mount, or task resource is created by these tests.
use super::*;
use std::os::unix::fs::PermissionsExt;
use std::process::Command;
use std::time::{Duration, Instant};
use uenv_runtime::backends::HostIsolation;

fn fixture(wrong_owner: bool) -> (tempfile::TempDir, RoleBackend, PathBuf, PathBuf) {
    let temp = tempfile::tempdir().unwrap();
    let pid_file = temp.path().join("rpc.pid");
    let engine_log = temp.path().join("engine.log");
    let executable = temp.path().join("engine.py");
    std::fs::write(
        &executable,
        r#"#!/usr/bin/python3
import json, os, pathlib, sys
c = json.loads(pathlib.Path(__file__).with_suffix('.json').read_text())
try:
    os.kill(int(pathlib.Path(c['pid_file']).read_text()), 0)
    alive = True
except ProcessLookupError:
    alive = False
a = sys.argv[1:]
if a[:1] == ['--host']:
    a = a[2:]
with open(c['log'], 'a') as out:
    out.write(json.dumps({'operation': a[:2], 'rpc_alive': alive})+'\n')
if a[:2] == ['container', 'ls']:
    if not pathlib.Path(c['removed']).exists():
        print('b'*64)
elif a[:2] == ['container', 'inspect']:
    # Revoking the attached RPC first starts asynchronous engine exit cleanup.
    # Model its inspect failure deterministically, without a 30-second sleep.
    if not alive:
        sys.exit(23)
    print(json.dumps({'uenv.session_digest': c['owner']}))
elif a[:2] == ['rm', '-f']:
    pathlib.Path(c['removed']).write_text('removed')
else:
    sys.exit(24)
"#,
    )
    .unwrap();
    std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
    let sessions = temp.path().join("sessions");
    std::fs::create_dir(&sessions).unwrap();
    let linux = LinuxBackend::new(
        Engine::Docker {
            executable: executable.clone(),
            socket: temp.path().join("unused.sock"),
            isolation: HostIsolation {
                bubblewrap: "/unused/bwrap".into(),
                cgroup_parent: temp.path().into(),
            },
        },
        &sessions,
    )
    .unwrap();
    let root = std::fs::read_dir(&sessions)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    let session = root.file_name().unwrap().to_str().unwrap();
    let owner = uenv_contracts::digest(&json!({"root":root,"session_id":session})).unwrap();
    let name = format!("{session}-sandbox-0");
    std::fs::write(root.join(format!("create-{name}.pending")), name.as_bytes()).unwrap();
    std::fs::write(root.join(format!("create-{name}.ack")), "b".repeat(64)).unwrap();
    let removed = temp.path().join("removed");
    std::fs::write(
        executable.with_extension("json"),
        serde_json::to_vec(&json!({
            "pid_file":pid_file,"log":engine_log,"removed":removed,
            "owner":if wrong_owner { "another-attempt".to_owned() } else { owner }
        }))
        .unwrap(),
    )
    .unwrap();
    let mut command = Command::new("/bin/sh");
    command
        .args(["-c", "echo $$ > \"$1\"; exec sleep 60", "role-close-test"])
        .arg(&pid_file);
    let process = RpcProcess::spawn(&mut command).unwrap();
    let deadline = Instant::now() + Duration::from_secs(2);
    while !pid_file.exists() {
        assert!(Instant::now() < deadline, "owned RPC process did not start");
        std::thread::sleep(Duration::from_millis(5));
    }
    let settings: RuntimeSettings = serde_json::from_value(json!({
        "python":"/unused/python","role_python":"/unused/python",
        "platform_rootfs":"/unused/rootfs","session_directory":sessions,
        "process_profiles":{}
    }))
    .unwrap();
    let shared: Rc<RefCell<dyn FileStore>> = Rc::new(RefCell::new(
        LocalFileStore::open(&temp.path().join("files")).unwrap(),
    ));
    let role = RoleBackend {
        backend: linux,
        files_root: temp.path().join("files"),
        settings,
        bootstrap: json!({}),
        slots: BTreeMap::new(),
        cancel: RpcCancellation::default(),
        files: shared,
        scoring_process: Some(process),
        scoring_session_id: 1,
        runtime: None,
        companion: None,
        companion_tools: vec![],
    };
    (temp, role, pid_file, engine_log)
}

fn assert_rpc_reaped(pid_file: &Path) {
    let pid = std::fs::read_to_string(pid_file).unwrap();
    assert!(
        !Path::new("/proc").join(pid.trim()).exists(),
        "owned RPC child leaked"
    );
}

fn assert_owner_checked_while_rpc_alive(log: &Path) {
    let events: Vec<Value> = std::fs::read_to_string(log)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let inspections: Vec<_> = events
        .iter()
        .filter(|e| e["operation"] == json!(["container", "inspect"]))
        .collect();
    assert!(!inspections.is_empty());
    assert!(inspections.iter().all(|e| e["rpc_alive"] == true));
}

#[test]
fn scoring_close_checks_owner_before_revoking_rpc() {
    let (temp, mut role, pid, log) = fixture(false);
    role.scoring_sandbox(&ScoringSandboxRequest::Close { session_id: 1 }, 1000)
        .unwrap();
    assert!(temp.path().join("removed").exists());
    assert_owner_checked_while_rpc_alive(&log);
    assert_rpc_reaped(&pid);
}

#[test]
fn scoring_close_preserves_owner_error_and_reaps_rpc() {
    let (temp, mut role, pid, log) = fixture(true);
    let error = role
        .scoring_sandbox(&ScoringSandboxRequest::Close { session_id: 1 }, 1000)
        .unwrap_err();
    assert_eq!(error.code, "CONTAINER_OWNER_MISMATCH");
    assert!(
        !temp.path().join("removed").exists(),
        "must not delete another owner's container"
    );
    assert_owner_checked_while_rpc_alive(&log);
    assert_rpc_reaped(&pid);
}

#[test]
fn attempt_close_removes_owned_resources_before_revoking_rpc() {
    let (temp, mut role, pid, log) = fixture(false);
    role.close().unwrap();
    assert!(temp.path().join("removed").exists());
    assert_owner_checked_while_rpc_alive(&log);
    assert_rpc_reaped(&pid);
}
