//! Deployment identities and pure capacity estimation. No operating-system I/O.
use super::resource_fit::compatible;
use super::resource_fit::fits;
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;
use std::path::PathBuf;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AutoscalingSettings {
    pub enabled: bool,
    pub min_workers: usize,
    pub max_workers: usize,
    pub scale_up_delay_ms: u64,
    pub scale_down_idle_ms: u64,
    pub max_starting_workers: usize,
}
impl Default for AutoscalingSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            min_workers: 0,
            max_workers: 0,
            scale_up_delay_ms: 5000,
            scale_down_idle_ms: 60000,
            max_starting_workers: 1,
        }
    }
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Machine {
    pub id: String,
    /// None executes the same installed helper locally. SSH uses strict host keys.
    pub ssh_target: Option<String>,
    pub ssh_identity_file: Option<PathBuf>,
    pub helper: PathBuf,
    pub work_directory: PathBuf,
    pub worker_host: String,
    pub port_start: u16,
    pub port_end: u16,
    pub resource_capacity: Value,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct WorkerTemplate {
    pub program: PathBuf,
    pub program_digest: String,
    /// The ordinary Worker configuration, excluding generated instance fields.
    pub config: Value,
    /// Worker daemon overhead, in addition to its task resource_capacity.
    pub control_resources: Value,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct DeploymentConfiguration {
    pub machines: Vec<Machine>,
    pub worker: WorkerTemplate,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct MachineProbe {
    pub sampled_at_ms: u64,
    pub available_memory_bytes: u64,
    pub available_disk_bytes: u64,
    pub cpu_pressure: f64,
    pub memory_pressure: f64,
    pub io_pressure: f64,
}
impl MachineProbe {
    pub fn admits(&self, allocations: &[Value], now: u64) -> bool {
        if self.sampled_at_ms > now
            || now - self.sampled_at_ms > 15000
            || [self.cpu_pressure, self.memory_pressure, self.io_pressure]
                .iter()
                .any(|p| !p.is_finite() || *p < 0.0 || *p >= 50.0)
        {
            return false;
        }
        ["memory_bytes", "disk_bytes"]
            .iter()
            .zip([self.available_memory_bytes, self.available_disk_bytes])
            .all(|(key, limit)| {
                allocations
                    .iter()
                    .try_fold(0u128, |n, a| a[*key].as_u64().map(|v| n + v as u128))
                    .is_some_and(|n| n <= limit as u128)
            })
    }
}
#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum InstanceState {
    Starting,
    Running,
    Draining,
    Stopped,
}
#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ProcessState {
    Absent,
    Running,
    Stopped,
    Unknown,
}
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ManagedWorker {
    pub worker_id: String,
    pub machine: Machine,
    pub port: u16,
    pub template: WorkerTemplate,
    pub registration: Value,
    pub token: String,
    pub state: InstanceState,
    pub created_at_ms: u64,
    pub idle_since_ms: Option<u64>,
    pub retry_after_ms: u64,
    pub last_error: Option<String>,
}
impl ManagedWorker {
    pub fn allocations(&self) -> Vec<Value> {
        vec![
            self.registration["resource_capacity"].clone(),
            self.template.control_resources.clone(),
        ]
    }
}
pub fn validate(
    settings: &AutoscalingSettings,
    config: Option<&DeploymentConfiguration>,
) -> Result<()> {
    if settings.min_workers > settings.max_workers
        || settings.max_starting_workers == 0
        || settings.scale_down_idle_ms == 0
    {
        return Err(ControlError::new("INVALID_AUTOSCALING_LIMITS"));
    }
    if !settings.enabled {
        return Ok(());
    }
    let config = config.ok_or_else(|| ControlError::new("DEPLOYMENT_CONFIGURATION_REQUIRED"))?;
    if config.machines.is_empty() || settings.max_workers == 0 {
        return Err(ControlError::new("NO_MANAGED_WORKER_CAPACITY"));
    }
    let safe = |s: &str| {
        !s.is_empty()
            && s.chars()
                .all(|c| c.is_ascii_alphanumeric() || "._-".contains(c))
    };
    let absolute_clean = |p: &std::path::Path| {
        p.is_absolute()
            && !p.components().any(|c| {
                matches!(
                    c,
                    std::path::Component::ParentDir | std::path::Component::CurDir
                )
            })
    };
    let mut ids = std::collections::BTreeSet::new();
    let mut locations = std::collections::BTreeSet::new();
    for m in &config.machines {
        if !safe(&m.id)
            || !ids.insert(&m.id)
            || !locations.insert((&m.ssh_target, &m.work_directory))
            || !absolute_clean(&m.helper)
            || !absolute_clean(&m.work_directory)
            || m.ssh_identity_file
                .as_ref()
                .is_some_and(|p| !absolute_clean(p))
            || m.work_directory.components().count() < 3
            || m.port_start == 0
            || m.port_end < m.port_start
            || m.worker_host.parse::<std::net::IpAddr>().is_err()
            || m.worker_host
                .chars()
                .any(|c| !c.is_ascii_alphanumeric() && !".-:".contains(c))
            || m.ssh_target.as_ref().is_some_and(|s| {
                s.is_empty()
                    || s.starts_with('-')
                    || s.chars()
                        .any(|c| !c.is_ascii_alphanumeric() && !"@._-:".contains(c))
            })
        {
            return Err(ControlError::new("INVALID_DEPLOYMENT_MACHINE"));
        }
        fits(&m.resource_capacity, &[])?;
    }
    let t = &config.worker;
    if !absolute_clean(&t.program)
        || !t.program_digest.starts_with("sha256:")
        || t.program_digest.len() != 71
        || !t.program_digest.as_bytes()[7..]
            .iter()
            .all(|b| b.is_ascii_hexdigit())
        || t.config["capacity"].as_u64().unwrap_or(0) == 0
    {
        return Err(ControlError::new("INVALID_WORKER_TEMPLATE"));
    }
    for generated in ["worker_id", "listen", "endpoint", "database", "token_file"] {
        if t.config.get(generated).is_some() {
            return Err(ControlError::new("GENERATED_WORKER_FIELD_IN_TEMPLATE"));
        }
    }
    if t.config["runtime"].get("session_directory").is_some() {
        return Err(ControlError::new("GENERATED_WORKER_FIELD_IN_TEMPLATE"));
    }
    if t.config["runtime"]["process_profiles"]
        .as_object()
        .is_some_and(|profiles| profiles.values().any(|p| p.get("cgroup_parent").is_some()))
    {
        return Err(ControlError::new("GENERATED_WORKER_FIELD_IN_TEMPLATE"));
    }
    if ["docker", "podman"]
        .iter()
        .any(|engine| t.config["runtime"][engine].get("cgroup_parent").is_some())
    {
        return Err(ControlError::new("GENERATED_WORKER_FIELD_IN_TEMPLATE"));
    }
    fits(&t.config["resource_capacity"], &[])?;
    fits(&t.control_resources, &[])?;
    for resources in [&t.config["resource_capacity"], &t.control_resources] {
        if resources["cpu_cores"]
            .as_f64()
            .is_none_or(|c| !c.is_finite() || c <= 0.0)
            || ["memory_bytes", "disk_bytes", "process_limit"]
                .iter()
                .any(|k| resources[*k].as_u64().unwrap_or(0) == 0)
        {
            return Err(ControlError::new("INVALID_WORKER_RESOURCE_ALLOCATION"));
        }
    }
    Ok(())
}

/// Estimate using the same compatibility and cumulative resource rules as placement.
pub fn additional_workers(
    plans: &[Value],
    snapshots: &[Value],
    instances: &[ManagedWorker],
    template_registration: &Value,
    now: u64,
) -> Result<usize> {
    struct Bin {
        registration: Value,
        load: u64,
        allocations: Vec<Value>,
    }
    impl Bin {
        fn put(&mut self, p: &Value) -> Result<bool> {
            if !compatible(&self.registration, p)
                || self.load >= self.registration["capacity"].as_u64().unwrap_or(0)
            {
                return Ok(false);
            }
            self.allocations.push(p["backend"]["resources"].clone());
            if !fits(&self.registration["resource_capacity"], &self.allocations)? {
                self.allocations.pop();
                return Ok(false);
            }
            self.load += 1;
            Ok(true)
        }
    }
    let mut bins = Vec::new();
    for s in snapshots {
        let reg = &s["registration"];
        let hb = &s["heartbeat"];
        if s["draining"] == true
            || hb.is_null()
            || hb["draining"] == true
            || now.saturating_sub(s["seen_at_ms"].as_u64().unwrap_or(0)) > 15000
        {
            continue;
        }
        let reservations = s["reservations"].as_array().unwrap();
        if hb["active_leases"]
            .as_array()
            .unwrap()
            .iter()
            .any(|l| !s["known_leases"].as_array().unwrap().contains(l))
        {
            continue;
        }
        bins.push(Bin {
            registration: reg.clone(),
            load: (reservations.len() as u64).max(
                reg["capacity"]
                    .as_u64()
                    .unwrap()
                    .saturating_sub(hb["available_slots"].as_u64().unwrap()),
            ),
            allocations: reservations
                .iter()
                .map(|d| d["plan"]["backend"]["resources"].clone())
                .collect(),
        });
    }
    for i in instances
        .iter()
        .filter(|i| i.state == InstanceState::Starting)
    {
        // A newly registered instance is already counted by the ready snapshot.
        if bins
            .iter()
            .any(|b| b.registration["worker_id"] == i.worker_id)
        {
            continue;
        }
        bins.push(Bin {
            registration: i.registration.clone(),
            load: 0,
            allocations: vec![],
        });
    }
    let mut added = 0;
    for p in plans
        .iter()
        .filter(|p| p["deadline_at_ms"].as_u64().unwrap_or(0) > now)
    {
        let mut placed = false;
        for b in &mut bins {
            if b.put(p)? {
                placed = true;
                break;
            }
        }
        if placed {
            continue;
        }
        let mut b = Bin {
            registration: template_registration.clone(),
            load: 0,
            allocations: vec![],
        };
        if b.put(p)? {
            added += 1;
            bins.push(b);
        }
    }
    Ok(added)
}
