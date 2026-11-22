//! Linux session drivers. All paths/executables here are administrator-owned;
//! only BackendSpec.resources and the resolved runtime come from the plan.
//! Dataset test evaluation logic is provided by installed Python packages.
use crate::ControlError;
use crate::Result;
use crate::ports::Backend;
use crate::process::CommandOutput;
use crate::process::run;
use serde_json::Value;
use serde_json::json;
use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::AtomicU64;
use std::sync::atomic::Ordering;
use std::time::Duration;
use std::time::Instant;
use uenv_contracts::u64_field;

mod activity;
pub use activity::{ActivityCounters, CpuCounters, Device, IoCounters, MAX_IO_DEVICES};
mod instance;
mod probe;

const OUTPUT_LIMIT: usize = 1024 * 1024;

fn cgroup_counter(contents: &str, name: &str) -> Option<u64> {
    contents.lines().find_map(|line| {
        let mut fields = line.split_whitespace();
        (fields.next()? == name).then(|| fields.next()?.parse().ok())?
    })
}

/// Whether any cgroup in the attempt subtree recorded a pids limit event.
/// Kernels mounted without hierarchical pids events (`pids_localevents`)
/// keep descendant events at the descendant, so the attempt root alone can
/// read a structural zero; a complete bounded subtree walk covers both
/// semantics. Returns `None` when the walk is incomplete, so callers must not
/// treat a partial zero as evidence that no limit event occurred.
fn pids_subtree_limit_hit(group: &Path) -> Option<bool> {
    let mut hit = false;
    let mut complete = true;
    let mut stack = vec![(group.to_path_buf(), 0_usize)];
    let mut visited = 0_usize;
    while let Some((directory, depth)) = stack.pop() {
        visited += 1;
        if visited > 256 {
            complete = false;
            break;
        }
        if let Ok(events) = fs::read_to_string(directory.join("pids.events"))
            && let Some(max_events) = cgroup_counter(&events, "max")
        {
            hit |= max_events > 0;
        } else {
            // A partial walk cannot prove that no descendant hit its limit.
            complete = false;
        }
        if depth < 8 {
            match fs::read_dir(&directory) {
                Ok(entries) => {
                    for entry in entries {
                        match entry {
                            Ok(entry) if entry.file_type().is_ok_and(|kind| kind.is_dir()) => {
                                stack.push((entry.path(), depth + 1));
                            }
                            Ok(_) => {}
                            Err(_) => complete = false,
                        }
                    }
                }
                Err(_) => complete = false,
            }
        } else {
            match fs::read_dir(&directory) {
                Ok(entries) => {
                    for entry in entries {
                        match entry {
                            Ok(entry) if entry.file_type().is_ok_and(|kind| kind.is_dir()) => {
                                // Do not silently treat children beyond the
                                // supported depth as an observed zero.
                                complete = false;
                            }
                            Ok(_) => {}
                            Err(_) => complete = false,
                        }
                    }
                }
                Err(_) => complete = false,
            }
        }
    }
    complete.then_some(hit)
}

fn checkpoint_process_tree(group: &Path) -> Result<std::collections::BTreeMap<u32, u64>> {
    let unsupported = || ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED");
    let mut result = std::collections::BTreeMap::new();
    let mut stack = vec![group.to_path_buf()];
    let mut visited = 0;
    while let Some(path) = stack.pop() {
        visited += 1;
        if visited > 256 {
            return Err(unsupported());
        }
        let pids = fs::read_to_string(path.join("cgroup.procs")).map_err(|_| unsupported())?;
        for text in pids.split_whitespace() {
            let pid: u32 = text.parse().map_err(|_| unsupported())?;
            let stat =
                fs::read_to_string(format!("/proc/{pid}/stat")).map_err(|_| unsupported())?;
            let (_, fields) = stat.rsplit_once(") ").ok_or_else(unsupported)?;
            let started: u64 = fields
                .split_whitespace()
                .nth(19)
                .ok_or_else(unsupported)?
                .parse()
                .map_err(|_| unsupported())?;
            result.insert(pid, started);
            if result.len() > 4096 {
                return Err(unsupported());
            }
        }
        for entry in fs::read_dir(path).map_err(|_| unsupported())? {
            let entry = entry.map_err(|_| unsupported())?;
            if entry.file_type().map_err(|_| unsupported())?.is_dir() {
                stack.push(entry.path());
            }
        }
    }
    Ok(result)
}

fn read_cgroup_memory_peak(group: &Path) -> std::io::Result<u64> {
    fs::read_to_string(group.join("memory.peak"))?
        .trim()
        .parse()
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))
}

fn read_cgroup_resource_sample(group: &Path) -> Option<Value> {
    // Dimensions are read independently: one unreadable file only marks its
    // own dimension missing/read_error and never discards the others.
    let mut sample = json!({});
    match read_cgroup_memory_peak(group) {
        Ok(peak) => {
            sample["memory_peak_bytes"] = json!(peak);
            sample["memory_status"] = json!("observed");
            if let Ok(events) = fs::read_to_string(group.join("memory.events"))
                && let Some(oom_kill) = cgroup_counter(&events, "oom_kill")
            {
                sample["oom_killed"] = json!(oom_kill > 0);
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            sample["memory_status"] = json!("missing")
        }
        Err(_) => sample["memory_status"] = json!("read_error"),
    }
    match fs::read_to_string(group.join("cpu.stat")) {
        Ok(cpu_stat) => {
            if let Some(cpu) = activity::cpu_counters(&cpu_stat) {
                sample["cpu_usage_usec"] = json!(cpu.usage_us);
                sample["cpu_status"] = json!("observed");
                let nr_throttled = cpu.throttled_periods;
                let throttled_usec = cpu.throttled_us;
                if let Some(value) = nr_throttled {
                    sample["cpu_nr_throttled"] = json!(value);
                }
                if let Some(value) = throttled_usec {
                    sample["cpu_throttled_usec"] = json!(value);
                }
                if nr_throttled.is_some() || throttled_usec.is_some() {
                    sample["cpu_throttled"] =
                        json!(nr_throttled.unwrap_or(0) > 0 || throttled_usec.unwrap_or(0) > 0);
                }
            } else {
                sample["cpu_status"] = json!("read_error");
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            sample["cpu_status"] = json!("missing")
        }
        Err(_) => sample["cpu_status"] = json!("read_error"),
    }
    match fs::read_to_string(group.join("pids.peak")) {
        Ok(text) => match text.trim().parse::<u64>() {
            Ok(peak) if peak > 0 => {
                sample["pids_peak"] = json!(peak);
                sample["process_status"] = json!("observed");
            }
            _ => sample["process_status"] = json!("read_error"),
        },
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            sample["process_status"] = json!("missing")
        }
        Err(_) => sample["process_status"] = json!("read_error"),
    }
    if sample["process_status"] == "observed" {
        match pids_subtree_limit_hit(group) {
            Some(hit) => sample["pids_limit_hit"] = json!(hit),
            None => sample["process_status"] = json!("read_error"),
        }
    }
    Some(sample)
}

/// Available unprivileged capacity of the actual local storage filesystem.
/// Reserved root blocks are intentionally excluded.
pub fn storage_capacity(path: &Path) -> Result<(u64, u64)> {
    use std::os::unix::ffi::OsStrExt;
    let device = fs::metadata(path)
        .map_err(|_| ControlError::new("STORAGE_CAPACITY_UNAVAILABLE"))?
        .dev();
    let path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| ControlError::new("INVALID_STORAGE_PATH"))?;
    // SAFETY: path is NUL terminated; statvfs initializes the C output.
    let available = unsafe {
        let mut info: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(path.as_ptr(), &mut info) != 0 {
            return Err(ControlError::new("STORAGE_CAPACITY_UNAVAILABLE"));
        }
        (info.f_bavail as u64).saturating_mul(if info.f_frsize == 0 {
            info.f_bsize as u64
        } else {
            info.f_frsize as u64
        })
    };
    Ok((device, available))
}

fn statvfs_tmpfs(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(path.as_os_str().as_bytes()).ok()?;
    // SAFETY: both structures are plain C outputs and path is NUL terminated.
    unsafe {
        let mut fs_info: libc::statfs = std::mem::zeroed();
        if libc::statfs(path.as_ptr(), &mut fs_info) != 0
            || fs_info.f_type as libc::c_long != 0x0102_1994
        {
            return None;
        }
        let mut info: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(path.as_ptr(), &mut info) != 0 {
            return None;
        }
        let block_size = if info.f_frsize == 0 {
            info.f_bsize as u64
        } else {
            info.f_frsize as u64
        };
        let total = (info.f_blocks as u64).checked_mul(block_size)?;
        let free = (info.f_bfree as u64).checked_mul(block_size)?;
        Some((total.saturating_sub(free.min(total)), total))
    }
}

fn combine_tmpfs_usage(
    workspace: Option<(u64, u64)>,
    scoring: Option<(u64, u64)>,
) -> Option<Value> {
    // One total budget: the workspace tmpfs is sized by `disk_bytes` and the
    // scoring tmpfs is mounted with only the workspace's remaining space.
    // Adding both quotas would double-count the same budget, so the quota
    // stays the workspace quota while usages add.
    let (workspace_used, workspace_quota) = workspace?;
    let scoring_used = scoring.map_or(0, |(used, _)| used);
    let used = workspace_used.saturating_add(scoring_used);
    let hit = workspace_used >= workspace_quota
        || scoring.is_some_and(|(used, quota)| used >= quota)
        || used >= workspace_quota;
    (workspace_quota > 0).then(|| {
        json!({
            "disk_used_bytes": used,
            "disk_quota_bytes": workspace_quota,
            "disk_quota_hit": hit,
        })
    })
}

// Isolated programs share writable task-local home/cache locations, never host ones.
const WORKSPACE_ENV: [(&str, &str); 3] = [
    ("HOME", "/workspace/.uenv-home"),
    ("XDG_CACHE_HOME", "/workspace/.uenv-cache"),
    ("TMPDIR", "/workspace/.uenv-tmp"),
];
// Libraries and test runners that cannot observe cgroup CPU quotas size pools from
// the host. These are task defaults, not a security boundary: the admitted
// cgroup quota remains authoritative and packages can use fewer threads.
const CPU_PARALLELISM_ENV: [&str; 11] = [
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "GOMAXPROCS",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    "MODIN_CPUS",
    "RAY_num_server_call_thread",
    "RAY_gcs_server_rpc_client_thread_num",
    "RAY_gcs_server_rpc_server_thread_num",
    "RAY_object_manager_rpc_threads_num",
];
mod program_files;

static SESSION_COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Clone)]
pub struct HostIsolation {
    pub bubblewrap: PathBuf,
    pub cgroup_parent: PathBuf,
}

/// Platform deployment inputs, never extra user fields in RunSpec.
#[derive(Clone)]
pub enum Engine {
    Process {
        profile_id: String,
        rootfs: PathBuf,
        bubblewrap: PathBuf,
        cgroup_parent: PathBuf,
    },
    Docker {
        executable: PathBuf,
        socket: PathBuf,
        isolation: HostIsolation,
    },
    Podman {
        executable: PathBuf,
        isolation: HostIsolation,
    },
}

/// One instance per attempt; shared implementation prevents three sets of
/// workspace, freeze, quota, timeout and cleanup semantics.
pub struct LinuxBackend {
    engine: Engine,
    root: PathBuf,
    session_id: String,
    scoring_generation: u64,
    scoring_bindings: Vec<crate::ports::ScoringBinding>,
    cgroup: Option<PathBuf>,
    mounted: Vec<PathBuf>,
    resources: Option<Value>,
    image: Option<String>,
    frozen: bool,
    companion_name: Option<String>,
    internet_access: bool,
    scoring_internet_access: bool,
    prepared_images: Vec<crate::images::PreparedImage>,
    /// tmpfs usage captured at lifecycle boundaries: the workspace when it
    /// is frozen read-only and the scoring mount just before it is
    /// unmounted. The final resource sample prefers these over a late
    /// statvfs that would miss the already-unmounted scoring space.
    workspace_disk_boundary: Option<(u64, u64)>,
    final_resource_sample: Option<Value>,
    scoring_disk_boundary: Option<(u64, u64)>,
    checkpoint_processes: Option<std::collections::BTreeMap<u32, u64>>,
}

pub(crate) fn validate_image_platform(bytes: &[u8], architecture: &str) -> Result<()> {
    let expected = match architecture {
        "x86_64" => "linux/amd64",
        "aarch64" => "linux/arm64",
        _ => return Err(ControlError::new("WORKER_ARCHITECTURE_UNSUPPORTED")),
    };
    if std::str::from_utf8(bytes).ok().map(str::trim) != Some(expected) {
        return Err(ControlError::new("IMAGE_PLATFORM_MISMATCH"));
    }
    Ok(())
}

fn io_error(_: std::io::Error) -> ControlError {
    ControlError::new("BACKEND_IO_FAILED")
}

fn command(executable: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut cmd = Command::new(executable);
    cmd.env_clear().env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin");
    cmd
}

fn checked(cmd: &mut Command, timeout_ms: u64) -> Result<CommandOutput> {
    let output = run(cmd, timeout_ms, OUTPUT_LIMIT)?;
    if output.exit_code != 0 {
        return Err(ControlError::new("BACKEND_COMMAND_FAILED"));
    }
    Ok(output)
}

impl LinuxBackend {
    /// Capture trusted role processes before prepare/reset/tool code executes.
    /// The frozen checkpoint boundary must contain exactly these process
    /// identities. Detached tool descendants are still in the task cgroup.
    pub fn capture_checkpoint_processes(&mut self) {
        self.checkpoint_processes = self
            .cgroup
            .as_ref()
            .and_then(|group| checkpoint_process_tree(group).ok());
    }

    // Full task networking deliberately uses the Worker's network namespace.
    // No proxy, domain/port filter or host firewall mutation is involved.
    fn enable_process_network(cmd: &mut Command, rootfs: &Path) -> Result<()> {
        if !rootfs.join("etc/resolv.conf").is_file() {
            return Err(ControlError::new("NETWORK_RESOLVER_MOUNT_POINT_MISSING"));
        }
        let resolver = Path::new("/etc/resolv.conf")
            .canonicalize()
            .map_err(|_| ControlError::new("NETWORK_RESOLVER_UNAVAILABLE"))?;
        if !resolver.is_file() {
            return Err(ControlError::new("NETWORK_RESOLVER_UNAVAILABLE"));
        }
        cmd.arg("--share-net")
            .arg("--ro-bind")
            .arg(resolver)
            .arg("/etc/resolv.conf");
        Ok(())
    }

    fn host_isolation(engine: &Engine) -> (&Path, &Path) {
        match engine {
            Engine::Process {
                bubblewrap,
                cgroup_parent,
                ..
            } => (bubblewrap, cgroup_parent),
            Engine::Docker { isolation, .. } | Engine::Podman { isolation, .. } => {
                (&isolation.bubblewrap, &isolation.cgroup_parent)
            }
        }
    }
    fn roles_group(&self) -> Result<PathBuf> {
        Ok(self
            .cgroup
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?
            .join("roles"))
    }
    /// Expose only this attempt's enforced limits, never the host cgroup tree.
    /// Libraries such as joblib use cpu.max to size their worker pools.
    fn mount_resource_view(&self, cmd: &mut Command, rootfs: &Path) -> Result<()> {
        let mount = rootfs.join("sys");
        if !mount.is_dir() || mount.is_symlink() {
            return Err(ControlError::new("RESOURCE_MOUNT_POINT_MISSING"));
        }
        let group = self
            .cgroup
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?;
        cmd.args([
            "--tmpfs",
            "/sys",
            "--dir",
            "/sys/fs",
            "--dir",
            "/sys/fs/cgroup",
        ]);
        // Command and role subgroups inherit these aggregate limits. Their own
        // cpu.max is "max", so exposing the child would hide the real quota.
        for field in ["cpu.max", "memory.max", "memory.swap.max", "pids.max"] {
            cmd.arg("--ro-bind")
                .arg(group.join(field))
                .arg(format!("/sys/fs/cgroup/{field}"));
        }
        cmd.args(["--remount-ro", "/sys"]);
        Ok(())
    }

    fn create_resource_group(&mut self, resources: &Value, cpu: f64) -> Result<()> {
        let parent = Self::host_isolation(&self.engine)
            .1
            .canonicalize()
            .map_err(io_error)?;
        let group = parent.join(&self.session_id);
        fs::create_dir(&group).map_err(io_error)?;
        self.cgroup = Some(group.clone());
        for field in [
            "cpu.max",
            "memory.max",
            "memory.swap.max",
            "pids.max",
            "cgroup.kill",
        ] {
            if !group.join(field).exists() {
                return Err(ControlError::new("CGROUP_CONTROLLER_UNAVAILABLE"));
            }
        }
        fs::write(
            group.join("cpu.max"),
            format!("{} 100000", (cpu * 100000.0).ceil().max(1000.0) as u64),
        )
        .map_err(io_error)?;
        fs::write(
            group.join("memory.max"),
            resources["memory_bytes"].to_string(),
        )
        .map_err(io_error)?;
        fs::write(group.join("memory.swap.max"), "0").map_err(io_error)?;
        fs::write(
            group.join("pids.max"),
            resources["process_limit"].to_string(),
        )
        .map_err(io_error)?;
        // Empty aggregate node applies one quota to roles and container descendants.
        fs::write(group.join("cgroup.subtree_control"), "+cpu +memory +pids").map_err(io_error)?;
        // Observability is optional on hosts without an I/O controller.
        let _ = fs::write(group.join("cgroup.subtree_control"), "+io");
        fs::create_dir(group.join("roles")).map_err(io_error)?;
        Ok(())
    }
    /// Ad-hoc sessions use the same durable probe ownership as Worker probes.
    pub fn new(engine: Engine, session_parent: &Path) -> Result<Self> {
        Self::for_probe(engine, session_parent)
    }

    /// Resource names derive from the admitted plan, including attempt_id.
    /// Persist ownership before creating mounts, resource groups or processes.
    pub fn for_attempt(engine: Engine, parent: &Path, plan: &Value) -> Result<Self> {
        let scoring_internet_access = plan
            .get("scoring_internet_access")
            .map(|value| {
                value
                    .as_bool()
                    .ok_or_else(|| ControlError::new("INVALID_SCORING_INTERNET_ACCESS"))
            })
            .transpose()?
            .unwrap_or(false);
        let parent = parent.canonicalize().map_err(io_error)?;
        let session_id = Self::attempt_name(plan, &parent)?;
        let owner = Self::owner(&engine, plan)?;
        Self::owned_session(engine, &parent, session_id, &owner, scoring_internet_access)
    }

    fn owned_session(
        engine: Engine,
        parent: &Path,
        session_id: String,
        owner: &Value,
        scoring_internet_access: bool,
    ) -> Result<Self> {
        let root = parent.join(&session_id);
        // Set the private mode atomically with mkdir: a crash before writing
        // ownership must never strand an otherwise empty mode-0755 directory.
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&root)
            .map_err(io_error)?;
        uenv_common::storage::write_immutable(
            &root.join("owner.json"),
            &uenv_contracts::canonical_bytes(owner)?,
        )?;
        fs::File::open(&parent)
            .and_then(|f| f.sync_all())
            .map_err(io_error)?;
        Ok(Self {
            engine,
            root,
            session_id,
            scoring_generation: 0,
            scoring_bindings: vec![],
            cgroup: None,
            mounted: vec![],
            resources: None,
            image: None,
            frozen: false,
            companion_name: None,
            internet_access: false,
            scoring_internet_access,
            prepared_images: vec![],
            workspace_disk_boundary: None,
            final_resource_sample: None,
            scoring_disk_boundary: None,
            checkpoint_processes: None,
        })
    }

    /// Read-only scope membership for the Worker's existing memory observation.
    /// Missing/pending scopes are never credited as already observed leases.
    pub fn observes_attempt(engines: &[Engine], parent: &Path, plan: &Value) -> Result<bool> {
        let parent = parent.canonicalize().map_err(io_error)?;
        let Some(engine) = Self::configured_owner_engine(engines, &parent, plan, false)? else {
            return Ok(false);
        };
        Ok(Self::host_isolation(&engine)
            .1
            .join(Self::attempt_name(plan, &parent)?)
            .join("memory.current")
            .is_file())
    }

    pub fn attempt_memory(engines: &[Engine], parent: &Path, plan: &Value) -> Result<Option<u64>> {
        Ok(Self::attempt_memory_reading(engines, parent, plan, false)?.map(|(bytes, _)| bytes))
    }

    pub fn attempt_memory_reading(
        engines: &[Engine],
        parent: &Path,
        plan: &Value,
        events: bool,
    ) -> Result<Option<(u64, Option<u64>)>> {
        let Some(group) = Self::attempt_cgroup(engines, parent, plan)? else {
            return Ok(None);
        };
        Self::read_attempt_memory(&group, events)
    }

    fn attempt_cgroup(engines: &[Engine], parent: &Path, plan: &Value) -> Result<Option<PathBuf>> {
        let parent = parent.canonicalize().map_err(io_error)?;
        let Some(engine) = Self::configured_owner_engine(engines, &parent, plan, false)? else {
            return Ok(None);
        };
        Ok(Some(
            Self::host_isolation(&engine)
                .1
                .join(Self::attempt_name(plan, &parent)?),
        ))
    }

    pub fn read_attempt_activity(group: &Path) -> ActivityCounters {
        activity::read_activity(group)
    }

    pub fn read_attempt_memory_peak(group: &Path) -> Option<u64> {
        read_cgroup_memory_peak(group).ok()
    }

    pub fn read_attempt_memory(group: &Path, events: bool) -> Result<Option<(u64, Option<u64>)>> {
        let path = group.join("memory.current");
        let value = match fs::read_to_string(&path) {
            Ok(value) => value,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(io_error(error)),
        };
        let bytes = value
            .trim()
            .parse()
            .map_err(|_| ControlError::new("RESOURCE_OBSERVATION_INVALID"))?;
        let max_events = events
            .then(|| fs::read_to_string(path.with_file_name("memory.events")).ok())
            .flatten()
            .and_then(|s| cgroup_counter(&s, "max"));
        Ok(Some((bytes, max_events)))
    }
    fn attempt_name(plan: &Value, parent: &Path) -> Result<String> {
        let mut identity = plan.clone();
        if let Some(object) = identity.as_object_mut() {
            object.remove("checkpoint_resume");
        }
        Ok(format!(
            "uenv-{}",
            uenv_contracts::digest(&json!([parent, identity]))?.trim_start_matches("sha256:")
        ))
    }

    fn owner(engine: &Engine, plan: &Value) -> Result<Value> {
        let mut owner = Self::driver_owner(engine)?;
        owner["plan_digest"] = plan["plan_digest"].clone();
        Ok(owner)
    }

    fn driver_owner(engine: &Engine) -> Result<Value> {
        let parent = Self::host_isolation(engine).1;
        let driver = match engine {
            Engine::Process {
                profile_id,
                rootfs,
                bubblewrap,
                ..
            } => {
                json!({"kind":"process","profile_id":profile_id,"rootfs":rootfs,"bubblewrap":bubblewrap})
            }
            Engine::Docker {
                executable,
                socket,
                isolation,
            } => {
                json!({"kind":"docker","executable":executable,"socket":socket,"bubblewrap":isolation.bubblewrap})
            }
            Engine::Podman {
                executable,
                isolation,
            } => json!({"kind":"podman","executable":executable,"bubblewrap":isolation.bubblewrap}),
        };
        Ok(json!({"driver":driver,
            "cgroup_parent":parent.canonicalize().map_err(io_error)?}))
    }

    /// Match the durable owner to a configured driver before reclaiming resources.
    /// Dataset compatibility bindings may change while an old attempt still exists.
    pub fn recover_configured_attempt(
        engines: Vec<Engine>,
        parent: &Path,
        plan: &Value,
    ) -> Result<()> {
        let parent = parent.canonicalize().map_err(io_error)?;
        if let Some(engine) = Self::configured_owner_engine(&engines, &parent, plan, true)? {
            return Self::recover_attempt(engine, &parent, plan);
        }
        for engine in engines {
            Self::recover_attempt(engine, &parent, plan)?;
        }
        Ok(())
    }

    fn configured_owner_engine(
        engines: &[Engine],
        parent: &Path,
        plan: &Value,
        allow_legacy: bool,
    ) -> Result<Option<Engine>> {
        if engines.is_empty() {
            return Err(ControlError::new("BACKEND_ROLE_DRIVER_UNAVAILABLE"));
        }
        let marker = parent
            .join(Self::attempt_name(plan, parent)?)
            .join("owner.json");
        let actual: Value = match fs::read(marker) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .map_err(|_| ControlError::new("RESOURCE_OWNER_INVALID"))?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(io_error(error)),
        };
        for engine in engines {
            let expected = Self::owner(engine, plan)?;
            let legacy = allow_legacy
                && matches!(engine, Engine::Process { .. })
                && actual.as_object().is_some_and(|o| o.len() == 2)
                && actual["plan_digest"] == expected["plan_digest"]
                && actual["cgroup_parent"] == expected["cgroup_parent"];
            if actual == expected || legacy {
                return Ok(Some(engine.clone()));
            }
        }
        Err(ControlError::new("RESOURCE_OWNER_MISMATCH"))
    }

    /// Only the exact, owner-verified attempt may be reclaimed at startup.
    pub fn recover_attempt(engine: Engine, parent: &Path, plan: &Value) -> Result<()> {
        let parent = parent.canonicalize().map_err(io_error)?;
        let session_id = Self::attempt_name(plan, &parent)?;
        let root = parent.join(&session_id);
        let expected = Self::owner(&engine, plan)?;
        let group = Path::new(expected["cgroup_parent"].as_str().unwrap()).join(&session_id);
        if !root.exists() {
            return if group.exists() {
                Err(ControlError::new("RESOURCE_OWNER_MISSING"))
            } else {
                Ok(())
            };
        }
        let metadata = fs::symlink_metadata(&root).map_err(io_error)?;
        if !metadata.is_dir()
            || metadata.permissions().mode() & 0o077 != 0
            || metadata.uid() != fs::metadata(&parent).map_err(io_error)?.uid()
        {
            return Err(ControlError::new("RESOURCE_OWNER_INVALID"));
        }
        let marker = root.join("owner.json");
        if !marker.exists() {
            // Crash between mkdir and ownership write; no resources can have started.
            if group.exists() || !mounts_below(&root)?.is_empty() {
                return Err(ControlError::new("RESOURCE_OWNER_MISSING"));
            }
            let entries = fs::read_dir(&root)
                .map_err(io_error)?
                .collect::<std::io::Result<Vec<_>>>()
                .map_err(io_error)?;
            if entries.iter().any(|e| {
                !e.file_name().to_string_lossy().starts_with(".pending-")
                    || !e.file_type().is_ok_and(|t| t.is_file())
            }) {
                return Err(ControlError::new("RESOURCE_OWNER_MISSING"));
            }
            for entry in entries {
                fs::remove_file(entry.path()).map_err(io_error)?;
            }
            return fs::remove_dir(&root).map_err(io_error);
        }
        let actual: Value = serde_json::from_slice(&fs::read(&marker).map_err(io_error)?)
            .map_err(|_| ControlError::new("RESOURCE_OWNER_INVALID"))?;
        let old_process_owner = matches!(engine, Engine::Process { .. })
            && actual.as_object().is_some_and(|o| o.len() == 2)
            && actual["plan_digest"] == expected["plan_digest"]
            && actual["cgroup_parent"] == expected["cgroup_parent"];
        if actual != expected && !old_process_owner {
            return Err(ControlError::new("RESOURCE_OWNER_MISMATCH"));
        }
        Self::recover_owned_session(engine, root, session_id, group)
    }

    fn recover_owned_session(
        engine: Engine,
        root: PathBuf,
        session_id: String,
        group: PathBuf,
    ) -> Result<()> {
        let all = mounts_below(&root)?;
        let mut mounted = Vec::new();
        for name in ["workspace", "candidate", "scoring"] {
            let path = root.join(name);
            if all.contains(&path) {
                mounted.push(path);
            }
        }
        if all.len() != mounted.len() {
            return Err(ControlError::new("UNEXPECTED_ATTEMPT_MOUNT"));
        }
        let mut backend = Self {
            engine,
            root,
            session_id,
            scoring_generation: 0,
            scoring_bindings: vec![],
            cgroup: group.exists().then_some(group),
            mounted,
            resources: None,
            image: None,
            frozen: false,
            companion_name: None,
            internet_access: false,
            scoring_internet_access: false,
            prepared_images: vec![],
            workspace_disk_boundary: None,
            final_resource_sample: None,
            scoring_disk_boundary: None,
            checkpoint_processes: None,
        };
        backend.close()
    }

    /// Trusted host-side transport still belongs to the attempt's resource group.
    pub fn managed_command(&self, argv: &[String]) -> Result<Command> {
        if argv.is_empty() {
            return Err(ControlError::new("EMPTY_COMMAND"));
        }
        let group = self.roles_group()?;
        let mut cmd = command("/bin/sh");
        cmd.args([
            "-c",
            "printf '%s' \"$$\" > \"$1/cgroup.procs\" || exit 125; shift; exec \"$@\"",
            "uenv",
        ])
        .arg(group)
        .args(argv);
        Ok(cmd)
    }

    /// Grading permission belongs to the locked plan, independently of task access.
    fn role_internet_access(&self, role: &str) -> bool {
        match role {
            "sandbox" => self.scoring_internet_access,
            "agent" | "environment" | "external_service" => self.internet_access,
            _ => false,
        }
    }

    /// Start a long-lived role inside the attempt's resource group. The
    /// administrator provisions SDK dependencies into a read-only rootfs.
    /// Agent, Environment and local tools share the task role and workspace.
    /// Scorer remains isolated; private tests run in a separate scoring workspace.
    pub fn role_command(
        &self,
        role: &str,
        platform_rootfs: &Path,
        package_directory: &Path,
        argv: &[String],
        bootstrap: &str,
        timeout_ms: u64,
    ) -> Result<Command> {
        if !matches!(
            role,
            "agent" | "environment" | "scorer" | "sandbox" | "external_service"
        ) || argv.is_empty()
        {
            return Err(ControlError::new("INVALID_ROLE_COMMAND"));
        }
        if matches!(role, "agent" | "environment" | "sandbox")
            && matches!(self.engine, Engine::Docker { .. } | Engine::Podman { .. })
        {
            return self.container_role_command(
                role,
                platform_rootfs,
                package_directory,
                argv,
                bootstrap,
                timeout_ms,
            );
        }
        let (bubblewrap, _) = Self::host_isolation(&self.engine);
        let rootfs = match &self.engine {
            Engine::Process { rootfs, .. }
                if matches!(role, "agent" | "environment" | "sandbox") =>
            {
                rootfs.as_path()
            }
            _ => platform_rootfs,
        };
        let cgroup = self.roles_group()?;
        let mut cmd = command("/bin/sh");
        cmd.args([
            "-c",
            "printf '%s' \"$$\" > \"$1/cgroup.procs\" || exit 125; shift; exec \"$@\"",
            "uenv",
        ])
        .arg(cgroup)
        .arg(bubblewrap)
        .args([
            "--unshare-all",
            "--unshare-user",
            "--die-with-parent",
            "--new-session",
            "--disable-userns",
            "--cap-drop",
            "ALL",
            "--clearenv",
            "--ro-bind",
        ])
        .arg(rootfs)
        .arg("/")
        .args(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]);
        self.mount_resource_view(&mut cmd, rootfs)?;
        // These two reserved mount points are prepared by the administrator.
        // A writable staging parent lets bwrap create package subdirectories
        // even when the selected task rootfs has no UEnv installation.
        if !rootfs.join("opt/uenv").is_dir() || !rootfs.join("packages").is_dir() {
            return Err(ControlError::new("ROLE_MOUNT_POINT_MISSING"));
        }
        cmd.args(["--tmpfs", "/opt/uenv", "--tmpfs", "/packages"]);
        for (source, destination) in
            Self::role_mounts(platform_rootfs, package_directory, bootstrap, &argv[0])?
        {
            cmd.arg("--ro-bind").arg(source).arg(destination);
        }
        cmd.args(["--remount-ro", "/opt/uenv", "--remount-ro", "/packages"]);
        if self.role_internet_access(role) {
            Self::enable_process_network(&mut cmd, rootfs)?;
        }

        if matches!(role, "agent" | "environment" | "sandbox") {
            cmd.arg("--bind")
                .arg(self.root.join(if role == "sandbox" {
                    "scoring"
                } else {
                    "workspace"
                }))
                .arg("/workspace");
        } else {
            cmd.args(["--tmpfs", "/workspace"]);
        }
        if role == "sandbox" && !self.scoring_bindings.is_empty() {
            for (source, destination) in self.scoring_binding_paths(&self.scoring_bindings)? {
                cmd.arg("--bind").arg(source).arg(destination);
            }
        }
        self.process_workspace_environment(&mut cmd)?;
        cmd.args(["--setenv", "DO_NOT_TRACK", "1"]);
        if !self.role_internet_access(role) {
            cmd.args(["--setenv", "HF_HUB_OFFLINE", "1"]);
        }
        cmd.args([
            "--chdir",
            "/workspace",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--setenv",
            "UENV_BOOTSTRAP",
            bootstrap,
            "--uid",
            "65534",
            "--gid",
            "65534",
            "--",
        ])
        .args(argv);
        Ok(cmd)
    }

    fn workspace_environment(&self) -> Result<Vec<(&'static str, String)>> {
        let resources = self
            .resources
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?;
        // open_with_workspace_probe already validates this admitted CPU limit.
        // A fractional quota still needs one thread; otherwise stay within the
        // integral part of the budget instead of rounding into oversubscription.
        let cpu = resources["cpu_cores"]
            .as_f64()
            .ok_or_else(|| ControlError::new("INVALID_CPU_LIMIT"))?;
        let threads = cpu.floor().max(1.0).to_string();
        Ok(WORKSPACE_ENV
            .into_iter()
            .map(|(name, value)| (name, value.to_owned()))
            .chain(
                CPU_PARALLELISM_ENV
                    .into_iter()
                    .map(|name| (name, threads.clone())),
            )
            .collect())
    }

    fn process_workspace_environment(&self, cmd: &mut Command) -> Result<()> {
        for (name, value) in self.workspace_environment()? {
            cmd.args(["--setenv", name, &value]);
        }
        Ok(())
    }

    fn create_container(&self, name: &str, cmd: &mut Command, timeout_ms: u64) -> Result<()> {
        self.create_container_checked(name, cmd, timeout_ms, || Ok(()))
    }

    fn create_container_checked(
        &self,
        name: &str,
        cmd: &mut Command,
        timeout_ms: u64,
        check: impl Fn() -> Result<()>,
    ) -> Result<()> {
        // Creation and starting are separate requests. If creation times out,
        // no later daemon completion can start task code.
        uenv_common::storage::write_immutable(
            &self.root.join(format!("create-{name}.pending")),
            name.as_bytes(),
        )?;
        let created = match crate::process::run_checked(cmd, timeout_ms, OUTPUT_LIMIT, check)
            .and_then(|output| {
                if output.exit_code == 0 {
                    Ok(output)
                } else {
                    Err(ControlError::new("BACKEND_COMMAND_FAILED"))
                }
            }) {
            Ok(created) => created,
            Err(error) => {
                // spawn() failed before any engine executable ran. Unlike an
                // unanswered create, this is durable evidence of no request.
                if error.code == "PROCESS_START_FAILED" {
                    uenv_common::storage::write_immutable(
                        &self.root.join(format!("create-{name}.not-started")),
                        name.as_bytes(),
                    )?;
                }
                return Err(error);
            }
        };
        let id = std::str::from_utf8(&created.stdout)
            .map_err(|_| ControlError::new("CONTAINER_ID_INVALID"))?
            .trim();
        if id.len() != 64 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(ControlError::new("CONTAINER_ID_INVALID"));
        }
        uenv_common::storage::write_immutable(
            &self.root.join(format!("create-{name}.ack")),
            id.as_bytes(),
        )?;
        Ok(())
    }

    fn start_container(&self, name: &str, interactive: bool) -> Result<Command> {
        let engine = self.engine_command()?;
        let argv: Vec<String> = std::iter::once(engine.get_program())
            .chain(engine.get_args())
            .map(|s| s.to_string_lossy().into_owned())
            .collect();
        let mut cmd = self.managed_command(&argv)?;
        cmd.args(["start", "--attach"]);
        if interactive {
            cmd.arg("--interactive");
        }
        cmd.arg(name);
        Ok(cmd)
    }

    fn cleanup_container_record(&self, name: &str) -> Result<()> {
        let pending = self.root.join(format!("create-{name}.pending"));
        let ack = self.root.join(format!("create-{name}.ack"));
        let cleaned = self.root.join(format!("create-{name}.cleaned"));
        let not_started = self.root.join(format!("create-{name}.not-started"));
        if cleaned.exists() {
            return Ok(());
        }
        let removed = self.remove_owned_container(name, 60_000)?;
        if pending.exists() {
            if fs::read(&pending).map_err(io_error)? != name.as_bytes() {
                return Err(ControlError::new("CONTAINER_OWNER_INVALID"));
            }
            // An absent container after an unanswered create is not evidence
            // that creation failed. Preserve the intent and reservation for recovery.
            if !removed && !ack.exists() {
                if !not_started.exists() {
                    return Err(ControlError::new("CONTAINER_CREATION_UNCONFIRMED"));
                }
                if fs::read(&not_started).map_err(io_error)? != name.as_bytes() {
                    return Err(ControlError::new("CONTAINER_OWNER_INVALID"));
                }
            }
            // Keep the durable confirmation until removing the whole owned
            // session. A crash between unlinking two markers cannot recreate
            // an ambiguous pending record after the container was deleted.
            uenv_common::storage::write_immutable(&cleaned, b"cleaned")?;
        }
        Ok(())
    }

    fn cleanup_containers(&self) -> Result<()> {
        if !matches!(self.engine, Engine::Docker { .. } | Engine::Podman { .. })
            || !self.root.exists()
        {
            return Ok(());
        }
        let mut names = Vec::new();
        for entry in fs::read_dir(&self.root).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            let filename = entry.file_name();
            let Some(name) = filename
                .to_str()
                .and_then(|s| s.strip_prefix("create-"))
                .and_then(|s| s.strip_suffix(".pending"))
            else {
                continue;
            };
            let allowed = ["agent", "environment", "companion", "instance"]
                .iter()
                .any(|role| name == format!("{}-{role}", self.session_id))
                || ["command", "sandbox"].iter().any(|role| {
                    name.strip_prefix(&format!("{}-{role}-", self.session_id))
                        .is_some_and(|n| n.parse::<u64>().is_ok())
                });
            if !allowed || !entry.file_type().map_err(io_error)?.is_file() {
                return Err(ControlError::new("CONTAINER_OWNER_INVALID"));
            }
            names.push(name.to_owned());
        }
        // Remove namespace consumers before the companion that owns the namespace.
        names.sort_by_key(|name| (name.ends_with("-companion"), name.clone()));
        for name in names {
            self.cleanup_container_record(&name)?;
        }
        Ok(())
    }

    fn container_owner(&self) -> Result<String> {
        uenv_contracts::digest(&json!({"root":self.root,"session_id":self.session_id}))
    }

    fn container_command(&self, role: &str, name: &str, workspace: &Path) -> Result<Command> {
        let resources = self
            .resources
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?;
        let parent = self
            .cgroup
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?
            .strip_prefix("/sys/fs/cgroup")
            .map_err(|_| ControlError::new("CGROUP_PATH_UNSUPPORTED"))?;
        let engine = self.engine_command()?;
        let argv: Vec<String> = std::iter::once(engine.get_program())
            .chain(engine.get_args())
            .map(|s| s.to_string_lossy().into_owned())
            .collect();
        let mut cmd = self.managed_command(&argv)?;
        let network = if name == format!("{}-agent", self.session_id) {
            self.companion_name
                .as_ref()
                .map(|n| format!("container:{n}"))
        } else if name == format!("{}-companion", self.session_id) {
            Some(
                if self.internet_access {
                    "bridge"
                } else {
                    "none"
                }
                .into(),
            )
        } else {
            None
        };
        cmd.args(["create", "--name"])
            .arg(name)
            .args(["--label"])
            .arg(format!("uenv.session_digest={}", self.container_owner()?))
            .args([
                "--pull",
                "never",
                "--network",
                network
                    .as_deref()
                    .unwrap_or(if self.role_internet_access(role) {
                        "host"
                    } else {
                        "none"
                    }),
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--cgroupns",
                "private",
                "--log-driver",
                "none",
            ])
            .arg("--cgroup-parent")
            .arg(format!("/{}", parent.display()))
            .arg("--cpus")
            .arg(resources["cpu_cores"].to_string())
            .arg("--memory")
            .arg(resources["memory_bytes"].to_string())
            .arg("--memory-swap")
            .arg(resources["memory_bytes"].to_string())
            .arg("--pids-limit")
            .arg(resources["process_limit"].to_string())
            .args([
                "--tmpfs",
                // Roles run as uid 65534. Do not inherit a task image's 0755
                // /tmp permissions: HOME and framework caches must be writable.
                "/tmp:rw,nosuid,nodev,size=268435456,mode=1777",
                "--workdir",
                "/workspace",
                "--mount",
            ])
            .arg(format!(
                "type=bind,src={},dst=/workspace",
                workspace.display()
            ));
        for (name, value) in self.workspace_environment()? {
            cmd.arg("--env").arg(format!("{name}={value}"));
        }
        Ok(cmd)
    }

    // Platform code is mounted identically for Process, Docker and Podman.
    // The optional portable interpreter never changes task-command PATH.
    fn role_mounts(
        platform: &Path,
        package: &Path,
        bootstrap: &str,
        interpreter: &str,
    ) -> Result<Vec<(PathBuf, PathBuf)>> {
        let platform = platform.canonicalize().map_err(io_error)?;
        let settings: Value = serde_json::from_str(bootstrap)
            .map_err(|_| ControlError::new("INVALID_ROLE_BOOTSTRAP"))?;
        let mut destinations = std::collections::BTreeSet::new();
        destinations.insert(package.to_path_buf());
        if let Some(packages) = settings.get("component_packages").and_then(Value::as_array) {
            for installed in packages {
                destinations.insert(PathBuf::from(uenv_contracts::string(
                    installed,
                    "directory",
                )?));
            }
        }
        if let Some(agent) = settings
            .get("agent_package")
            .filter(|value| !value.is_null())
        {
            destinations.insert(PathBuf::from(uenv_contracts::string(agent, "directory")?));
        }
        for destination in &destinations {
            if !destination.starts_with("/packages") || destination == Path::new("/packages") {
                return Err(ControlError::new("INVALID_INSTALLED_PACKAGE_PATH"));
            }
        }
        destinations.insert(PathBuf::from("/opt/uenv/python"));
        if Path::new(interpreter).starts_with("/opt/uenv/runtime") {
            destinations.insert(PathBuf::from("/opt/uenv/runtime"));
        }
        destinations
            .into_iter()
            .map(|destination| {
                let relative = destination
                    .strip_prefix("/")
                    .map_err(|_| ControlError::new("INVALID_INSTALLED_PACKAGE_PATH"))?;
                if relative
                    .components()
                    .any(|c| !matches!(c, std::path::Component::Normal(_)))
                {
                    return Err(ControlError::new("INVALID_INSTALLED_PACKAGE_PATH"));
                }
                let source = platform.join(relative).canonicalize().map_err(io_error)?;
                if !source.starts_with(&platform)
                    || !source.is_dir()
                    || source.to_string_lossy().contains(',')
                    || destination.to_string_lossy().contains(',')
                {
                    return Err(ControlError::new("INSTALLED_PACKAGE_PATH_ESCAPE"));
                }
                Ok((source, destination))
            })
            .collect()
    }

    fn role_container_name(&self, role: &str) -> String {
        if role == "sandbox" {
            format!("{}-sandbox-{}", self.session_id, self.scoring_generation)
        } else {
            format!("{}-{role}", self.session_id)
        }
    }

    fn container_role_command(
        &self,
        role: &str,
        platform: &Path,
        package: &Path,
        argv: &[String],
        bootstrap: &str,
        timeout_ms: u64,
    ) -> Result<Command> {
        let mounts = Self::role_mounts(platform, package, bootstrap, &argv[0])?;
        let mut cmd = self.container_command(
            role,
            &self.role_container_name(role),
            &self.root.join(if role == "sandbox" {
                "scoring"
            } else {
                "workspace"
            }),
        )?;
        for (source, destination) in mounts {
            cmd.arg("--mount").arg(format!(
                "type=bind,src={},dst={},readonly",
                source.display(),
                destination.display()
            ));
        }
        if role == "sandbox" && !self.scoring_bindings.is_empty() {
            for (source, destination) in self.scoring_binding_paths(&self.scoring_bindings)? {
                cmd.arg("--mount").arg(format!(
                    "type=bind,src={},dst={}",
                    source.display(),
                    destination.display()
                ));
            }
        }
        if !self.role_internet_access(role) {
            cmd.args(["--env", "HF_HUB_OFFLINE=1"]);
        }
        cmd.arg("--interactive")
            .args([
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                "--env",
                "DO_NOT_TRACK=1",
            ])
            .arg("--env")
            .arg(format!("UENV_BOOTSTRAP={bootstrap}"))
            .arg("--entrypoint")
            .arg(&argv[0])
            .arg(
                self.image
                    .as_ref()
                    .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?,
            )
            .args(&argv[1..]);
        let name = self.role_container_name(role);
        self.create_container(&name, &mut cmd, timeout_ms)?;
        self.start_container(&name, true)
    }

    /// A package-declared service in the same attempt, never a second scheduler job.
    pub fn start_companion(&mut self, spec: &Value, timeout_ms: u64) -> Result<String> {
        if matches!(self.engine, Engine::Process { .. }) {
            return Err(ControlError::new("COMPANION_BACKEND_UNSUPPORTED"));
        }
        if self.companion_name.is_some() {
            return Err(ControlError::new("COMPANION_ALREADY_STARTED"));
        }
        uenv_contracts::ContractSchema::bundled().validate("CompanionContainer", spec)?;
        let started = Instant::now();
        let remaining = || {
            timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|n| *n > 0)
                .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))
        };
        let image = uenv_contracts::string(spec, "image")?;
        let image = self.prepare_image(image, remaining)?;
        let argv: Vec<String> = serde_json::from_value(spec["argv"].clone())
            .map_err(|_| ControlError::new("INVALID_COMPANION_COMMAND"))?;
        let name = format!("{}-companion", self.session_id);
        let mut cmd =
            self.container_command("external_service", &name, &self.root.join("workspace"))?;
        cmd.args(["--entrypoint", &argv[0]])
            .arg(image)
            .args(&argv[1..]);
        self.create_container(&name, &mut cmd, remaining()?)?;
        checked(self.engine_command()?.args(["start", &name]), remaining()?)?;
        self.companion_name = Some(name);
        Ok(format!("http://127.0.0.1:{}", u64_field(spec, "port")?))
    }

    fn owned_container_id(&self, name: &str, timeout_ms: u64) -> Result<Option<String>> {
        self.engine.owned_container_id(
            name,
            "uenv.session_digest",
            &self.container_owner()?,
            timeout_ms,
        )
    }

    fn stop_owned_container(&self, name: &str, timeout_ms: u64) -> Result<()> {
        let started = Instant::now();
        let Some(id) = self.owned_container_id(name, timeout_ms)? else {
            return Ok(());
        };
        // Keep the stopped container record until namespace consumers are removed.
        // Podman rejects removing a container while another container uses its netns.
        let remaining = || timeout_ms.saturating_sub(started.elapsed().as_millis() as u64);
        if remaining() == 0 {
            return Err(ControlError::new("COMPANION_STOP_FAILED"));
        }
        // The engine can accept KILL but lose or delay its exit acknowledgement.
        // Retain the inspected immutable identity and spend only this call's
        // existing budget confirming exit, as removal reconciliation does.
        let stopped = run(
            self.engine_command()?
                .args(["kill", "--signal", "KILL", &id]),
            (remaining() / 2).clamp(1, 30_000),
            OUTPUT_LIMIT,
        );
        if let Err(error) = stopped {
            if error.code != "PROCESS_TIMEOUT" {
                return Err(error);
            }
        }
        loop {
            let left = remaining();
            if left == 0 {
                return Err(ControlError::new("COMPANION_STOP_FAILED"));
            }
            let state = checked(
                self.engine_command()?.args([
                    "container",
                    "inspect",
                    &id,
                    "--format",
                    "{{.State.Running}}",
                ]),
                left.min(5000),
            );
            match state {
                Ok(output) => match std::str::from_utf8(&output.stdout).ok().map(str::trim) {
                    Some("false") => return Ok(()),
                    Some("true") => {}
                    _ => return Err(ControlError::new("COMPANION_STOP_FAILED")),
                },
                Err(error) if error.code == "PROCESS_TIMEOUT" => {}
                Err(error) => return Err(error),
            }
            std::thread::sleep(std::time::Duration::from_millis(remaining().min(100)));
        }
    }

    fn remove_owned_container(&self, name: &str, timeout_ms: u64) -> Result<bool> {
        self.engine.remove_owned_container(
            name,
            "uenv.session_digest",
            &self.container_owner()?,
            timeout_ms,
        )
    }

    fn engine_command(&self) -> Result<Command> {
        self.engine.command()
    }

    /// Prepare the plan's immutable image on this Worker before creating task
    /// resources. Downloads use the administrator's engine independently of task
    /// internet_access. Image cache ownership belongs to the engine, not an attempt.
    fn prepare_image(&self, image: &str, remaining: impl Fn() -> Result<u64>) -> Result<String> {
        let registry_image = self
            .prepared_images
            .iter()
            .find(|entry| entry.image == image && entry.backend_id == self.engine_id())
            .and_then(|entry| entry.registry_image.as_deref());
        crate::images::prepare(&self.engine, image, registry_image, remaining)
    }
    fn engine_id(&self) -> &str {
        match self.engine {
            Engine::Docker { .. } => "backends/docker",
            Engine::Podman { .. } => "backends/podman",
            Engine::Process { .. } => "backends/process",
        }
    }
    pub fn with_prepared_images(mut self, archives: Vec<crate::images::PreparedImage>) -> Self {
        self.prepared_images = archives;
        self
    }

    fn mount_workspace(&mut self, name: &str, disk_bytes: u64, timeout: u64) -> Result<PathBuf> {
        let path = self.root.join(name);
        fs::create_dir(&path).map_err(io_error)?;
        checked(
            command("/usr/bin/mount")
                .args(["-t", "tmpfs", "-o"])
                .arg(format!("size={disk_bytes},mode=1777,nosuid,nodev"))
                .arg("tmpfs")
                .arg(&path),
            timeout,
        )?;
        self.mounted.push(path.clone());
        // Framework temporary history consumes the admitted task disk quota,
        // instead of exhausting the separate small container /tmp filesystem.
        for name in [".uenv-tmp", ".uenv-home", ".uenv-cache"] {
            let directory = path.join(name);
            fs::create_dir(&directory).map_err(io_error)?;
            fs::set_permissions(&directory, fs::Permissions::from_mode(0o1777))
                .map_err(io_error)?;
        }
        Ok(path)
    }

    /// Private grading space uses only the unused part of the one disk quota.
    /// Candidate filesystem is already read-only; its usage cannot grow.
    pub fn prepare_scoring(&mut self, timeout_ms: u64) -> Result<()> {
        if !self.frozen {
            return Err(ControlError::new("BACKEND_NOT_FROZEN"));
        }
        let started = Instant::now();
        let usage = checked(
            command("/usr/bin/df")
                .args(["-B1", "--output=avail"])
                .arg(self.root.join("workspace")),
            timeout_ms,
        )?;
        let available = std::str::from_utf8(&usage.stdout)
            .ok()
            .and_then(|s| s.lines().last())
            .and_then(|s| s.trim().parse::<u64>().ok())
            .filter(|n| *n >= 4096)
            .ok_or_else(|| ControlError::new("SCORING_DISK_BUDGET_EXHAUSTED"))?;
        let limit = u64_field(
            self.resources
                .as_ref()
                .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?,
            "disk_bytes",
        )?;
        let remaining = timeout_ms
            .checked_sub(started.elapsed().as_millis() as u64)
            .filter(|n| *n > 0)
            .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
        // Each opening has a separate durable container identity. Retain the
        // old creation/cleanup records for recovery instead of reusing a name.
        self.scoring_generation = self
            .scoring_generation
            .checked_add(1)
            .ok_or_else(|| ControlError::new("SCORING_SESSION_OVERFLOW"))?;
        self.scoring_bindings.clear();
        self.mount_workspace("scoring", available.min(limit), remaining)?;
        Ok(())
    }

    fn scoring_binding_paths(
        &self,
        bindings: &[crate::ports::ScoringBinding],
    ) -> Result<Vec<(PathBuf, PathBuf)>> {
        use std::path::Component;
        if bindings.is_empty() || bindings.len() > 16 {
            return Err(ControlError::new("SCORING_BINDINGS_INVALID"));
        }
        let root = self.root.join("scoring");
        let mut resolved = Vec::<(PathBuf, PathBuf)>::new();
        for binding in bindings {
            let source = Path::new(&binding.source);
            let destination = Path::new(&binding.destination);
            let normalized = |path: &Path| {
                path.components()
                    .all(|c| matches!(c, Component::RootDir | Component::Normal(_)))
                    && !path.as_os_str().is_empty()
                    && path.to_string_lossy().len() <= 4096
                    && !path.to_string_lossy().contains([',', '\0'])
            };
            if source.is_absolute()
                || !normalized(source)
                || !destination.is_absolute()
                || !normalized(destination)
                || destination.parent().is_none()
                || [
                    "/workspace",
                    "/proc",
                    "/sys",
                    "/dev",
                    "/opt",
                    "/packages",
                    "/usr",
                    "/bin",
                    "/sbin",
                    "/lib",
                    "/lib64",
                    "/etc",
                    "/tmp",
                    "/root",
                    "/home",
                ]
                .iter()
                .any(|p| destination.starts_with(p))
                || resolved
                    .iter()
                    .any(|(_, old)| destination.starts_with(old) || old.starts_with(destination))
            {
                return Err(ControlError::new("SCORING_BINDINGS_INVALID"));
            }
            let mut physical = root.clone();
            for part in source.components() {
                physical.push(part.as_os_str());
                let metadata = fs::symlink_metadata(&physical)
                    .map_err(|_| ControlError::new("SCORING_BINDING_SOURCE_INVALID"))?;
                if !metadata.is_dir() || metadata.is_symlink() {
                    return Err(ControlError::new("SCORING_BINDING_SOURCE_INVALID"));
                }
            }
            resolved.push((physical, destination.to_owned()));
        }
        Ok(resolved)
    }

    pub fn validate_scoring_bindings(
        &self,
        bindings: &[crate::ports::ScoringBinding],
    ) -> Result<()> {
        if !self.frozen || !self.root.join("scoring").is_dir() {
            return Err(ControlError::new("SCORING_SANDBOX_NOT_ACTIVE"));
        }
        self.scoring_binding_paths(bindings)?;
        Ok(())
    }

    /// Replace only the grading command role, retaining its quota-bound files.
    pub fn configure_scoring_bindings(
        &mut self,
        bindings: &[crate::ports::ScoringBinding],
    ) -> Result<()> {
        self.validate_scoring_bindings(bindings)?;
        if matches!(self.engine, Engine::Docker { .. } | Engine::Podman { .. }) {
            self.cleanup_container_record(&self.role_container_name("sandbox"))?;
        }
        self.scoring_generation = self
            .scoring_generation
            .checked_add(1)
            .ok_or_else(|| ControlError::new("SCORING_SESSION_OVERFLOW"))?;
        self.scoring_bindings = bindings.to_vec();
        Ok(())
    }

    /// Close only the grading role; the Scorer and task lifecycle remain owned by the supervisor.
    pub fn close_scoring(&mut self) -> Result<()> {
        // Boundary sample before unmount: after this call the scoring tmpfs
        // is gone and a final statvfs could never observe its usage.
        let scoring_path = self.root.join("scoring");
        if self.mounted.iter().any(|path| path == &scoring_path) {
            self.scoring_disk_boundary = statvfs_tmpfs(&scoring_path);
        }
        if matches!(self.engine, Engine::Docker { .. } | Engine::Podman { .. }) {
            self.cleanup_container_record(&self.role_container_name("sandbox"))?;
        }
        let path = self.root.join("scoring");
        if let Some(index) = self.mounted.iter().position(|p| p == &path) {
            checked(command("/usr/bin/umount").arg(&path), 5000)?;
            self.mounted.remove(index);
        }
        if path.exists() {
            fs::remove_dir_all(path).map_err(io_error)?;
        }
        Ok(())
    }

    /// Run a short-lived workspace probe (mount visibility or runtime checks).
    /// Agent tools execute inside the long-lived task role via Python SandboxSession.run;
    /// they do not call this method. Scoring commands use the sandbox role.
    pub fn execute(&mut self, argv: &[String], timeout_ms: u64) -> Result<CommandOutput> {
        if self.frozen {
            return Err(ControlError::new("BACKEND_FROZEN"));
        }
        self.execute_in(argv, "workspace", timeout_ms)
    }

    pub fn scoring_read(&self, path: &str, offset: u64) -> Result<Vec<u8>> {
        program_files::read_chunk(&self.root.join("scoring"), path, offset)
    }
    pub fn scoring_write(
        &self,
        path: &str,
        offset: u64,
        content: &[u8],
        timeout_ms: u64,
    ) -> Result<()> {
        let owner = match self.engine {
            Engine::Process { .. } => (unsafe { libc::geteuid() }, unsafe { libc::getegid() }),
            Engine::Docker { .. } | Engine::Podman { .. } => (65534, 65534),
        };
        program_files::write_chunk(
            &self.root.join("scoring"),
            path,
            offset,
            content,
            owner,
            |file, bytes| self.write_workspace_file(file, bytes, timeout_ms),
        )
    }

    /// Keep path/link validation in the trusted Worker, but allocate tmpfs
    /// pages in the attempt. Passing an open descriptor avoids path races;
    /// never move the multithreaded Worker into a task's cgroup.
    fn write_workspace_file(&self, file: fs::File, bytes: &[u8], timeout_ms: u64) -> Result<()> {
        let mut command = self.managed_command(&["/bin/cat".into()])?;
        crate::process::write_to_file(&mut command, file, bytes, timeout_ms)
    }

    fn execute_in(
        &mut self,
        argv: &[String],
        directory: &str,
        timeout: u64,
    ) -> Result<CommandOutput> {
        if argv.is_empty() || argv[0].is_empty() {
            return Err(ControlError::new("EMPTY_COMMAND"));
        }
        if self.resources.is_none() {
            return Err(ControlError::new("BACKEND_NOT_OPEN"));
        }
        let workspace = self.root.join(directory);
        match &self.engine {
            Engine::Process {
                rootfs, bubblewrap, ..
            } => {
                let cgroup = self
                    .cgroup
                    .as_ref()
                    .ok_or_else(|| ControlError::new("CGROUP_UNAVAILABLE"))?;
                let command_group = cgroup.join(format!(
                    "command-{}",
                    SESSION_COUNTER.fetch_add(1, Ordering::Relaxed)
                ));
                fs::create_dir(&command_group).map_err(io_error)?;
                // The fixed launcher moves itself before launching any task
                // code. Its arguments are paths, never interpolated shell text.
                let mut cmd = command("/bin/sh");
                cmd.args([
                    "-c",
                    "printf '%s' \"$$\" > \"$1/cgroup.procs\" || exit 125; shift; exec \"$@\"",
                    "uenv",
                ])
                .arg(&command_group)
                .arg(bubblewrap)
                .args([
                    "--unshare-all",
                    "--unshare-user",
                    "--die-with-parent",
                    "--new-session",
                    "--disable-userns",
                    "--cap-drop",
                    "ALL",
                    "--clearenv",
                ])
                .args(["--ro-bind"])
                .arg(rootfs)
                .arg("/")
                .arg("--bind")
                .arg(&workspace)
                .arg("/workspace")
                .args([
                    "--proc",
                    "/proc",
                    "--dev",
                    "/dev",
                    "--tmpfs",
                    "/tmp",
                    "--chdir",
                    "/workspace",
                    "--setenv",
                    "PATH",
                    "/usr/bin:/bin",
                    "--uid",
                    "65534",
                    "--gid",
                    "65534",
                ]);
                self.mount_resource_view(&mut cmd, rootfs)?;
                self.process_workspace_environment(&mut cmd)?;
                if self.internet_access {
                    Self::enable_process_network(&mut cmd, rootfs)?;
                }
                cmd.arg("--").args(argv);
                let result = run(&mut cmd, timeout, OUTPUT_LIMIT);
                // Kill any remaining namespace descendants, including setsid.
                fs::write(command_group.join("cgroup.kill"), "1").map_err(io_error)?;
                remove_cgroup(&command_group)?;
                result
            }
            Engine::Docker { .. } | Engine::Podman { .. } => {
                let started = Instant::now();
                let name = format!(
                    "{}-command-{}",
                    self.session_id,
                    SESSION_COUNTER.fetch_add(1, Ordering::Relaxed)
                );
                let mut cmd = self.container_command("agent", &name, &workspace)?;
                cmd.arg("--entrypoint")
                    .arg(&argv[0])
                    .arg(self.image.as_ref().unwrap())
                    .args(&argv[1..]);
                let result = self
                    .create_container(&name, &mut cmd, timeout)
                    .and_then(|_| {
                        let remaining = timeout
                            .checked_sub(started.elapsed().as_millis() as u64)
                            .filter(|n| *n > 0)
                            .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
                        run(
                            &mut self.start_container(&name, false)?,
                            remaining,
                            OUTPUT_LIMIT,
                        )
                    });
                self.cleanup_container_record(&name)?;
                result
            }
        }
    }
}

impl LinuxBackend {
    /// Create one attempt and verify its workspace through the caller's real role.
    /// The probe must read the marker inside the selected execution environment.
    /// Resource ownership and failure cleanup remain the same as Backend::open.
    pub fn open_with_workspace_probe<F>(
        &mut self,
        backend: &Value,
        runtime: Option<&Value>,
        internet_access: bool,
        timeout_ms: u64,
        observer: Option<&dyn crate::ports::AttemptObserver>,
        probe: F,
    ) -> Result<Value>
    where
        F: FnOnce(&mut Self, &str, u64) -> Result<Vec<u8>>,
    {
        if let Engine::Podman { executable, .. } = &self.engine
            && !executable.is_file()
        {
            return Err(ControlError::new("PODMAN_RUNTIME_UNAVAILABLE"));
        }
        if self.resources.is_some() {
            return Err(ControlError::new("BACKEND_ALREADY_OPEN"));
        }
        self.final_resource_sample = None;
        let started = Instant::now();
        let remaining = || {
            timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|n| *n > 0)
                .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))
        };
        let resources = &backend["resources"];
        let cpu = resources["cpu_cores"]
            .as_f64()
            .filter(|v| v.is_finite() && *v >= 0.01 && *v <= 1024.0)
            .ok_or_else(|| ControlError::new("INVALID_CPU_LIMIT"))?;
        for field in ["memory_bytes", "process_limit", "disk_bytes"] {
            if u64_field(resources, field)? == 0 {
                return Err(ControlError::new("INVALID_RESOURCE_LIMIT"));
            }
        }
        match &self.engine {
            Engine::Process {
                profile_id: _,
                rootfs,
                bubblewrap,
                cgroup_parent: _,
            } => {
                if backend
                    .pointer("/implementation/id")
                    .and_then(Value::as_str)
                    != Some("backends/process")
                    || runtime.is_some()
                    || !rootfs.is_dir()
                    || !bubblewrap.is_file()
                {
                    return Err(ControlError::new("PROCESS_RUNTIME_UNAVAILABLE"));
                }
            }
            Engine::Docker { .. } | Engine::Podman { .. } => {
                let expected = if matches!(self.engine, Engine::Docker { .. }) {
                    "backends/docker"
                } else {
                    "backends/podman"
                };
                if backend
                    .pointer("/implementation/id")
                    .and_then(Value::as_str)
                    != Some(expected)
                {
                    return Err(ControlError::new("BACKEND_IMPLEMENTATION_MISMATCH"));
                }
                let image = runtime
                    .and_then(|v| v["image"].as_str())
                    .ok_or_else(|| ControlError::new("MISSING_IMAGE"))?;
                let image = self.prepare_image(image, remaining)?;
                self.engine.validate_container_runtime(remaining()?)?;
                self.image = Some(image.to_owned());
            }
        }
        self.create_resource_group(resources, cpu)?;
        if let (Some(observer), Some(group)) = (observer, &self.cgroup) {
            observer.task_scope_ready(group);
        }
        self.mount_workspace(
            "workspace",
            u64_field(resources, "disk_bytes")?,
            remaining()?,
        )?;
        self.resources = Some(resources.clone());
        self.internet_access = internet_access;
        let marker = self.root.join("workspace/.uenv-mount-owner");
        fs::write(&marker, self.session_id.as_bytes()).map_err(io_error)?;
        fs::set_permissions(&marker, fs::Permissions::from_mode(0o444)).map_err(io_error)?;
        let session_id = self.session_id.clone();
        let observed = probe(self, &session_id, remaining()?)?;
        remaining()?;
        if observed != session_id.as_bytes() {
            return Err(ControlError::new("BACKEND_WORKSPACE_NOT_VISIBLE"));
        }
        fs::remove_file(marker).map_err(io_error)?;
        Ok(json!({"session_id": self.session_id, "backend": backend["implementation"]}))
    }
}

impl Backend for LinuxBackend {
    fn open(
        &mut self,
        backend: &Value,
        runtime: Option<&Value>,
        internet_access: bool,
        timeout_ms: u64,
    ) -> Result<Value> {
        self.open_with_workspace_probe(
            backend,
            runtime,
            internet_access,
            timeout_ms,
            None,
            |backend, _, ms| {
                let probe = backend.execute(
                    &["/bin/cat".into(), "/workspace/.uenv-mount-owner".into()],
                    ms,
                )?;
                if probe.exit_code != 0 {
                    return Err(ControlError::new("BACKEND_WORKSPACE_NOT_VISIBLE"));
                }
                Ok(probe.stdout)
            },
        )
    }

    fn freeze(&mut self, timeout_ms: u64) -> Result<()> {
        if self.frozen {
            return Ok(());
        }
        if self.resources.is_none() {
            return Err(ControlError::new("BACKEND_NOT_OPEN"));
        }
        let started = Instant::now();
        if let Some(name) = &self.companion_name {
            self.stop_owned_container(name, timeout_ms)?;
        }
        if matches!(self.engine, Engine::Docker { .. } | Engine::Podman { .. }) {
            // Host close has completed final submission and RPC shutdown. Reap
            // the owned task containers before sealing: attach-client exit alone
            // does not prove that image processes released all writable handles.
            for role in ["agent", "environment"] {
                let remaining = timeout_ms
                    .checked_sub(started.elapsed().as_millis() as u64)
                    .filter(|n| *n > 0)
                    .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
                self.stop_owned_container(&self.role_container_name(role), remaining)?;
            }
        }
        let remaining = timeout_ms
            .checked_sub(started.elapsed().as_millis() as u64)
            .filter(|n| *n > 0)
            .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))?;
        // Freeze the existing filesystem itself, including already-bound role
        // views. Scoring reads this same immutable tree. Copying it would double
        // disk use and charge copied tmpfs pages to the Worker daemon's cgroup.
        // A still-open writer can prevent remount; fail closed rather than score
        // a mutable or partially copied workspace.
        checked(
            command("/usr/bin/mount")
                // This workspace is our own tmpfs. Supplying its source, type
                // and complete flags avoids a mount-table scan for every task.
                // Remount retains the existing tmpfs size and contents.
                .args([
                    "--internal-only",
                    "--no-mtab",
                    "--options-mode",
                    "replace",
                    "-t",
                    "tmpfs",
                    "-o",
                    "remount,ro,nosuid,nodev,relatime",
                    "tmpfs",
                ])
                .arg(self.root.join("workspace")),
            remaining,
        )?;
        self.frozen = true;
        // Boundary sample: the frozen workspace cannot grow after this
        // point, so this reading stays valid for the final sample even
        // though scoring space is only created afterwards.
        self.workspace_disk_boundary = statvfs_tmpfs(&self.root.join("workspace"));
        Ok(())
    }

    fn scoring_sandbox(
        &mut self,
        _: &crate::ports::ScoringSandboxRequest,
        _: u64,
    ) -> Result<Value> {
        Err(ControlError::new("SCORING_HOST_UNAVAILABLE"))
    }

    fn workspace_dir(&self) -> Option<PathBuf> {
        // Every engine binds this host directory as /workspace; snapshotting
        // it before close() preserves agent work across a pause or crash.
        let workspace = self.root.join("workspace");
        if workspace.is_dir() {
            Some(workspace)
        } else {
            None
        }
    }

    fn snapshot_workspace(
        &mut self,
        files: &mut dyn uenv_common::ports::FileStore,
        timeout_ms: u64,
    ) -> Result<Option<Value>> {
        let group = self
            .cgroup
            .as_ref()
            .ok_or_else(|| ControlError::new("BACKEND_NOT_OPEN"))?;
        let started = Instant::now();
        fs::write(group.join("cgroup.freeze"), "1").map_err(io_error)?;
        let captured = (|| {
            loop {
                if started.elapsed().as_millis() as u64 >= timeout_ms {
                    return Err(ControlError::new("WORKSPACE_SNAPSHOT_TIMEOUT"));
                }
                let events = fs::read_to_string(group.join("cgroup.events")).map_err(io_error)?;
                if events.lines().any(|line| line.trim() == "frozen 1") {
                    break;
                }
                std::thread::sleep(Duration::from_millis(1));
            }
            let expected = self
                .checkpoint_processes
                .as_ref()
                .ok_or_else(|| ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED"))?;
            if &checkpoint_process_tree(group)? != expected {
                return Err(ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED"));
            }
            let snapshot = crate::checkpoint::snapshot_directory(
                &self.root.join("workspace"),
                files,
                started + Duration::from_millis(timeout_ms),
            )?;
            if started.elapsed().as_millis() as u64 >= timeout_ms {
                return Err(ControlError::new("WORKSPACE_SNAPSHOT_TIMEOUT"));
            }
            Ok(Some(snapshot))
        })();
        let thawed = fs::write(group.join("cgroup.freeze"), "0").map_err(io_error);
        thawed?;
        captured
    }

    fn restore_workspace(
        &mut self,
        snapshot: &Value,
        files: &dyn uenv_common::ports::FileStore,
        timeout_ms: u64,
    ) -> Result<()> {
        let started = Instant::now();
        crate::checkpoint::restore_directory(
            snapshot,
            files,
            &self.root.join("workspace"),
            started + Duration::from_millis(timeout_ms),
            |file, bytes| {
                self.write_workspace_file(
                    file,
                    bytes,
                    timeout_ms.saturating_sub(started.elapsed().as_millis() as u64),
                )
            },
        )
    }

    fn resource_sample(&self) -> Option<Value> {
        if let Some(sample) = &self.final_resource_sample {
            return Some(sample.clone());
        }
        let group = self.cgroup.as_ref()?;
        let mut sample = read_cgroup_resource_sample(group)?;
        sample["workspace_memory_accounting"] = json!("task_cgroup_v1");
        let workspace = self.root.join("workspace");
        if !self.mounted.iter().any(|path| path == &workspace) {
            sample["disk_status"] = json!("missing");
            return Some(sample);
        }
        // Prefer the lifecycle boundary readings; fall back to a live
        // statvfs when a boundary was never reached (for example the
        // attempt failed before freeze).
        let workspace_usage = self
            .workspace_disk_boundary
            .or_else(|| statvfs_tmpfs(&workspace));
        let scoring = self.root.join("scoring");
        let scoring_usage = self.scoring_disk_boundary.or_else(|| {
            self.mounted
                .iter()
                .any(|path| path == &scoring)
                .then(|| statvfs_tmpfs(&scoring))
                .flatten()
        });
        if let Some(disk) = combine_tmpfs_usage(workspace_usage, scoring_usage)
            && let (Some(fields), Some(sample_fields)) = (disk.as_object(), sample.as_object_mut())
        {
            for (key, value) in fields {
                sample_fields.insert(key.clone(), value.clone());
            }
            sample["disk_status"] = json!("observed");
        } else {
            sample["disk_status"] = json!("read_error");
        }
        Some(sample)
    }

    fn close(&mut self) -> Result<()> {
        self.close_with_resource_boundary(&mut |_| {})
    }

    fn close_with_resource_boundary(
        &mut self,
        ending: &mut dyn FnMut(Option<&Value>),
    ) -> Result<()> {
        self.cleanup_containers()?;
        if let Some(group) = &self.cgroup {
            if group.join("cgroup.kill").exists() {
                fs::write(group.join("cgroup.kill"), "1").map_err(io_error)?;
            }
            let stopped = Instant::now();
            while match fs::read_to_string(group.join("cgroup.events")) {
                Ok(events) => events.lines().any(|line| line == "populated 1"),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
                Err(error) => return Err(io_error(error)),
            } {
                if stopped.elapsed() >= Duration::from_secs(2) {
                    return Err(ControlError::new("CGROUP_CLEANUP_FAILED"));
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            self.final_resource_sample = self.resource_sample();
            ending(self.final_resource_sample.as_ref());
            remove_cgroup(group)?;
            self.cgroup = None;
        }
        while let Some(path) = self.mounted.last() {
            checked(command("/usr/bin/umount").arg(path), 5000)?;
            self.mounted.pop();
        }
        if self.root.exists() {
            fs::remove_dir_all(&self.root).map_err(io_error)?;
        }
        self.resources = None;
        Ok(())
    }
}

impl Drop for LinuxBackend {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

fn mounts_below(root: &Path) -> Result<Vec<PathBuf>> {
    let data = fs::read_to_string("/proc/self/mountinfo").map_err(io_error)?;
    let mut mounts = std::collections::BTreeMap::new();
    for line in data.lines() {
        let fields: Vec<_> = line.split_whitespace().collect();
        if fields.len() < 6 {
            continue;
        }
        let path = PathBuf::from(
            fields[4]
                .replace("\\040", " ")
                .replace("\\011", "\t")
                .replace("\\012", "\n")
                .replace("\\134", "\\"),
        );
        if !path.starts_with(root) {
            continue;
        }
        let identity = (fields[2].to_owned(), fields[3].to_owned());
        // Shared mount propagation can report the same filesystem at the same
        // path through two parent peers. One unmount propagates to both peers.
        // A different filesystem stacked at that path is still unexpected.
        if mounts
            .insert(path, identity.clone())
            .is_some_and(|old| old != identity)
        {
            return Err(ControlError::new("UNEXPECTED_ATTEMPT_MOUNT"));
        }
    }
    Ok(mounts.into_keys().collect())
}

fn remove_cgroup(group: &Path) -> Result<()> {
    if !group.exists() {
        return Ok(());
    }
    for entry in fs::read_dir(group).map_err(io_error)? {
        let entry = entry.map_err(io_error)?;
        if entry.file_type().map_err(io_error)?.is_dir() {
            remove_cgroup(&entry.path())?;
        }
    }
    let started = Instant::now();
    loop {
        match fs::remove_dir(group) {
            Ok(()) => return Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(_) if started.elapsed() < Duration::from_secs(2) => {
                std::thread::sleep(Duration::from_millis(10))
            }
            Err(_) => return Err(ControlError::new("CGROUP_CLEANUP_FAILED")),
        }
    }
}

fn container_identity_filter(name: &str) -> String {
    if name.len() == 64 && name.bytes().all(|b| b.is_ascii_hexdigit()) {
        format!("id={name}")
    } else {
        format!("name=^/{name}$")
    }
}

impl Engine {
    pub(crate) fn owned_container_id(
        &self,
        name: &str,
        owner_label: &str,
        owner_value: &str,
        timeout_ms: u64,
    ) -> Result<Option<String>> {
        let started = Instant::now();
        let remaining = || {
            let left = timeout_ms.saturating_sub(started.elapsed().as_millis() as u64);
            if left == 0 {
                Err(ControlError::new("PROCESS_TIMEOUT"))
            } else {
                Ok(left)
            }
        };
        let listed = checked(
            self.command()?.args([
                "container",
                "ls",
                "-aq",
                "--no-trunc",
                "--filter",
                &container_identity_filter(name),
            ]),
            remaining()?.min(30_000),
        )?;
        let id = std::str::from_utf8(&listed.stdout)
            .map_err(|_| ControlError::new("CONTAINER_ID_INVALID"))?
            .trim();
        if id.is_empty() {
            return Ok(None);
        }
        if id.len() != 64 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(ControlError::new("CONTAINER_ID_INVALID"));
        }
        let inspected = checked(
            self.command()?.args([
                "container",
                "inspect",
                id,
                "--format",
                "{{json .Config.Labels}}",
            ]),
            remaining()?.min(30_000),
        )?;
        let labels: Value = serde_json::from_slice(&inspected.stdout)
            .map_err(|_| ControlError::new("CONTAINER_OWNER_INVALID"))?;
        if labels[owner_label].as_str() != Some(owner_value) {
            return Err(ControlError::new("CONTAINER_OWNER_MISMATCH"));
        }
        Ok(Some(id.to_owned()))
    }

    pub(crate) fn remove_owned_container(
        &self,
        name: &str,
        owner_label: &str,
        owner_value: &str,
        timeout_ms: u64,
    ) -> Result<bool> {
        let started = Instant::now();
        let Some(id) = self.owned_container_id(name, owner_label, owner_value, timeout_ms)? else {
            return Ok(false);
        };
        // Delete the inspected immutable ID, never a name that could be reused.
        let mut remove = self.command()?;
        remove.args(["rm", "-f"]);
        if matches!(self, Engine::Podman { .. }) {
            // Podman defaults to a ten-second graceful stop even with -f.
            // A tool deadline must revoke writes immediately, like Docker rm -f.
            remove.args(["--time", "0"]);
        }
        // An engine request can finish after its client loses the reply. Keep
        // the immutable ID and reconcile absence before releasing reservations.
        let remaining_ms = timeout_ms.saturating_sub(started.elapsed().as_millis() as u64);
        if remaining_ms == 0 {
            return Err(ControlError::new("CONTAINER_CLEANUP_FAILED"));
        }
        let _removal = run(
            remove.arg(&id),
            (remaining_ms / 2).clamp(1, 30_000),
            OUTPUT_LIMIT,
        );
        loop {
            let remaining_ms = timeout_ms.saturating_sub(started.elapsed().as_millis() as u64);
            if remaining_ms == 0 {
                return Err(ControlError::new("CONTAINER_CLEANUP_FAILED"));
            }
            let remaining = checked(
                self.command()?.args([
                    "container",
                    "ls",
                    "-aq",
                    "--no-trunc",
                    "--filter",
                    &format!("id={id}"),
                ]),
                remaining_ms.min(5000),
            );
            match remaining {
                Ok(result) if result.stdout.iter().all(u8::is_ascii_whitespace) => return Ok(true),
                Ok(_) => {}
                Err(error) if error.code == "PROCESS_TIMEOUT" => {}
                Err(error) => return Err(error),
            }
            std::thread::sleep(std::time::Duration::from_millis(100.min(remaining_ms)));
        }
    }

    /// Validate engine constraints shared by startup probes and task execution.
    /// Does not pull images or create containers.
    pub fn validate_container_runtime(&self, timeout_ms: u64) -> Result<()> {
        if matches!(self, Engine::Process { .. }) {
            return Ok(());
        }
        let started = Instant::now();
        let remaining = || {
            timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|value| *value > 0)
                .ok_or_else(|| ControlError::new("BACKEND_TIMEOUT"))
        };
        let driver_format = if matches!(self, Engine::Podman { .. }) {
            "{{.Host.CgroupManager}}"
        } else {
            "{{.CgroupDriver}}"
        };
        let driver = checked(
            self.command()?.args(["info", "--format", driver_format]),
            remaining()?,
        )?;
        if driver.stdout != b"cgroupfs\n" {
            return Err(ControlError::new("CONTAINER_CGROUP_DRIVER_UNSUPPORTED"));
        }
        if matches!(self, Engine::Podman { .. }) {
            let runroot = checked(
                self.command()?
                    .args(["info", "--format", "{{.Store.RunRoot}}"]),
                remaining()?,
            )?;
            let path = std::str::from_utf8(&runroot.stdout)
                .map_err(|_| ControlError::new("PODMAN_RUNROOT_INVALID"))?
                .trim();
            // Podman 4.9 validates this limit in its conmon exit helper,
            // even when storage.conf initially accepted a longer path.
            if path.is_empty() || path.len() > 50 {
                return Err(ControlError::new("PODMAN_RUNROOT_INVALID"));
            }
        }
        Ok(())
    }

    pub(crate) fn command(&self) -> Result<Command> {
        let (mut cmd, auth_variable) = match self {
            Engine::Docker {
                executable, socket, ..
            } => {
                let mut cmd = command(executable);
                cmd.arg("--host")
                    .arg(format!("unix://{}", socket.display()));
                (cmd, "DOCKER_CONFIG")
            }
            Engine::Podman { executable, .. } => (command(executable), "REGISTRY_AUTH_FILE"),
            _ => return Err(ControlError::new("NOT_CONTAINER_BACKEND")),
        };
        // Administrator-owned client credential locations are host-only. Keep
        // the cleared environment for task programs and all unrelated variables.
        if let Some(value) = std::env::var_os(auth_variable) {
            cmd.env(auth_variable, value);
        }
        Ok(cmd)
    }
}

#[cfg(test)]
mod resource_sample_tests {
    use super::*;

    #[test]
    fn disk_sample_aggregates_only_workspace_and_optional_scoring_mounts() {
        let no_scoring = combine_tmpfs_usage(Some((1024, 4096)), None).unwrap();
        assert_eq!(no_scoring["disk_used_bytes"], 1024);
        assert_eq!(no_scoring["disk_quota_bytes"], 4096);
        assert_eq!(no_scoring["disk_quota_hit"], false);
        let full_workspace = combine_tmpfs_usage(Some((4096, 4096)), None).unwrap();
        assert_eq!(full_workspace["disk_quota_hit"], true);

        // Scoring consumes the workspace budget's remainder: usages add,
        // the quota does not. A full scoring mount is a quota hit even
        // before the summed usage reaches the total budget.
        let with_scoring = combine_tmpfs_usage(Some((2048, 4096)), Some((1024, 2048))).unwrap();
        assert_eq!(with_scoring["disk_used_bytes"], 3072);
        assert_eq!(with_scoring["disk_quota_bytes"], 4096);
        assert_eq!(with_scoring["disk_quota_hit"], false);

        let full_scoring = combine_tmpfs_usage(Some((4095, 4096)), Some((2048, 2048))).unwrap();
        assert_eq!(full_scoring["disk_quota_bytes"], 4096);
        assert_eq!(full_scoring["disk_quota_hit"], true);

        let full = combine_tmpfs_usage(Some((4096, 4096)), Some((2048, 2048))).unwrap();
        assert_eq!(full["disk_quota_hit"], true);
        assert!(combine_tmpfs_usage(None, None).is_none());
    }

    #[test]
    fn statvfs_sampler_rejects_host_filesystems() {
        let root = tempfile::tempdir().unwrap();
        assert!(statvfs_tmpfs(root.path()).is_none());
    }

    #[test]
    fn cgroup_sample_reads_cpu_and_pids_when_available_and_omits_missing_files() {
        let root = tempfile::tempdir().unwrap();
        fs::write(root.path().join("memory.peak"), "4096\n").unwrap();
        fs::write(
            root.path().join("memory.events"),
            "low 0\nhigh 0\noom 0\noom_kill 0\n",
        )
        .unwrap();
        fs::write(
            root.path().join("cpu.stat"),
            "usage_usec 12345\nuser_usec 10000\nsystem_usec 2345\n",
        )
        .unwrap();
        fs::write(root.path().join("pids.peak"), "7\n").unwrap();
        fs::write(root.path().join("pids.events"), "max 2\n").unwrap();

        let sample = read_cgroup_resource_sample(root.path()).unwrap();
        assert_eq!(sample["memory_peak_bytes"], 4096);
        assert_eq!(sample["memory_status"], "observed");
        assert_eq!(sample["cpu_usage_usec"], 12345);
        assert_eq!(sample["pids_peak"], 7);
        assert_eq!(sample["pids_limit_hit"], true);

        fs::remove_file(root.path().join("pids.peak")).unwrap();
        let sample = read_cgroup_resource_sample(root.path()).unwrap();
        assert!(sample.get("pids_peak").is_none());
        assert_eq!(sample["cpu_usage_usec"], 12345);
    }

    #[test]
    fn cgroup_sample_reads_cpu_throttling_and_subtree_pids_events() {
        let root = tempfile::tempdir().unwrap();
        fs::write(
            root.path().join("cpu.stat"),
            "usage_usec 100\nnr_throttled 3\nthrottled_usec 450\n",
        )
        .unwrap();
        fs::write(root.path().join("pids.peak"), "5\n").unwrap();
        // Root events read zero (localevents-style); a descendant recorded
        // the limit hit and must still be observed.
        fs::write(root.path().join("pids.events"), "max 0\n").unwrap();
        let child = root.path().join("roles");
        fs::create_dir(&child).unwrap();
        fs::write(child.join("pids.events"), "max 1\n").unwrap();

        let sample = read_cgroup_resource_sample(root.path()).unwrap();
        assert_eq!(sample["cpu_nr_throttled"], 3);
        assert_eq!(sample["cpu_throttled_usec"], 450);
        assert_eq!(sample["cpu_throttled"], true);
        assert_eq!(sample["pids_limit_hit"], true);
        // Memory files are absent: only the memory dimension is missing,
        // the other dimensions are still reported.
        assert_eq!(sample["memory_status"], "missing");
        assert!(sample.get("memory_peak_bytes").is_none());
        assert_eq!(sample["cpu_status"], "observed");
        assert_eq!(sample["process_status"], "observed");
    }

    #[test]
    fn cgroup_sample_marks_process_dimension_unavailable_when_pids_walk_is_truncated() {
        let root = tempfile::tempdir().unwrap();
        fs::write(root.path().join("pids.peak"), "5\n").unwrap();
        let mut current = root.path().to_path_buf();
        for level in 0..=8 {
            fs::write(current.join("pids.events"), "max 0\n").unwrap();
            let child = current.join(format!("child-{level}"));
            fs::create_dir(&child).unwrap();
            current = child;
        }
        fs::write(current.join("pids.events"), "max 1\n").unwrap();

        let sample = read_cgroup_resource_sample(root.path()).unwrap();
        assert_eq!(sample["process_status"], "read_error");
        assert!(sample.get("pids_limit_hit").is_none());
    }
}

#[cfg(test)]
mod role_mount_tests {
    use super::*;
    #[test]
    fn registry_credentials_are_scoped_to_host_engine_clients() {
        const TEST: &str =
            "backends::role_mount_tests::registry_credentials_are_scoped_to_host_engine_clients";
        if std::env::var_os("UENV_REGISTRY_AUTH_TEST_CHILD").is_none() {
            let result = Command::new(std::env::current_exe().unwrap())
                .args(["--exact", TEST, "--nocapture"])
                .env("UENV_REGISTRY_AUTH_TEST_CHILD", "1")
                .env("DOCKER_CONFIG", "/test/docker-client")
                .env("REGISTRY_AUTH_FILE", "/test/podman-auth.json")
                .env("UENV_UNRELATED_SECRET", "must-not-reach-engine")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stdout)
            );
            return;
        }
        let root = tempfile::tempdir().unwrap();
        let executable = root.path().join("client");
        fs::write(&executable, "#!/bin/sh\nprintf '%s\\n' \"${DOCKER_CONFIG-unset}\" \"${REGISTRY_AUTH_FILE-unset}\" \"${UENV_UNRELATED_SECRET-unset}\"\n").unwrap();
        fs::set_permissions(&executable, fs::Permissions::from_mode(0o755)).unwrap();
        let isolation = HostIsolation {
            bubblewrap: "/unused".into(),
            cgroup_parent: "/unused".into(),
        };
        let docker = Engine::Docker {
            executable: executable.clone(),
            socket: "/test/docker.sock".into(),
            isolation: isolation.clone(),
        };
        let podman = Engine::Podman {
            executable: executable.clone(),
            isolation,
        };
        assert_eq!(
            docker.command().unwrap().output().unwrap().stdout,
            b"/test/docker-client\nunset\nunset\n"
        );
        assert_eq!(
            podman.command().unwrap().output().unwrap().stdout,
            b"unset\n/test/podman-auth.json\nunset\n"
        );
        assert_eq!(
            command(&executable).output().unwrap().stdout,
            b"unset\nunset\nunset\n"
        );
    }

    #[test]
    fn locked_scoring_network_is_independent_for_process_roles() {
        for task in [false, true] {
            for scoring in [None, Some(false), Some(true)] {
                let root = tempfile::tempdir().unwrap();
                for directory in ["sys", "etc", "packages/test", "opt/uenv/python"] {
                    fs::create_dir_all(root.path().join(directory)).unwrap();
                }
                fs::write(root.path().join("etc/resolv.conf"), "").unwrap();
                let engine = Engine::Process {
                    profile_id: "test".into(),
                    rootfs: root.path().into(),
                    bubblewrap: "/unused".into(),
                    cgroup_parent: root.path().into(),
                };
                let mut plan = json!({"plan_digest":"test", "internet_access":task});
                if let Some(value) = scoring {
                    plan["scoring_internet_access"] = json!(value);
                }
                let mut backend = LinuxBackend::for_attempt(engine, root.path(), &plan).unwrap();
                backend.internet_access = task;
                backend.cgroup = Some(root.path().join("unused-cgroup"));
                backend.resources = Some(json!({"cpu_cores":1}));
                for (role, enabled) in [
                    ("agent", task),
                    ("environment", task),
                    ("external_service", task),
                    ("sandbox", scoring.unwrap_or(false)),
                    ("scorer", false),
                ] {
                    let cmd = backend
                        .role_command(
                            role,
                            root.path(),
                            Path::new("/packages/test"),
                            &["python3".into()],
                            "{}",
                            1000,
                        )
                        .unwrap();
                    let args: Vec<_> = cmd.get_args().map(|x| x.to_str().unwrap()).collect();
                    assert_eq!(
                        args.contains(&"--share-net"),
                        enabled,
                        "{task:?}/{scoring:?}/{role}"
                    );
                    assert_eq!(
                        args.windows(3)
                            .any(|x| x == ["--setenv", "HF_HUB_OFFLINE", "1"]),
                        !enabled
                    );
                }
            }
        }
    }

    #[test]
    fn locked_scoring_network_is_independent_for_container_roles() {
        for docker in [true, false] {
            for task in [false, true] {
                for scoring in [None, Some(false), Some(true)] {
                    let root = tempfile::tempdir().unwrap();
                    let isolation = HostIsolation {
                        bubblewrap: "/unused".into(),
                        cgroup_parent: root.path().into(),
                    };
                    let engine = if docker {
                        Engine::Docker {
                            executable: "/unused".into(),
                            socket: "/unused.sock".into(),
                            isolation,
                        }
                    } else {
                        Engine::Podman {
                            executable: "/unused".into(),
                            isolation,
                        }
                    };
                    let mut plan = json!({"plan_digest":"test", "internet_access":task});
                    if let Some(value) = scoring {
                        plan["scoring_internet_access"] = json!(value);
                    }
                    let mut backend =
                        LinuxBackend::for_attempt(engine, root.path(), &plan).unwrap();
                    backend.internet_access = task;
                    backend.cgroup = Some("/sys/fs/cgroup/uenv-unit-test-unused".into());
                    backend.resources = Some(json!({"cpu_cores":1, "memory_bytes":1073741824,
                        "process_limit":512, "disk_bytes":1073741824}));
                    for (role, enabled) in [
                        ("agent", task),
                        ("environment", task),
                        ("sandbox", scoring.unwrap_or(false)),
                    ] {
                        let name = backend.role_container_name(role);
                        let cmd = backend.container_command(role, &name, root.path()).unwrap();
                        let args: Vec<_> = cmd.get_args().map(|x| x.to_str().unwrap()).collect();
                        let network = args.windows(2).find(|x| x[0] == "--network").unwrap()[1];
                        assert_eq!(
                            network,
                            if enabled { "host" } else { "none" },
                            "{docker}/{task}/{scoring:?}/{role}"
                        );
                    }
                    backend.companion_name = Some("companion".into());
                    for (role, name, expected) in [
                        (
                            "agent",
                            backend.role_container_name("agent"),
                            "container:companion",
                        ),
                        (
                            "external_service",
                            format!("{}-companion", backend.session_id),
                            if task { "bridge" } else { "none" },
                        ),
                        (
                            "sandbox",
                            backend.role_container_name("sandbox"),
                            if scoring.unwrap_or(false) {
                                "host"
                            } else {
                                "none"
                            },
                        ),
                    ] {
                        let cmd = backend.container_command(role, &name, root.path()).unwrap();
                        let args: Vec<_> = cmd.get_args().map(|x| x.to_str().unwrap()).collect();
                        assert_eq!(
                            args.windows(2).find(|x| x[0] == "--network").unwrap()[1],
                            expected
                        );
                    }
                    backend.cgroup = None;
                }
            }
        }
    }

    #[test]
    fn recovery_uses_owned_profile_after_dataset_binding_changes() {
        let root = tempfile::tempdir().unwrap();
        let groups = tempfile::tempdir().unwrap();
        let engine = |id: &str| Engine::Process {
            profile_id: id.into(),
            rootfs: root.path().join(id),
            bubblewrap: "/unused".into(),
            cgroup_parent: groups.path().into(),
        };
        let plan = json!({"plan_digest":"sha256:owned-attempt","internet_access":false});
        let backend = LinuxBackend::for_attempt(engine("old"), root.path(), &plan).unwrap();
        let session = backend.root.clone();
        std::mem::forget(backend); // Simulate loss of the owner process before open.
        assert_eq!(
            LinuxBackend::recover_configured_attempt(vec![engine("new")], root.path(), &plan)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISMATCH"
        );
        assert!(session.exists());
        LinuxBackend::recover_configured_attempt(
            vec![engine("new"), engine("old")],
            root.path(),
            &plan,
        )
        .unwrap();
        assert!(!session.exists());
    }

    #[test]
    fn invalid_scoring_network_is_rejected_before_creating_an_attempt() {
        let root = tempfile::tempdir().unwrap();
        for value in [json!(null), json!("true"), json!(1)] {
            let engine = Engine::Process {
                profile_id: "test".into(),
                rootfs: root.path().into(),
                bubblewrap: "/unused".into(),
                cgroup_parent: root.path().into(),
            };
            let result = LinuxBackend::for_attempt(
                engine,
                root.path(),
                &json!({"scoring_internet_access":value}),
            );
            assert!(
                matches!(result, Err(error) if error.code == "INVALID_SCORING_INTERNET_ACCESS")
            );
            assert_eq!(fs::read_dir(root.path()).unwrap().count(), 0);
        }
    }

    #[test]
    fn cpu_parallelism_defaults_follow_admitted_cpu_for_all_launchers() {
        for docker in [true, false] {
            let root = tempfile::tempdir().unwrap();
            let mut backend = image_engine(root.path(), docker);
            assert_eq!(
                backend.workspace_environment().unwrap_err().code,
                "BACKEND_NOT_OPEN"
            );
            backend.cgroup = Some("/sys/fs/cgroup/test-numerical-threads".into());
            for (cpu, expected) in [(0.01, "1"), (0.5, "1"), (1.5, "1"), (4.0, "4"), (8.0, "8")] {
                backend.resources = Some(json!({"cpu_cores":cpu,"memory_bytes":1073741824,
                    "process_limit":512,"disk_bytes":1073741824}));
                let mut process = Command::new("unused-bwrap");
                backend.process_workspace_environment(&mut process).unwrap();
                let args: Vec<_> = process.get_args().map(|x| x.to_str().unwrap()).collect();
                let process_env: std::collections::BTreeMap<_, _> = args
                    .chunks_exact(3)
                    .map(|x| {
                        assert_eq!(x[0], "--setenv");
                        (x[1], x[2])
                    })
                    .collect();
                let container = backend
                    .container_command("agent", "test-command", root.path())
                    .unwrap();
                let args: Vec<_> = container.get_args().map(|x| x.to_str().unwrap()).collect();
                let container_env: std::collections::BTreeMap<_, _> = args
                    .windows(2)
                    .filter(|x| x[0] == "--env")
                    .map(|x| x[1].split_once('=').unwrap())
                    .collect();
                assert_eq!(process_env, container_env);
                for name in CPU_PARALLELISM_ENV {
                    assert_eq!(container_env.get(name), Some(&expected));
                }
                assert_eq!(container_env.get("HOME"), Some(&"/workspace/.uenv-home"));
                assert_eq!(
                    container_env.get("XDG_CACHE_HOME"),
                    Some(&"/workspace/.uenv-cache")
                );
                assert_eq!(container_env.get("TMPDIR"), Some(&"/workspace/.uenv-tmp"));
                assert!(
                    args.windows(2)
                        .any(|x| x == ["--cpus", json!(cpu).to_string().as_str()])
                );
            }
        }
    }

    #[test]
    fn engine_probe_rejects_unsupported_driver_and_podman_runroot() {
        let root = tempfile::tempdir().unwrap();
        let executable = root.path().join("engine");
        let isolation = HostIsolation {
            bubblewrap: root.path().join("bwrap"),
            cgroup_parent: root.path().into(),
        };
        let docker = Engine::Docker {
            executable: executable.clone(),
            socket: root.path().join("socket"),
            isolation: isolation.clone(),
        };
        let podman = Engine::Podman {
            executable: executable.clone(),
            isolation,
        };
        for (driver, runroot, expected) in [
            ("cgroupfs", "/tmp/run", None),
            (
                "systemd",
                "/tmp/run",
                Some("CONTAINER_CGROUP_DRIVER_UNSUPPORTED"),
            ),
            ("cgroupfs", "", Some("PODMAN_RUNROOT_INVALID")),
        ] {
            fs::write(&executable, format!("#!/bin/sh\ncase \"$*\" in *Store.RunRoot*) printf '%s\\n' '{runroot}' ;; *) printf '%s\\n' '{driver}' ;; esac\n")).unwrap();
            fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
            let result = podman.validate_container_runtime(1000);
            assert_eq!(result.err().map(|e| e.code), expected.map(str::to_owned));
            if driver == "cgroupfs" {
                docker.validate_container_runtime(1000).unwrap();
            } else {
                assert_eq!(
                    docker.validate_container_runtime(1000).unwrap_err().code,
                    "CONTAINER_CGROUP_DRIVER_UNSUPPORTED"
                );
            }
        }
        fs::write(&executable, "#!/bin/sh\nexit 1\n").unwrap();
        assert!(docker.validate_container_runtime(1000).is_err());
    }

    #[test]
    fn process_backend_rejects_companion_without_starting_an_engine() {
        let root = tempfile::tempdir().unwrap();
        let mut backend = LinuxBackend::new(
            Engine::Process {
                profile_id: "sandbox".into(),
                rootfs: root.path().into(),
                bubblewrap: root.path().join("absent"),
                cgroup_parent: root.path().into(),
            },
            root.path(),
        )
        .unwrap();
        assert_eq!(
            backend.start_companion(&json!({}), 1000).unwrap_err().code,
            "COMPANION_BACKEND_UNSUPPORTED"
        );
    }

    #[test]
    fn completed_scoring_sessions_remain_recoverable() {
        let root = tempfile::tempdir().unwrap();
        let executable = root.path().join("engine");
        fs::write(&executable, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
        let backend = LinuxBackend::new(
            Engine::Docker {
                executable,
                socket: root.path().join("socket"),
                isolation: HostIsolation {
                    bubblewrap: root.path().join("bwrap"),
                    cgroup_parent: root.path().into(),
                },
            },
            root.path(),
        )
        .unwrap();
        for generation in [1, 2] {
            let name = format!("{}-sandbox-{generation}", backend.session_id);
            fs::write(backend.root.join(format!("create-{name}.pending")), &name).unwrap();
            fs::write(
                backend.root.join(format!("create-{name}.ack")),
                "a".repeat(64),
            )
            .unwrap();
        }
        backend.cleanup_containers().unwrap();
        backend.cleanup_containers().unwrap();
        for generation in [1, 2] {
            assert!(
                backend
                    .root
                    .join(format!(
                        "create-{}-sandbox-{generation}.cleaned",
                        backend.session_id
                    ))
                    .exists()
            );
        }
        fs::write(
            backend.root.join("create-foreign-sandbox-1.pending"),
            "foreign",
        )
        .unwrap();
        assert_eq!(
            backend.cleanup_containers().unwrap_err().code,
            "CONTAINER_OWNER_INVALID"
        );
    }

    #[test]
    fn spawn_failure_is_cleanable_but_unanswered_create_is_not() {
        let root = tempfile::tempdir().unwrap();
        let executable = root.path().join("engine");
        fs::write(&executable, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
        let backend = LinuxBackend::new(
            Engine::Docker {
                executable,
                socket: root.path().join("socket"),
                isolation: HostIsolation {
                    bubblewrap: "/unused".into(),
                    cgroup_parent: root.path().into(),
                },
            },
            root.path(),
        )
        .unwrap();
        let name = format!("{}-agent", backend.session_id);
        let mut command = command("/bin/true");
        command.arg("x".repeat(256 * 1024));
        assert_eq!(
            backend
                .create_container(&name, &mut command, 1000)
                .unwrap_err()
                .code,
            "PROCESS_START_FAILED"
        );
        backend.cleanup_containers().unwrap();
        assert!(backend.root.join(format!("create-{name}.cleaned")).exists());
        let name = format!("{}-environment", backend.session_id);
        fs::write(backend.root.join(format!("create-{name}.pending")), &name).unwrap();
        assert_eq!(
            backend.cleanup_containers().unwrap_err().code,
            "CONTAINER_CREATION_UNCONFIRMED"
        );
        fs::write(
            backend.root.join(format!("create-{name}.not-started")),
            "foreign",
        )
        .unwrap();
        assert_eq!(
            backend.cleanup_containers().unwrap_err().code,
            "CONTAINER_OWNER_INVALID"
        );
    }

    #[test]
    fn container_image_platform_must_match_worker() {
        assert!(validate_image_platform(b"linux/amd64\n", "x86_64").is_ok());
        assert!(validate_image_platform(b"linux/arm64\n", "aarch64").is_ok());
        for value in [
            b"linux/arm64".as_slice(),
            b"windows/amd64",
            b"linux/amd64 unexpected",
        ] {
            assert_eq!(
                validate_image_platform(value, "x86_64").unwrap_err().code,
                "IMAGE_PLATFORM_MISMATCH"
            );
        }
    }

    #[test]
    fn same_mount_set_contains_only_platform_namespaces() {
        let root = tempfile::tempdir().unwrap();
        for dir in [
            "packages/data",
            "packages/tools",
            "packages/agent",
            "packages/unselected",
            "opt/uenv/python",
            "opt/uenv/runtime",
        ] {
            fs::create_dir_all(root.path().join(dir)).unwrap();
        }
        let bootstrap =
            json!({"agent_package":{"directory":"/packages/agent"},"component_packages":[
                {"directory":"/packages/tools"},{"directory":"/packages/data"}
            ]})
            .to_string();
        let mounts = LinuxBackend::role_mounts(
            root.path(),
            Path::new("/packages/data"),
            &bootstrap,
            "/opt/uenv/runtime/bin/python3",
        )
        .unwrap();
        assert_eq!(mounts.len(), 5);
        assert!(
            mounts
                .iter()
                .any(|(_, path)| path == Path::new("/packages/agent"))
        );
        assert!(
            !mounts
                .iter()
                .any(|(_, path)| path == Path::new("/packages/unselected"))
        );
        assert!(
            mounts
                .iter()
                .all(|(source, _)| source.starts_with(root.path()))
        );
        assert_eq!(
            LinuxBackend::role_mounts(root.path(), Path::new("/usr"), "{}", "python3")
                .unwrap_err()
                .code,
            "INVALID_INSTALLED_PACKAGE_PATH"
        );
        let outside = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink(outside.path(), root.path().join("packages/escape")).unwrap();
        assert_eq!(
            LinuxBackend::role_mounts(root.path(), Path::new("/packages/escape"), "{}", "python3")
                .unwrap_err()
                .code,
            "INSTALLED_PACKAGE_PATH_ESCAPE"
        );
    }

    fn image_engine(root: &Path, docker: bool) -> LinuxBackend {
        let executable = root.join("engine");
        fs::write(
            &executable,
            r#"#!/bin/sh
cd "$(dirname "$0")" || exit 99
if [ "$1" = "--host" ]; then shift 2; fi
printf '%s\n' "$*" >> calls
case "$1 $2" in
  "info ") exit 0 ;;
  "image inspect") test -f ready || exit 1; cat platform ;;
  "image pull")
    test ! -f fail || exit 7
    if test -f slow; then sleep 10; fi
    touch ready ;;
  *) exit 98 ;;
esac
"#,
        )
        .unwrap();
        fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
        let platform = match std::env::consts::ARCH {
            "aarch64" => "linux/arm64\n",
            _ => "linux/amd64\n",
        };
        fs::write(root.join("platform"), platform).unwrap();
        let isolation = HostIsolation {
            bubblewrap: "/unused".into(),
            cgroup_parent: root.into(),
        };
        let engine = if docker {
            Engine::Docker {
                executable,
                socket: root.join("socket"),
                isolation,
            }
        } else {
            Engine::Podman {
                executable,
                isolation,
            }
        };
        LinuxBackend::new(engine, root).unwrap()
    }

    #[test]
    fn image_preparation_pins_cache_and_rejects_bad_platform() {
        for docker in [true, false] {
            let root = tempfile::tempdir().unwrap();
            let backend = image_engine(root.path(), docker);
            let image = format!("registry.example/repo@sha256:{}", "a".repeat(64));
            for value in ["repo:latest", "-repo@sha256:abc", "repo @sha256:abc"] {
                assert!(backend.prepare_image(value, || Ok(2000)).is_err());
            }
            assert!(!root.path().join("calls").exists());
            backend.prepare_image(&image, || Ok(2000)).unwrap();
            let calls = fs::read_to_string(root.path().join("calls")).unwrap();
            assert_eq!(calls.lines().count(), 4);
            assert!(
                calls
                    .lines()
                    .all(|line| line == "info" || line.ends_with(&image))
            );
            assert_eq!(
                calls
                    .lines()
                    .filter(|line| line.starts_with("image pull"))
                    .count(),
                1
            );
            backend.prepare_image(&image, || Ok(2000)).unwrap();
            assert_eq!(
                fs::read_to_string(root.path().join("calls"))
                    .unwrap()
                    .lines()
                    .count(),
                5
            );
            fs::write(root.path().join("platform"), "windows/amd64").unwrap();
            assert_eq!(
                backend.prepare_image(&image, || Ok(2000)).unwrap_err().code,
                "IMAGE_PLATFORM_MISMATCH"
            );
            assert_eq!(
                fs::read_to_string(root.path().join("calls"))
                    .unwrap()
                    .lines()
                    .count(),
                6
            );
        }
    }

    #[test]
    fn image_preparation_failure_and_timeout_do_not_report_ready() {
        let root = tempfile::tempdir().unwrap();
        let backend = image_engine(root.path(), false);
        let image = format!("registry.example/repo@sha256:{}", "b".repeat(64));
        fs::write(root.path().join("fail"), "").unwrap();
        assert_eq!(
            backend.prepare_image(&image, || Ok(2000)).unwrap_err().code,
            "IMAGE_PREPARATION_FAILED"
        );
        assert!(!root.path().join("ready").exists());
        fs::remove_file(root.path().join("fail")).unwrap();
        fs::write(root.path().join("slow"), "").unwrap();
        let start = Instant::now();
        assert_eq!(
            backend.prepare_image(&image, || Ok(100)).unwrap_err().code,
            "PROCESS_TIMEOUT"
        );
        assert!(start.elapsed() < Duration::from_secs(3));
        assert!(!root.path().join("ready").exists());
    }

    #[test]
    #[ignore = "requires a dedicated engine and an explicitly selected absent test image"]
    fn real_engine_downloads_exact_missing_image() {
        let base = PathBuf::from(std::env::var("UENV_BACKEND_TEST_ROOT").unwrap());
        let image = std::env::var("UENV_BACKEND_TEST_IMAGE").unwrap();
        let mode = std::env::var("UENV_BACKEND_TEST_ENGINE").unwrap();
        let isolation = HostIsolation {
            bubblewrap: base.join("tools/usr/bin/bwrap"),
            cgroup_parent: "/sys/fs/cgroup".into(),
        };
        let engine = match mode.as_str() {
            "docker" => Engine::Docker {
                executable: base.join("../.tools/docker/docker"),
                socket: base.join("dkr/docker.sock"),
                isolation,
            },
            "podman" => Engine::Podman {
                executable: base.join("pdm/podman"),
                isolation,
            },
            _ => panic!("container backend required"),
        };
        let parent = base.join("image-preparation-sessions");
        fs::create_dir_all(&parent).unwrap();
        let backend = LinuxBackend::new(engine, &parent).unwrap();
        let missing = run(
            backend
                .engine_command()
                .unwrap()
                .args(["image", "inspect", &image]),
            10000,
            OUTPUT_LIMIT,
        )
        .unwrap();
        assert_ne!(
            missing.exit_code, 0,
            "cold-cache verification requires a missing image"
        );
        backend.prepare_image(&image, || Ok(60000)).unwrap();
        let cached = run(
            backend
                .engine_command()
                .unwrap()
                .args(["image", "inspect", &image]),
            10000,
            OUTPUT_LIMIT,
        )
        .unwrap();
        assert_eq!(cached.exit_code, 0);
        // Existing immutable cache entries can be reused without a new download.
        backend.prepare_image(&image, || Ok(10000)).unwrap();
        assert!(backend.cgroup.is_none());
        assert!(backend.mounted.is_empty());
    }
}

#[cfg(test)]
mod scoring_binding_tests {
    use super::*;
    use crate::ports::ScoringBinding;
    fn binding(source: &str, destination: &str) -> ScoringBinding {
        ScoringBinding {
            source: source.into(),
            destination: destination.into(),
        }
    }
    #[test]
    fn grading_bindings_reject_host_sources_links_and_reserved_paths() {
        let root = tempfile::tempdir().unwrap();
        let mut backend = LinuxBackend::new(
            Engine::Process {
                profile_id: "test".into(),
                rootfs: root.path().into(),
                bubblewrap: root.path().join("bwrap"),
                cgroup_parent: root.path().into(),
            },
            root.path(),
        )
        .unwrap();
        let grading = backend.root.join("scoring");
        fs::create_dir_all(grading.join("repo")).unwrap();
        fs::create_dir_all(grading.join("tests")).unwrap();
        assert!(
            backend
                .validate_scoring_bindings(&[binding("repo", "/app")])
                .is_err()
        );
        backend.frozen = true;
        backend
            .validate_scoring_bindings(&[binding("repo", "/app"), binding("tests", "/tests")])
            .unwrap();
        for entry in [
            binding("/etc", "/tests"),
            binding("../workspace", "/tests"),
            binding("repo", "/"),
            binding("repo", "/workspace/escape"),
            binding("repo", "/tests/../opt"),
            binding("repo", "/proc"),
            binding("repo", "/packages"),
            binding("repo", "/tests,readonly"),
        ] {
            assert!(backend.validate_scoring_bindings(&[entry]).is_err());
        }
        assert!(
            backend
                .validate_scoring_bindings(&[
                    binding("repo", "/tests"),
                    binding("tests", "/tests/child")
                ])
                .is_err()
        );
        std::os::unix::fs::symlink(root.path(), grading.join("escape")).unwrap();
        assert!(
            backend
                .validate_scoring_bindings(&[binding("escape", "/tests")])
                .is_err()
        );
        assert!(backend.scoring_bindings.is_empty());
        backend
            .configure_scoring_bindings(&[binding("repo", "/app")])
            .unwrap();
        assert_eq!(backend.scoring_generation, 1);
        assert_eq!(backend.scoring_bindings[0].destination, "/app");
        assert!(grading.join("repo").is_dir());
    }
}

#[cfg(test)]
mod removal_reconciliation_tests {
    use super::*;
    #[test]
    fn removal_reconciles_lost_reply_and_never_releases_a_live_container() {
        for mode in [
            "gone",
            "delayed",
            "slow-owner",
            "owner-budget",
            "lost-reply",
            "still-present",
            "foreign",
        ] {
            let root = tempfile::tempdir().unwrap();
            let executable = root.path().join("engine");
            let backend = LinuxBackend::new(
                Engine::Docker {
                    executable: executable.clone(),
                    socket: root.path().join("socket"),
                    isolation: HostIsolation {
                        bubblewrap: "/unused".into(),
                        cgroup_parent: root.path().into(),
                    },
                },
                root.path(),
            )
            .unwrap();
            let id = "a".repeat(64);
            let owner = if mode == "foreign" {
                "foreign".to_owned()
            } else {
                backend.container_owner().unwrap()
            };
            let marker = root.path().join("removed");
            let record = root.path().join("delete-id");
            let remove = match mode {
                "gone" | "slow-owner" => format!("touch '{}'; exit 1", marker.display()),
                "delayed" => format!("sleep 0.06; touch '{}'; exit 0", marker.display()),
                "lost-reply" => format!("touch '{}'; sleep 10", marker.display()),
                _ => "exit 0".to_owned(),
            };
            let owner_delay = match mode {
                "slow-owner" => "sleep 0.08;",
                "owner-budget" => "sleep 0.3;",
                _ => "",
            };
            fs::write(
                &executable,
                format!(
                    r#"#!/bin/sh
case "$*" in
  *"container inspect"*) {owner_delay} printf '%s\n' '{{"uenv.session_digest":"{owner}"}}' ;;
  *"name=^/"*) {owner_delay} printf '%s\n' '{id}' ;;
  *"id={id}"*) if [ ! -f '{marker}' ]; then printf '%s\n' '{id}'; fi ;;
  *"rm -f"*) printf '%s\n' "$*" > '{record}'; {remove} ;;
  *) exit 2 ;;
esac
"#,
                    marker = marker.display(),
                    record = record.display()
                ),
            )
            .unwrap();
            fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
            let started = Instant::now();
            let result = backend.remove_owned_container("owned-task", 400);
            if mode == "owner-budget" {
                assert_eq!(result.unwrap_err().code, "PROCESS_TIMEOUT");
                assert!(!record.exists());
                assert!(started.elapsed().as_secs_f64() < 0.7);
            } else if mode == "foreign" {
                assert_eq!(result.unwrap_err().code, "CONTAINER_OWNER_MISMATCH");
                assert!(!record.exists());
            } else if mode == "still-present" {
                assert_eq!(result.unwrap_err().code, "CONTAINER_CLEANUP_FAILED");
                assert!(!marker.exists());
            } else {
                assert_eq!(result.unwrap(), true, "{mode}");
            }
            if record.exists() {
                let args = fs::read_to_string(&record).unwrap();
                assert!(args.trim_end().ends_with(&id));
                assert!(!args.contains("owned-task"));
            }
            assert!(started.elapsed().as_secs_f64() < 2.0, "{mode}");
        }
    }
}

#[cfg(test)]
mod stop_reconciliation_tests {
    use super::*;

    #[test]
    fn stop_confirms_exit_within_the_original_budget_and_keeps_ownership() {
        for mode in [
            "delayed-error",
            "delayed-success",
            "lost-reply",
            "already-stopped",
            "still-running",
            "foreign",
            "invalid-state",
            "slow-inspect",
        ] {
            let root = tempfile::tempdir().unwrap();
            let executable = root.path().join("engine");
            let backend = LinuxBackend::new(
                Engine::Docker {
                    executable: executable.clone(),
                    socket: root.path().join("socket"),
                    isolation: HostIsolation {
                        bubblewrap: "/unused".into(),
                        cgroup_parent: root.path().into(),
                    },
                },
                root.path(),
            )
            .unwrap();
            let id = "a".repeat(64);
            let owner = if mode == "foreign" {
                "foreign".to_owned()
            } else {
                backend.container_owner().unwrap()
            };
            let record = root.path().join("kill-id");
            let observations = root.path().join("observations");
            let kill = match mode {
                "delayed-error" | "already-stopped" => "exit 1",
                "lost-reply" => "sleep 10",
                _ => "exit 0",
            };
            let state = match mode {
                "still-running" => "printf 'true\\n'",
                "invalid-state" => "printf 'unknown\\n'",
                "slow-inspect" => "sleep 10; printf 'false\\n'",
                "already-stopped" | "lost-reply" => "printf 'false\\n'",
                _ => "if [ \"$n\" -lt 3 ]; then printf 'true\\n'; else printf 'false\\n'; fi",
            };
            fs::write(&executable, format!(r#"#!/bin/sh
case "$*" in
  *"name=^/"*) printf '%s\n' '{id}' ;;
  *".Config.Labels"*) printf '%s\n' '{{"uenv.session_digest":"{owner}"}}' ;;
  *"kill --signal KILL"*) printf '%s\n' "$*" >> '{record}'; {kill} ;;
  *".State.Running"*) n=0; [ ! -f '{observations}' ] || n=$(cat '{observations}'); n=$((n+1)); printf '%s' "$n" > '{observations}'; {state} ;;
  *) exit 2 ;;
esac
"#, record=record.display(), observations=observations.display())).unwrap();
            fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
            let started = Instant::now();
            let result = backend.stop_owned_container("owned-task", 700);
            match mode {
                "foreign" => {
                    assert_eq!(result.unwrap_err().code, "CONTAINER_OWNER_MISMATCH");
                    assert!(!record.exists());
                }
                "still-running" | "slow-inspect" | "invalid-state" => {
                    assert_eq!(result.unwrap_err().code, "COMPANION_STOP_FAILED", "{mode}");
                }
                _ => result.unwrap(),
            }
            if record.exists() {
                let args = fs::read_to_string(&record).unwrap();
                assert_eq!(args.lines().count(), 1, "do not repeatedly issue kill");
                assert!(args.trim_end().ends_with(&id));
                assert!(!args.contains("owned-task"));
            }
            if mode.starts_with("delayed-") {
                assert_eq!(fs::read_to_string(&observations).unwrap(), "3");
            }
            assert!(started.elapsed().as_secs_f64() < 1.8, "{mode}");
        }
    }
}
