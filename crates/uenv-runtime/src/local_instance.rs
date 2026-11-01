//! Worker-local Docker instance session for `instance_interaction`.
//!
//! Opens, executes, transfers files, and closes containers on the Worker host.
//! Does not call an external env-gateway control plane.

use serde_json::{Value, json};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};
use uenv_contracts::{ControlError, Result};

use crate::env_gateway::{
    InstanceHandle, InstanceSessionBackend, command_from_argv, normalize_exec_response,
};

const MAX_BODY: usize = 2 * 1024 * 1024;
const OUTPUT_LIMIT: usize = 2 * 1024 * 1024;

#[derive(Clone, Debug)]
pub struct LocalDockerConfig {
    pub executable: PathBuf,
    pub socket: PathBuf,
}

#[derive(Clone)]
pub struct LocalDockerClient {
    config: LocalDockerConfig,
}

impl LocalDockerClient {
    pub fn new(config: LocalDockerConfig) -> Self {
        Self { config }
    }

    pub fn open(&self, spec: &Value, wait_timeout: Duration) -> Result<InstanceHandle> {
        let image = spec
            .get("image")
            .or_else(|| spec.get("env"))
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_IMAGE_MISSING"))?;
        let env_id = unique_env_id();
        let name = format!("uenv-inst-{env_id}");
        let started = Instant::now();
        let remaining = || remaining_ms(started, wait_timeout);

        self.ensure_image(image, remaining()?)?;

        let mut create = self.docker_command();
        create.args([
            "create",
            "--name",
            &name,
            "--label",
            "uenv.local_instance=1",
            "--label",
            &format!("uenv.env_id={env_id}"),
        ]);
        apply_resources(&mut create, spec.get("resources"))?;
        apply_network(&mut create, spec.get("network_policy").and_then(Value::as_str))?;
        // Keep the container alive for interactive exec / file ops.
        create.args([image, "sleep", "infinity"]);
        let create_out = run_command(&mut create, remaining()?, "LOCAL_INSTANCE_START_FAILED")?;
        let container_id = String::from_utf8_lossy(&create_out.stdout)
            .trim()
            .to_owned();
        if container_id.is_empty() {
            return Err(ControlError::new("LOCAL_INSTANCE_START_FAILED"));
        }

        let start_result = run_command(
            self.docker_command().args(["start", &container_id]),
            remaining()?,
            "LOCAL_INSTANCE_START_FAILED",
        );
        if let Err(error) = start_result {
            let _ = self.force_remove(&container_id);
            return Err(error);
        }

        match self.wait_ready(&container_id, remaining()?) {
            Ok(()) => Ok(InstanceHandle {
                env_id,
                url: format!("docker://{container_id}"),
                container_id: Some(container_id),
            }),
            Err(error) => {
                let _ = self.force_remove(&container_id);
                Err(error)
            }
        }
    }

    fn ensure_image(&self, image: &str, timeout_ms: u64) -> Result<()> {
        // Digest-pinned refs reuse the shared immutable preparation path on
        // Linux Workers. Floating tags keep the lightweight instance-only pull.
        #[cfg(target_os = "linux")]
        if image.contains("@sha256:") {
            let engine = crate::backends::Engine::Docker {
                executable: self.config.executable.clone(),
                socket: self.config.socket.clone(),
                // Isolation is unused by image pull; placeholders satisfy Engine.
                isolation: crate::backends::HostIsolation {
                    bubblewrap: PathBuf::from("/bin/true"),
                    cgroup_parent: PathBuf::from("/sys/fs/cgroup"),
                },
            };
            let started = Instant::now();
            let remaining = || -> Result<u64> {
                let used = started.elapsed().as_millis() as u64;
                if used >= timeout_ms {
                    return Err(ControlError::new("LOCAL_INSTANCE_IMAGE_PULL_FAILED"));
                }
                Ok((timeout_ms - used).max(1))
            };
            crate::images::prepare(&engine, image, None, remaining)
                .map_err(|_| ControlError::new("LOCAL_INSTANCE_IMAGE_PULL_FAILED"))?;
            return Ok(());
        }
        let inspect = run_command_allow_failure(
            self.docker_command()
                .args(["image", "inspect", "--format", "{{.Id}}", image]),
            timeout_ms.min(30_000),
        )?;
        if inspect.exit_code == 0 && !inspect.stdout.is_empty() {
            return Ok(());
        }
        run_command(
            self.docker_command().args(["pull", image]),
            timeout_ms,
            "LOCAL_INSTANCE_IMAGE_PULL_FAILED",
        )?;
        Ok(())
    }

    fn wait_ready(&self, container_id: &str, timeout_ms: u64) -> Result<()> {
        let started = Instant::now();
        loop {
            let remaining = timeout_ms
                .saturating_sub(started.elapsed().as_millis() as u64)
                .max(1);
            let probe = run_command_allow_failure(
                self.docker_command()
                    .args(["exec", container_id, "/bin/true"]),
                remaining.min(5_000),
            )?;
            if probe.exit_code == 0 {
                return Ok(());
            }
            let running = run_command_allow_failure(
                self.docker_command().args([
                    "inspect",
                    "--format",
                    "{{.State.Running}}",
                    container_id,
                ]),
                remaining.min(5_000),
            )?;
            let is_running = String::from_utf8_lossy(&running.stdout).trim() == "true";
            if !is_running {
                return Err(ControlError::new("LOCAL_INSTANCE_START_FAILED"));
            }
            if started.elapsed().as_millis() as u64 >= timeout_ms {
                return Err(ControlError::new("LOCAL_INSTANCE_READY_TIMEOUT"));
            }
            std::thread::sleep(Duration::from_millis(100));
        }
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

    fn force_remove(&self, container_id: &str) -> Result<()> {
        run_command(
            self.docker_command()
                .args(["rm", "-f", container_id]),
            60_000,
            "LOCAL_INSTANCE_DELETE_FAILED",
        )?;
        Ok(())
    }

    fn docker_command(&self) -> Command {
        let mut cmd = Command::new(&self.config.executable);
        cmd.env_clear()
            .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")
            .arg("--host")
            .arg(format!("unix://{}", self.config.socket.display()));
        if let Some(value) = std::env::var_os("DOCKER_CONFIG") {
            cmd.env("DOCKER_CONFIG", value);
        }
        cmd
    }

    fn docker_exec_base(&self, container_id: &str, operation: &Value) -> Result<Command> {
        let mut cmd = self.docker_command();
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
        let output = run_command_allow_failure(&mut cmd, 30_000)?;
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
        let id = self.container_id(handle)?;
        let output = run_command_allow_failure(
            self.docker_command().args(["exec", id, "/bin/true"]),
            10_000,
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
        let output = run_command_allow_failure(&mut cmd, timeout_ms)?;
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
        if content.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        validate_absolute_path(target_path)?;
        let id = self.container_id(handle)?;
        let temp = tempfile_path("uenv-upload")?;
        std::fs::write(&temp, content)
            .map_err(|_| ControlError::new("LOCAL_INSTANCE_UPLOAD_FAILED"))?;
        let result = run_command(
            self.docker_command().args([
                "cp",
                &temp.display().to_string(),
                &format!("{id}:{target_path}"),
            ]),
            60_000,
            "LOCAL_INSTANCE_UPLOAD_FAILED",
        );
        let _ = std::fs::remove_file(&temp);
        result?;
        Ok(json!({"ok": true, "target_path": target_path}))
    }

    fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        validate_absolute_path(source_path)?;
        let id = self.container_id(handle)?;
        let temp = tempfile_path("uenv-download")?;
        let result = run_command(
            self.docker_command().args([
                "cp",
                &format!("{id}:{source_path}"),
                &temp.display().to_string(),
            ]),
            60_000,
            "LOCAL_INSTANCE_DOWNLOAD_FAILED",
        );
        if result.is_err() {
            let _ = std::fs::remove_file(&temp);
            return result.map(|_| Vec::new());
        }
        let bytes =
            std::fs::read(&temp).map_err(|_| ControlError::new("LOCAL_INSTANCE_DOWNLOAD_FAILED"))?;
        let _ = std::fs::remove_file(&temp);
        if bytes.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        Ok(bytes)
    }

    fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        validate_absolute_path(source_path)?;
        let id = self.container_id(handle)?;
        // Produce a tar stream of the directory via docker exec.
        let mut cmd = self.docker_command();
        cmd.args(["exec", id, "tar", "-C", source_path, "-cf", "-", "."]);
        let output = run_command(&mut cmd, 120_000, "LOCAL_INSTANCE_DOWNLOAD_DIR_FAILED")?;
        if output.stdout.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        Ok(output.stdout)
    }

    fn close(&self, handle: &InstanceHandle, attempts: usize) -> Result<()> {
        let id = self.container_id(handle)?.to_owned();
        let mut last_error = None;
        for _ in 0..attempts.max(1) {
            match self.force_remove(&id) {
                Ok(()) => return Ok(()),
                Err(error) => {
                    // Already gone is success for idempotent close.
                    let inspect = run_command_allow_failure(
                        self.docker_command()
                            .args(["inspect", "--format", "{{.Id}}", &id]),
                        10_000,
                    );
                    if inspect
                        .as_ref()
                        .is_ok_and(|out| out.exit_code != 0 || out.stdout.is_empty())
                    {
                        return Ok(());
                    }
                    last_error = Some(error);
                    std::thread::sleep(Duration::from_millis(100));
                }
            }
        }
        Err(last_error.unwrap_or_else(|| ControlError::new("LOCAL_INSTANCE_DELETE_FAILED")))
    }
}

fn apply_resources(cmd: &mut Command, resources: Option<&Value>) -> Result<()> {
    let Some(resources) = resources.and_then(Value::as_object) else {
        return Ok(());
    };
    if let Some(memory_bytes) = resources.get("memory_bytes").and_then(Value::as_u64) {
        cmd.args(["--memory", &memory_bytes.to_string()]);
    }
    if let Some(cpu_cores) = resources.get("cpu_cores").and_then(Value::as_f64) {
        cmd.args(["--cpus", &format!("{cpu_cores}")]);
    } else if let Some(cpu_cores) = resources.get("cpu_cores").and_then(Value::as_u64) {
        cmd.args(["--cpus", &cpu_cores.to_string()]);
    }
    if let Some(pids) = resources.get("process_limit").and_then(Value::as_u64) {
        cmd.args(["--pids-limit", &pids.to_string()]);
    }
    Ok(())
}

fn apply_network(cmd: &mut Command, policy: Option<&str>) -> Result<()> {
    match policy {
        None | Some("restricted") => {
            cmd.args(["--network", "none"]);
            Ok(())
        }
        Some("internet") => Ok(()),
        Some(_) => Err(ControlError::new("LOCAL_INSTANCE_NETWORK_UNSUPPORTED")),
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

fn unique_env_id() -> String {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("{nanos:x}")
}

fn remaining_ms(started: Instant, budget: Duration) -> Result<u64> {
    let elapsed = started.elapsed();
    if elapsed >= budget {
        return Err(ControlError::new("LOCAL_INSTANCE_READY_TIMEOUT"));
    }
    Ok((budget - elapsed).as_millis() as u64).map(|v| v.max(1))
}

fn tempfile_path(prefix: &str) -> Result<PathBuf> {
    let dir = std::env::temp_dir();
    let name = format!("{prefix}-{}", unique_env_id());
    Ok(dir.join(name))
}

struct Output {
    exit_code: i32,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

fn run_command(cmd: &mut Command, timeout_ms: u64, fail_code: &str) -> Result<Output> {
    let output = run_command_allow_failure(cmd, timeout_ms)?;
    if output.exit_code != 0 {
        return Err(ControlError::new(fail_code));
    }
    Ok(output)
}

fn run_command_allow_failure(cmd: &mut Command, timeout_ms: u64) -> Result<Output> {
    if timeout_ms == 0 {
        return Err(ControlError::new("INVALID_PROCESS_LIMIT"));
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|_| ControlError::new("LOCAL_INSTANCE_DOCKER_SPAWN_FAILED"))?;
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let mut stdout = Vec::new();
                let mut stderr = Vec::new();
                if let Some(mut out) = child.stdout.take() {
                    let _ = std::io::Read::read_to_end(&mut out, &mut stdout);
                }
                if let Some(mut err) = child.stderr.take() {
                    let _ = std::io::Read::read_to_end(&mut err, &mut stderr);
                }
                if stdout.len() > OUTPUT_LIMIT {
                    stdout.truncate(OUTPUT_LIMIT);
                }
                if stderr.len() > OUTPUT_LIMIT {
                    stderr.truncate(OUTPUT_LIMIT);
                }
                return Ok(Output {
                    exit_code: status.code().unwrap_or(1),
                    stdout,
                    stderr,
                });
            }
            Ok(None) if started.elapsed().as_millis() as u64 >= timeout_ms => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(ControlError::new("LOCAL_INSTANCE_COMMAND_TIMEOUT"));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(_) => return Err(ControlError::new("LOCAL_INSTANCE_DOCKER_WAIT_FAILED")),
        }
    }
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
    fn network_policy_defaults_to_none() {
        let mut cmd = Command::new("echo");
        apply_network(&mut cmd, Some("restricted")).unwrap();
        let args: Vec<_> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(args.windows(2).any(|w| w == ["--network", "none"]));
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
