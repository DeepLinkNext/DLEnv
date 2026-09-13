//! Machine-side transient command, not a daemon. Owns only marked managed units.
use crate::domain::deployment::*;
use serde::Deserialize;
use serde_json::Value;
use serde_json::json;
use sha2::Digest;
use sha2::Sha256;
use std::collections::BTreeMap;
use std::fs;
use std::io::Read;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;
use std::process::Command;
use std::process::Stdio;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::digest;
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HostRequest {
    operation: String,
    machine: SystemdMachine,
    instance: Option<ManagedWorker>,
}
fn error() -> ControlError {
    ControlError::new("DEPLOYMENT_HOST_OPERATION_FAILED")
}
fn checked(cmd: &mut Command) -> Result<std::process::Output> {
    let output = cmd.stdin(Stdio::null()).output().map_err(|_| error())?;
    if output.status.success() {
        Ok(output)
    } else {
        Err(error())
    }
}
fn private_dir(path: &Path) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    if fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
        return Err(error());
    }
    fs::create_dir_all(path).map_err(|_| error())?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).map_err(|_| error())
}
fn save(path: &Path, value: &impl serde::Serialize) -> Result<()> {
    use std::os::unix::fs::OpenOptionsExt;
    let temp = path.with_extension(format!("{}.tmp", uuid::Uuid::new_v4().simple()));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|_| error())?;
    file.write_all(&serde_json::to_vec(value).map_err(|_| error())?)
        .map_err(|_| error())?;
    file.sync_all().map_err(|_| error())?;
    fs::rename(temp, path).map_err(|_| error())?;
    fs::File::open(path.parent().unwrap())
        .and_then(|d| d.sync_all())
        .map_err(|_| error())
}
fn identity(i: &ManagedWorker) -> Result<String> {
    digest(
        &json!({"worker_id":i.worker_id,"location":i.location,"template":i.template,"registration":i.registration,"token":i.token,"created_at_ms":i.created_at_ms}),
    )
}
fn systemd_location(i: &ManagedWorker) -> Result<(&SystemdMachine, u16, &Path, &str)> {
    match &i.location {
        WorkerLocation::Systemd {
            machine,
            port,
            program,
            program_digest,
        } => Ok((machine, *port, program, program_digest)),
        WorkerLocation::Kubernetes { .. } => Err(ControlError::new("WORKER_PROVISIONER_MISMATCH")),
    }
}
fn unit(i: &ManagedWorker) -> String {
    format!("uenv-{}.service", i.worker_id)
}
fn instance_dir(i: &ManagedWorker) -> Result<PathBuf> {
    if !i.worker_id.starts_with("managed-")
        || i.worker_id.len() != 40
        || !i.worker_id[8..].chars().all(|c| c.is_ascii_hexdigit())
        || !systemd_location(i)?.0.work_directory.is_absolute()
        || systemd_location(i)?.0.work_directory.components().count() < 3
    {
        return Err(error());
    }
    Ok(systemd_location(i)?.0.work_directory.join(&i.worker_id))
}
fn properties(i: &ManagedWorker) -> Result<BTreeMap<String, String>> {
    let output = Command::new("systemctl")
        .args([
            "show",
            &unit(i),
            "--property=LoadState,ActiveState,MainPID,Description,ControlGroup",
        ])
        .output()
        .map_err(|_| error())?;
    let text = String::from_utf8(output.stdout).map_err(|_| error())?;
    let map = text
        .lines()
        .filter_map(|s| s.split_once('=').map(|(k, v)| (k.to_owned(), v.to_owned())))
        .collect::<BTreeMap<_, _>>();
    if map.get("LoadState").map(String::as_str) == Some("not-found") {
        return Ok(map);
    }
    if !output.status.success()
        || map.get("Description") != Some(&format!("UEnv {} {}", i.worker_id, identity(i)?))
    {
        return Err(ControlError::new("UNOWNED_WORKER_UNIT"));
    }
    Ok(map)
}
fn cgroup_empty(path: &Path) -> Result<bool> {
    if !path.exists() {
        return Ok(true);
    }
    Ok(fs::read_to_string(path.join("cgroup.events"))
        .map_err(|_| error())?
        .lines()
        .any(|l| l == "populated 0"))
}
fn sessions_empty(dir: &Path) -> Result<bool> {
    if !dir.exists() {
        return Ok(true);
    }
    Ok(fs::read_dir(dir).map_err(|_| error())?.next().is_none())
}
fn inspect(i: &ManagedWorker, dir: &Path) -> Result<WorkerDeploymentObservation> {
    if !dir.join("launch.json").exists() {
        return Ok(WorkerDeploymentObservation::Absent);
    }
    let saved: ManagedWorker =
        serde_json::from_slice(&fs::read(dir.join("launch.json")).map_err(|_| error())?)
            .map_err(|_| error())?;
    if identity(&saved)? != identity(i)? {
        return Err(ControlError::new("WORKER_LAUNCH_IDENTITY_CHANGED"));
    }
    if dir.join("stopped.json").exists() {
        return Ok(WorkerDeploymentObservation::Stopped);
    }
    let props = properties(i)?;
    let active = props
        .get("ActiveState")
        .map(String::as_str)
        .unwrap_or("inactive");
    if matches!(active, "active" | "activating") {
        return Ok(WorkerDeploymentObservation::Running);
    }
    if active == "deactivating" {
        return Ok(WorkerDeploymentObservation::Unknown);
    }
    let group = props
        .get("ControlGroup")
        .filter(|g| !g.is_empty())
        .map(|g| PathBuf::from("/sys/fs/cgroup").join(g.trim_start_matches('/')));
    if group
        .as_ref()
        .is_some_and(|g| !cgroup_empty(g).unwrap_or(false))
    {
        return Ok(WorkerDeploymentObservation::Unknown);
    }
    if dir.join("stop_requested.json").exists() {
        if !sessions_empty(&dir.join("sessions"))? {
            return Ok(WorkerDeploymentObservation::Unknown);
        }
        save(&dir.join("stopped.json"), &json!({"identity":identity(i)?}))?;
        return Ok(WorkerDeploymentObservation::Stopped);
    }
    Ok(WorkerDeploymentObservation::Absent)
}
fn verify_program(i: &ManagedWorker) -> Result<()> {
    let (_, _, program, program_digest) = systemd_location(i)?;
    let mut file = fs::File::open(program).map_err(|_| error())?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = file.read(&mut buf).map_err(|_| error())?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    if format!("sha256:{:x}", hasher.finalize()) != program_digest {
        return Err(ControlError::new("WORKER_PROGRAM_DIGEST_MISMATCH"));
    }
    Ok(())
}
fn total(i: &ManagedWorker, key: &str) -> Result<u64> {
    i.allocations()
        .iter()
        .try_fold(0u64, |sum, a| sum.checked_add(a[key].as_u64()?))
        .ok_or_else(error)
}
fn total_cpu(i: &ManagedWorker) -> Result<f64> {
    let value = crate::domain::resource_fit::sum_cpu_cores(&i.allocations())?
        .parse::<f64>()
        .map_err(|_| error())?;
    if !value.is_finite() || value <= 0.0 {
        return Err(error());
    }
    Ok(value)
}
fn start(i: &ManagedWorker, dir: &Path) -> Result<WorkerDeploymentObservation> {
    let current = inspect(i, dir)?;
    if current != WorkerDeploymentObservation::Absent {
        return Ok(current);
    }
    verify_program(i)?;
    if dir.join("stop_requested.json").exists() {
        return Err(ControlError::new("WORKER_STOP_ALREADY_REQUESTED"));
    }
    if !dir.join("launch.json").exists() {
        save(&dir.join("launch.json"), i)?;
    }
    let props = properties(i)?;
    if props.get("LoadState").map(String::as_str) == Some("loaded") {
        checked(Command::new("systemctl").args(["start", &unit(i)]))?;
    } else {
        checked(
            Command::new("systemd-run")
                .args(["--quiet", "--unit", &unit(i)])
                .arg(format!(
                    "--description=UEnv {} {}",
                    i.worker_id,
                    identity(i)?
                ))
                .arg("--property=Type=exec")
                .arg("--property=Delegate=yes")
                .arg("--property=KillMode=control-group")
                .arg("--property=KillSignal=SIGINT")
                .arg("--property=SendSIGKILL=no")
                .arg("--property=TimeoutStopSec=infinity")
                .arg(format!(
                    "--property=MemoryMax={}",
                    total(i, "memory_bytes")?
                ))
                .arg(format!(
                    "--property=TasksMax={}",
                    total(i, "process_limit")?
                ))
                .arg(format!("--property=CPUQuota={}%", total_cpu(i)? * 100.0))
                .arg(format!(
                    "--property=StandardOutput=append:{}",
                    dir.join("worker.log").display()
                ))
                .arg(format!(
                    "--property=StandardError=append:{}",
                    dir.join("worker.log").display()
                ))
                .arg(&systemd_location(i)?.0.helper)
                .arg("--run-worker")
                .arg(dir.join("launch.json")),
        )?;
    }
    inspect(i, dir)
}
fn stop(i: &ManagedWorker, dir: &Path) -> Result<WorkerDeploymentObservation> {
    if i.state != InstanceState::Stopping {
        return Err(ControlError::new("WORKER_DRAIN_INTENT_REQUIRED"));
    }
    let state = inspect(i, dir)?;
    if state == WorkerDeploymentObservation::Stopped {
        return Ok(state);
    }
    verify_program(i)?;
    save(
        &dir.join("stop_requested.json"),
        &json!({"identity":identity(i)?}),
    )?;
    if state == WorkerDeploymentObservation::Running {
        checked(Command::new("systemctl").args(["--no-block", "stop", &unit(i)]))?;
    }
    inspect(i, dir)
}
fn pressure(kind: &str) -> Result<f64> {
    let text = fs::read_to_string(format!("/proc/pressure/{kind}")).map_err(|_| error())?;
    let line = text
        .lines()
        .find(|l| l.starts_with("some "))
        .ok_or_else(error)?;
    line.split_whitespace()
        .find_map(|f| f.strip_prefix("avg10="))
        .ok_or_else(error)?
        .parse()
        .map_err(|_| error())
}
fn probe(m: &SystemdMachine) -> Result<ProvisioningCapacity> {
    let memory = fs::read_to_string("/proc/meminfo").map_err(|_| error())?;
    let available = memory
        .lines()
        .find(|l| l.starts_with("MemAvailable:"))
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u64>().ok())
        .and_then(|v| v.checked_mul(1024))
        .ok_or_else(error)?;
    use std::os::unix::ffi::OsStrExt;
    let path =
        std::ffi::CString::new(m.work_directory.as_os_str().as_bytes()).map_err(|_| error())?;
    let mut stats = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    if unsafe { libc::statvfs(path.as_ptr(), stats.as_mut_ptr()) } != 0 {
        return Err(error());
    }
    let stats = unsafe { stats.assume_init() };
    use uenv_common::ports::Clock;
    Ok(ProvisioningCapacity {
        target_id: m.id.clone(),
        sampled_at_ms: uenv_common::ports::SystemClock.unix_time_ms(),
        available_memory_bytes: available,
        available_disk_bytes: stats
            .f_bavail
            .checked_mul(stats.f_frsize)
            .ok_or_else(error)?,
        cpu_pressure: pressure("cpu")?,
        memory_pressure: pressure("memory")?,
        io_pressure: pressure("io")?,
    })
}
pub fn request(input: &[u8]) -> Result<Value> {
    let request: HostRequest = serde_json::from_slice(input).map_err(|_| error())?;
    let m = &request.machine;
    if !m.work_directory.is_absolute() || m.work_directory.components().count() < 3 {
        return Err(error());
    }
    private_dir(&m.work_directory)?;
    if request.operation == "probe" {
        return serde_json::to_value(probe(m)?).map_err(|_| error());
    }
    let i = request.instance.ok_or_else(error)?;
    if serde_json::to_value(m).ok() != serde_json::to_value(systemd_location(&i)?.0).ok() {
        return Err(error());
    }
    let dir = instance_dir(&i)?;
    private_dir(&dir)?;
    let lock = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(dir.join("operation.lock"))
        .map_err(|_| error())?;
    lock.try_lock()
        .map_err(|_| ControlError::new("DEPLOYMENT_OPERATION_IN_PROGRESS"))?;
    let state = match request.operation.as_str() {
        "inspect" => inspect(&i, &dir)?,
        "start" => start(&i, &dir)?,
        "stop" => stop(&i, &dir)?,
        _ => return Err(error()),
    };
    serde_json::to_value(state).map_err(|_| error())
}
fn set_quota(group: &Path, r: &Value) -> Result<()> {
    let cpu = r["cpu_cores"].as_f64().ok_or_else(error)?;
    if !cpu.is_finite() || cpu <= 0.0 {
        return Err(error());
    }
    fs::write(
        group.join("cpu.max"),
        format!("{} 100000", (cpu * 100000.0).ceil() as u64),
    )
    .map_err(|_| error())?;
    for (file, key) in [
        ("memory.max", "memory_bytes"),
        ("pids.max", "process_limit"),
    ] {
        fs::write(
            group.join(file),
            r[key].as_u64().ok_or_else(error)?.to_string(),
        )
        .map_err(|_| error())?;
    }
    fs::write(group.join("memory.swap.max"), "0").map_err(|_| error())
}
pub fn run_worker(marker: &Path) -> Result<()> {
    use std::os::unix::process::CommandExt;
    let i: ManagedWorker =
        serde_json::from_slice(&fs::read(marker).map_err(|_| error())?).map_err(|_| error())?;
    let dir = instance_dir(&i)?;
    if marker != dir.join("launch.json") {
        return Err(error());
    }
    verify_program(&i)?;
    let own = fs::read_to_string("/proc/self/cgroup").map_err(|_| error())?;
    let relative = own
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .ok_or_else(error)?;
    if !relative.ends_with(&unit(&i)) {
        return Err(ControlError::new("WORKER_NOT_IN_OWNED_UNIT"));
    }
    let root = Path::new("/sys/fs/cgroup").join(relative.trim_start_matches('/'));
    let daemon = root.join("daemon");
    let tasks = root.join("tasks");
    fs::create_dir_all(&daemon).map_err(|_| error())?;
    fs::create_dir_all(&tasks).map_err(|_| error())?;
    fs::write(daemon.join("cgroup.procs"), std::process::id().to_string()).map_err(|_| error())?;
    fs::write(root.join("cgroup.subtree_control"), "+cpu +memory +pids").map_err(|_| error())?;
    set_quota(&daemon, &i.template.control_resources)?;
    set_quota(&tasks, &i.registration["resource_capacity"])?;
    fs::write(tasks.join("cgroup.subtree_control"), "+cpu +memory +pids").map_err(|_| error())?;
    private_dir(&dir.join("sessions"))?;
    let mut config = i.template.config.clone();
    config["worker_id"] = json!(i.worker_id);
    config["endpoint"] = i.registration["endpoint"].clone();
    let address = config["endpoint"]
        .as_str()
        .unwrap()
        .split_once("://")
        .unwrap()
        .1
        .to_owned();
    config["listen"] = json!(address);
    config["database"] = json!(dir.join("worker.db"));
    config["files"] = json!(dir.join("files"));
    config["token_file"] = json!(dir.join("token"));
    config["runtime"]["session_directory"] = json!(dir.join("sessions"));
    for profile in config["runtime"]["process_profiles"]
        .as_object_mut()
        .ok_or_else(error)?
        .values_mut()
    {
        profile["cgroup_parent"] = json!(tasks);
    }
    for engine in ["docker", "podman"] {
        if let Some(container) = config["runtime"][engine].as_object_mut() {
            container.insert("cgroup_parent".into(), json!(tasks));
        }
    }
    use std::os::unix::fs::OpenOptionsExt;
    let mut token = fs::OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .mode(0o600)
        .open(dir.join("token"))
        .map_err(|_| error())?;
    token.write_all(i.token.as_bytes()).map_err(|_| error())?;
    token.sync_all().map_err(|_| error())?;
    save(&dir.join("worker.json"), &config)?;
    let _ = Command::new(systemd_location(&i)?.2)
        .args([
            "--config",
            dir.join("worker.json").to_str().ok_or_else(error)?,
        ])
        .exec();
    Err(error())
}
