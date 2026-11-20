//! Worker-local Docker instance session for `instance_interaction`.
//!
//! Opens, executes, transfers files, and closes containers on the Worker host.
//! Does not call an external env-gateway control plane.

use crate::backends::{Engine, HostIsolation, LinuxBackend};
use crate::ports::Backend;
use serde_json::{Value, json};
use std::path::PathBuf;
use std::process::Command;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use uenv_contracts::{ControlError, Result};

use crate::env_gateway::{
    InstanceHandle, InstanceSessionBackend, command_from_argv, normalize_exec_response,
};

/// Upload body ceiling at the Docker write boundary. REST disables Axum's body
/// limit; gRPC uses the same 4 GiB operational ceiling. True "unlimited" is
/// unsafe (unbounded memory for base64 JSON + container stdin).
const MAX_BODY: usize = 4 * 1024 * 1024 * 1024;
const OUTPUT_LIMIT: usize = 2 * 1024 * 1024;

#[derive(Clone)]
pub struct LocalDockerConfig {
    pub executable: PathBuf,
    pub socket: PathBuf,
    pub isolation: HostIsolation,
    pub session_directory: PathBuf,
    /// Docker network for `network_policy=internet` instances. Empty uses
    /// engine default name `bridge` (may be unavailable when daemon sets
    /// `bridge: none`).
    pub internet_network: String,
}

pub struct LocalDockerClient {
    config: LocalDockerConfig,
    plan: Value,
    backend: Mutex<Option<LinuxBackend>>,
    cancelled: AtomicBool,
    started: Instant,
}

impl LocalDockerClient {
    pub fn new(config: LocalDockerConfig, plan: Value) -> Self {
        Self {
            config,
            plan,
            backend: Mutex::new(None),
            cancelled: AtomicBool::new(false),
            started: Instant::now(),
        }
    }

    fn engine(&self) -> Engine {
        Engine::Docker {
            executable: self.config.executable.clone(),
            socket: self.config.socket.clone(),
            isolation: self.config.isolation.clone(),
        }
    }

    fn check(&self) -> Result<()> {
        if self.cancelled.load(Ordering::SeqCst) {
            Err(ControlError::new("EPISODE_CANCELLED"))
        } else {
            Ok(())
        }
    }

    /// Save this deterministic identity in the Worker ledger before calling open.
    pub fn pending_handle(&self) -> Result<InstanceHandle> {
        let name = LinuxBackend::instance_name(&self.config.session_directory, &self.plan)?;
        Ok(InstanceHandle {
            env_id: name.clone(),
            url: format!("docker://{name}"),
            container_id: Some(name),
        })
    }

    pub fn open(&self, spec: &Value, wait_timeout: Duration) -> Result<InstanceHandle> {
        let image = spec
            .get("image")
            .or_else(|| spec.get("env"))
            .and_then(Value::as_str)
            .filter(|v| !v.is_empty())
            .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_IMAGE_MISSING"))?;
        if image.starts_with('-') || image.bytes().any(|byte| byte.is_ascii_whitespace()) {
            return Err(ControlError::new("INVALID_IMAGE_REFERENCE"));
        }
        let internet_access = match spec.get("network_policy").and_then(Value::as_str) {
            None | Some("restricted") => false,
            Some("internet") => true,
            _ => return Err(ControlError::new("LOCAL_INSTANCE_NETWORK_UNSUPPORTED")),
        };
        let handle = self.pending_handle()?;
        let mut backend = self
            .backend
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check()?;
        *backend = Some(LinuxBackend::for_attempt(
            self.engine(),
            &self.config.session_directory,
            &self.plan,
        )?);
        let started = Instant::now();
        let remaining = || {
            self.check()?;
            remaining_ms(started, wait_timeout)
        };
        self.ensure_image(image, remaining()?)?;
        backend.as_mut().unwrap().open_instance(
            &spec["resources"],
            image,
            internet_access,
            &self.config.internet_network,
            remaining()?,
            || self.check(),
        )?;
        self.check()?;
        Ok(handle)
    }

    fn ensure_image(&self, image: &str, timeout_ms: u64) -> Result<()> {
        let started = Instant::now();
        let remaining = || {
            self.check()?;
            remaining_ms(started, Duration::from_millis(timeout_ms))
        };
        if image.contains("@sha256:") {
            crate::images::prepare(&self.engine(), image, None, remaining)?;
            return Ok(());
        }
        // The interactive API accepts tags. Resolve them through the configured
        // engine; neither connection failure nor permission failure means absent.
        let execute = |cmd: &mut Command| {
            crate::process::run_checked(cmd, remaining()?, OUTPUT_LIMIT, || self.check())
        };
        let inspect = execute(self.docker_command().args([
            "image",
            "inspect",
            "--format",
            "{{.Os}}/{{.Architecture}}",
            image,
        ]))?;
        if inspect.exit_code == 0 {
            return crate::backends::validate_image_platform(
                &inspect.stdout,
                std::env::consts::ARCH,
            );
        }
        if execute(self.docker_command().arg("info"))?.exit_code != 0 {
            return Err(ControlError::new("IMAGE_INSPECTION_FAILED"));
        }
        if execute(
            self.docker_command()
                .args(["image", "pull", "--quiet", image]),
        )?
        .exit_code
            != 0
        {
            return Err(ControlError::new("LOCAL_INSTANCE_IMAGE_PULL_FAILED"));
        }
        let inspected = execute(self.docker_command().args([
            "image",
            "inspect",
            "--format",
            "{{.Os}}/{{.Architecture}}",
            image,
        ]))?;
        if inspected.exit_code != 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_IMAGE_PULL_FAILED"));
        }
        crate::backends::validate_image_platform(&inspected.stdout, std::env::consts::ARCH)
    }

    fn container_id<'a>(&self, handle: &'a InstanceHandle) -> Result<&'a str> {
        if let Some(id) = handle.container_id.as_deref().filter(|v| !v.is_empty()) {
            return Ok(id);
        }
        handle
            .url
            .strip_prefix("docker://")
            .filter(|v| !v.is_empty())
            .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_HANDLE_INVALID"))
    }

    fn docker_command(&self) -> Command {
        // Engine owns credentials and endpoint selection for every local entry.
        self.engine()
            .command()
            .expect("LocalDockerClient always uses Docker")
    }

    fn instance_command(&self) -> Result<Command> {
        let command = self.docker_command();
        let backend = self
            .backend
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        let backend = backend
            .as_ref()
            .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_NOT_ATTACHED"))?;
        let argv = std::iter::once(command.get_program())
            .chain(command.get_args())
            .map(|value| value.to_string_lossy().into_owned())
            .collect::<Vec<_>>();
        backend.managed_command(&argv)
    }

    fn docker_exec_base(&self, container_id: &str, operation: &Value) -> Result<Command> {
        self.check()?;
        let mut cmd = self.instance_command()?;
        cmd.arg("exec");
        if let Some(cwd) = operation.get("cwd").and_then(Value::as_str) {
            cmd.args(["-w", cwd]);
        }
        if let Some(Value::Object(env)) = operation.get("env") {
            for (key, value) in env {
                let value = value
                    .as_str()
                    .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_EXEC_ENV_INVALID"))?;
                cmd.args(["-e", &format!("{key}={value}")]);
            }
        }
        cmd.arg(container_id);
        Ok(cmd)
    }

    /// Background start aligned with remote-exec-server `/exec` detach:
    /// return immediately with `pid`; do not collect command output; `timeout_sec`
    /// does not bound the detached process lifetime (only the short launch probe).
    fn exec_detached(&self, container_id: &str, operation: &Value) -> Result<Value> {
        let command = exec_command_string(operation)?;
        // Group the user command so redirects/`&` bind correctly, then print $!.
        let launcher = format!("({command}) >/dev/null 2>&1 & echo $!");
        let mut cmd = self.docker_exec_base(container_id, operation)?;
        cmd.args(["/bin/sh", "-lc", &launcher]);
        // Launch itself must finish quickly; keep a bounded probe window.
        let output = run_command_allow_failure(&mut cmd, 30_000, || self.check())
            .map_err(exec_transport_error)?;
        if output.exit_code != 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_DETACH_FAILED"));
        }
        let pid_text = String::from_utf8_lossy(&output.stdout);
        let pid = pid_text
            .lines()
            .rev()
            .find_map(|line| {
                let line = line.trim();
                if line.is_empty() {
                    None
                } else {
                    line.parse::<u64>().ok()
                }
            })
            .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_DETACH_PID_INVALID"))?;
        Ok(normalize_exec_response(json!({
            "stdout": "",
            "stderr": "",
            "exit_code": 0,
            "return_code": 0,
            "detached": true,
            "pid": pid,
        })))
    }
}

impl InstanceSessionBackend for LocalDockerClient {
    fn health(&self, handle: &InstanceHandle) -> Result<Value> {
        self.check()?;
        let id = self.container_id(handle)?;
        let output = run_command_allow_failure(
            self.instance_command()?.args(["exec", id, "/bin/true"]),
            10_000,
            || self.check(),
        )?;
        Ok(json!({"ok": output.exit_code == 0}))
    }

    fn exec(&self, handle: &InstanceHandle, operation: &Value) -> Result<Value> {
        let id = self.container_id(handle)?;
        if wants_detach(operation) {
            return self.exec_detached(id, operation);
        }
        let (argv, timeout_ms) = exec_argv(operation)?;
        let mut cmd = self.docker_exec_base(id, operation)?;
        cmd.args(&argv);
        let output = run_command_allow_failure(&mut cmd, timeout_ms, || self.check())
            .map_err(exec_transport_error)?;
        let stdout = truncate_lossy(&output.stdout);
        let stderr = truncate_lossy(&output.stderr);
        Ok(normalize_exec_response(json!({
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": output.exit_code,
            "return_code": output.exit_code,
        })))
    }

    fn upload(&self, handle: &InstanceHandle, target_path: &str, content: &[u8]) -> Result<Value> {
        self.check()?;
        eprintln!(
            "local_instance upload target_path={target_path} bytes={} empty={}",
            content.len(),
            content.is_empty()
        );
        if content.len() > MAX_BODY {
            eprintln!(
                "local_instance upload rejected RESOURCE_EXHAUSTED target_path={target_path} bytes={} max={MAX_BODY}",
                content.len()
            );
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        validate_absolute_path(target_path)?;
        let id = self.container_id(handle)?;
        let output = crate::process::run_with_input(
            self.instance_command()?.args([
                "exec",
                "-i",
                id,
                "/bin/sh",
                "-c",
                "cat > \"$1\"",
                "uenv-upload",
                target_path,
            ]),
            content,
            60_000,
            OUTPUT_LIMIT,
            || self.check(),
        )
        .map_err(command_transport_error)
        .map_err(exec_transport_error)?;
        if output.exit_code != 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_UPLOAD_FAILED"));
        }
        Ok(json!({"ok":true,"target_path":target_path}))
    }

    fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        self.check()?;
        validate_absolute_path(source_path)?;
        let id = self.container_id(handle)?;
        let output = run_command(
            self.instance_command()?
                .args(["exec", id, "cat", "--", source_path]),
            60_000,
            "LOCAL_INSTANCE_DOWNLOAD_FAILED",
            || self.check(),
        )
        .map_err(exec_transport_error)?;
        Ok(output.stdout)
    }

    fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        self.check()?;
        validate_absolute_path(source_path)?;
        let id = self.container_id(handle)?;
        // Produce a tar stream of the directory via docker exec.
        let mut cmd = self.instance_command()?;
        cmd.args(["exec", id, "tar", "-C", source_path, "-cf", "-", "."]);
        let output = run_command(
            &mut cmd,
            120_000,
            "LOCAL_INSTANCE_DOWNLOAD_DIR_FAILED",
            || self.check(),
        )
        .map_err(exec_transport_error)?;
        if output.stdout.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        Ok(output.stdout)
    }

    fn request_cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    fn close(&self, handle: &InstanceHandle, _attempts: usize) -> Result<()> {
        // Direct recovery callers also revoke preparation before waiting.
        self.request_cancel();
        let expected = self.pending_handle()?;
        if handle.env_id != expected.env_id || handle.container_id != expected.container_id {
            // Compatibility cleanup for pre-owner instances. The durable legacy
            // immutable handle and Docker env_id label must still match. No new
            // sessions use this path; remove it after those handles are drained.
            let id = self.container_id(handle)?;
            if id.len() != 64 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err(ControlError::new("LOCAL_INSTANCE_HANDLE_INVALID"));
            }
            self.engine()
                .remove_owned_container(id, "uenv.env_id", &handle.env_id, 60_000)?;
            return Ok(());
        }
        let mut backend = self
            .backend
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        match backend.as_mut() {
            Some(backend) => backend.close(),
            None => LinuxBackend::recover_attempt(
                self.engine(),
                &self.config.session_directory,
                &self.plan,
            ),
        }
    }

    fn resource_sample(&self, _handle: &InstanceHandle) -> Option<Value> {
        let backend = self.backend.lock().ok()?;
        let mut sample = backend.as_ref()?.resource_sample()?;
        sample["duration_ms"] = json!((self.started.elapsed().as_millis() as u64).max(1));
        Some(sample)
    }
}

fn wants_detach(operation: &Value) -> bool {
    operation
        .get("detach")
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

fn exec_command_string(operation: &Value) -> Result<String> {
    if let Some(command) = operation.get("command").and_then(Value::as_str) {
        if command.is_empty() {
            return Err(ControlError::new("LOCAL_INSTANCE_EXEC_COMMAND_MISSING"));
        }
        return Ok(command.to_owned());
    }
    if let Some(argv) = operation.get("argv").and_then(Value::as_array) {
        return command_from_argv(argv);
    }
    Err(ControlError::new("LOCAL_INSTANCE_EXEC_COMMAND_MISSING"))
}

fn exec_argv(operation: &Value) -> Result<(Vec<String>, u64)> {
    let timeout_ms = operation
        .get("timeout_sec")
        .and_then(Value::as_u64)
        .map(|sec| sec.saturating_mul(1000))
        .or_else(|| operation.get("timeout_ms").and_then(Value::as_u64))
        .unwrap_or(60_000)
        .max(1);
    if let Some(argv) = operation.get("argv").and_then(Value::as_array) {
        let parts: Vec<String> = argv
            .iter()
            .map(|value| {
                value
                    .as_str()
                    .map(str::to_owned)
                    .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_EXEC_ARGV_INVALID"))
            })
            .collect::<Result<_>>()?;
        if parts.is_empty() {
            return Err(ControlError::new("LOCAL_INSTANCE_EXEC_COMMAND_MISSING"));
        }
        return Ok((parts, timeout_ms));
    }
    if let Some(command) = operation.get("command").and_then(Value::as_str) {
        if command.is_empty() {
            return Err(ControlError::new("LOCAL_INSTANCE_EXEC_COMMAND_MISSING"));
        }
        return Ok((
            vec!["/bin/sh".into(), "-lc".into(), command.to_owned()],
            timeout_ms,
        ));
    }
    Err(ControlError::new("LOCAL_INSTANCE_EXEC_COMMAND_MISSING"))
}

fn validate_absolute_path(path: &str) -> Result<()> {
    if path.is_empty() || !path.starts_with('/') || path.contains('\0') {
        return Err(ControlError::new("LOCAL_INSTANCE_PATH_INVALID"));
    }
    Ok(())
}

fn remaining_ms(started: Instant, budget: Duration) -> Result<u64> {
    let elapsed = started.elapsed();
    if elapsed >= budget {
        return Err(ControlError::new("LOCAL_INSTANCE_READY_TIMEOUT"));
    }
    Ok((budget - elapsed).as_millis() as u64).map(|v| v.max(1))
}

type Output = crate::process::CommandOutput;

fn exec_transport_error(error: ControlError) -> ControlError {
    match error.code.as_str() {
        // Docker's CLI cannot revoke the remote exec. Worker must finish and
        // clean this instance before releasing its reservation.
        "LOCAL_INSTANCE_COMMAND_TIMEOUT" => ControlError::new("LOCAL_INSTANCE_EXEC_TIMEOUT"),
        "RESOURCE_EXHAUSTED" => ControlError::new("LOCAL_INSTANCE_EXEC_OUTPUT_LIMIT"),
        "PROCESS_PIPE_FAILED" | "PROCESS_WAIT_FAILED" => {
            ControlError::new("LOCAL_INSTANCE_EXEC_UNKNOWN")
        }
        _ => error,
    }
}

fn run_command(
    cmd: &mut Command,
    timeout_ms: u64,
    fail_code: &str,
    check: impl Fn() -> Result<()>,
) -> Result<Output> {
    let output = run_command_allow_failure(cmd, timeout_ms, check)?;
    if output.exit_code != 0 {
        return Err(ControlError::new(fail_code));
    }
    Ok(output)
}

fn command_transport_error(error: ControlError) -> ControlError {
    match error.code.as_str() {
        "PROCESS_TIMEOUT" => ControlError::new("LOCAL_INSTANCE_COMMAND_TIMEOUT"),
        "PROCESS_OUTPUT_LIMIT" => ControlError::new("RESOURCE_EXHAUSTED"),
        _ => error,
    }
}

fn run_command_allow_failure(
    cmd: &mut Command,
    timeout_ms: u64,
    check: impl Fn() -> Result<()>,
) -> Result<Output> {
    crate::process::run_checked(cmd, timeout_ms, OUTPUT_LIMIT, check)
        .map_err(command_transport_error)
}

fn truncate_lossy(bytes: &[u8]) -> String {
    let text = String::from_utf8_lossy(bytes);
    if text.len() > MAX_BODY {
        text.chars().take(MAX_BODY).collect()
    } else {
        text.into_owned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn large_stdout_and_stderr_are_drained_while_command_runs() {
        let output = run_command_allow_failure(
            Command::new("/bin/sh").args([
                "-c",
                "head -c 262144 /dev/zero; head -c 262144 /dev/zero >&2",
            ]),
            3000,
            || Ok(()),
        )
        .unwrap();
        assert_eq!(output.exit_code, 0);
        assert_eq!(output.stdout.len(), 262144);
        assert_eq!(output.stderr.len(), 262144);
    }

    #[test]
    fn output_limit_is_an_error_instead_of_a_truncated_archive() {
        let error = run_command_allow_failure(
            Command::new("/bin/sh").args(["-c", "head -c 3000000 /dev/zero"]),
            3000,
            || Ok(()),
        )
        .err()
        .unwrap();
        assert_eq!(error.code, "RESOURCE_EXHAUSTED");
    }

    #[test]
    fn upload_input_and_output_are_serviced_together() {
        let bytes = vec![b'x'; 262144];
        let output = crate::process::run_with_input(
            &mut Command::new("/bin/cat"),
            &bytes,
            3000,
            OUTPUT_LIMIT,
            || Ok(()),
        )
        .unwrap();
        assert_eq!(output.stdout, bytes);
    }

    #[test]
    fn cancellation_interrupts_both_command_wait_and_blocked_upload() {
        for upload in [false, true] {
            let root = tempfile::tempdir().unwrap();
            let client = fake_client(root.path(), "exit 0");
            let started = std::sync::atomic::AtomicBool::new(false);
            std::thread::scope(|scope| {
                let running = scope.spawn(|| {
                    let mut command = Command::new("/bin/sh");
                    command.args(["-c", "sleep 30"]);
                    let check = || {
                        started.store(true, Ordering::SeqCst);
                        client.check()
                    };
                    if upload {
                        crate::process::run_with_input(
                            &mut command,
                            &vec![b'x'; 262_144],
                            60_000,
                            OUTPUT_LIMIT,
                            check,
                        )
                    } else {
                        run_command_allow_failure(&mut command, 60_000, check)
                    }
                });
                let deadline = Instant::now() + Duration::from_secs(2);
                while !started.load(Ordering::SeqCst) {
                    assert!(Instant::now() < deadline, "command never started");
                    std::thread::sleep(Duration::from_millis(5));
                }
                // Let the child enter its wait / fill the stdin pipe.
                std::thread::sleep(Duration::from_millis(50));
                let cancelled = Instant::now();
                client.request_cancel();
                assert_eq!(
                    running.join().unwrap().unwrap_err().code,
                    "EPISODE_CANCELLED"
                );
                assert!(cancelled.elapsed() < Duration::from_secs(2));
            });
        }
    }

    fn fake_client(root: &std::path::Path, script: &str) -> LocalDockerClient {
        let executable = root.join("docker");
        std::fs::write(&executable, format!("#!/bin/sh\n{script}\n")).unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        LocalDockerClient::new(
            LocalDockerConfig {
                executable,
                socket: root.join("docker.sock"),
                isolation: HostIsolation {
                    bubblewrap: root.join("bwrap"),
                    cgroup_parent: root.to_owned(),
                },
                session_directory: root.to_owned(),
                internet_network: String::new(),
            },
            json!({"plan_digest":"sha256:test","episode_id":"episode","attempt_id":1}),
        )
    }

    #[test]
    fn engine_unavailable_does_not_confirm_legacy_instance_cleanup() {
        let root = tempfile::tempdir().unwrap();
        let client = fake_client(root.path(), "echo daemon-unavailable >&2; exit 1");
        let handle = InstanceHandle {
            env_id: "legacy".into(),
            url: String::new(),
            container_id: Some("a".repeat(64)),
        };
        assert!(client.close(&handle, 1).is_err());
    }

    #[test]
    fn positive_empty_engine_listing_confirms_absence() {
        let root = tempfile::tempdir().unwrap();
        let client = fake_client(root.path(), "exit 0");
        let handle = InstanceHandle {
            env_id: "legacy".into(),
            url: String::new(),
            container_id: Some("a".repeat(64)),
        };
        client.close(&handle, 1).unwrap();
    }

    #[test]
    fn foreign_legacy_label_is_never_removed() {
        let root = tempfile::tempdir().unwrap();
        let id = "a".repeat(64);
        let client = fake_client(
            root.path(),
            &format!(
                r#"
case "$*" in
  *"container ls"*) echo {id} ;;
  *"container inspect"*) printf '%s\n' '{{"uenv.env_id":"foreign"}}' ;;
  *) exit 90 ;;
esac
"#
            ),
        );
        let handle = InstanceHandle {
            env_id: "legacy".into(),
            url: String::new(),
            container_id: Some(id),
        };
        assert_eq!(
            client.close(&handle, 1).unwrap_err().code,
            "CONTAINER_OWNER_MISMATCH"
        );
    }

    #[test]
    fn exec_argv_accepts_command_and_argv() {
        let (argv, _) = exec_argv(&json!({"command": "uname -a"})).unwrap();
        assert_eq!(argv, vec!["/bin/sh", "-lc", "uname -a"]);
        let (argv, _) = exec_argv(&json!({"argv": ["/bin/echo", "hi"]})).unwrap();
        assert_eq!(argv, vec!["/bin/echo", "hi"]);
    }

    #[test]
    fn detach_flag_and_command_string() {
        assert!(!wants_detach(&json!({"command": "sleep 1"})));
        assert!(wants_detach(&json!({"command": "sleep 1", "detach": true})));
        assert_eq!(
            exec_command_string(&json!({"command": "sleep 60"})).unwrap(),
            "sleep 60"
        );
        assert_eq!(
            exec_command_string(&json!({"argv": ["/bin/sleep", "60"]})).unwrap(),
            "/bin/sleep 60"
        );
    }

    #[test]
    fn handle_round_trip_preserves_container_id() {
        let handle = InstanceHandle {
            env_id: "abc".into(),
            url: "docker://cid".into(),
            container_id: Some("cid".into()),
        };
        let json = handle.to_json();
        let parsed = InstanceHandle::from_json(&json).unwrap();
        assert_eq!(parsed.container_id.as_deref(), Some("cid"));
        assert_eq!(parsed.env_id, "abc");
    }
}
