//! Trusted Worker-wide resource headroom for placement feedback.
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

/// Read only the aggregate task cgroup used by all selected backends. A
/// mismatch between runtime cgroup roots or the registered memory limit makes
/// the signal unknown instead of substituting host-wide memory statistics.
pub fn sample(
    settings: &super::managed_executor::RuntimeSettings,
    registration: &Value,
) -> Option<Value> {
    let cgroup = task_cgroup(settings)?;
    let registered = registration["resource_capacity"]["memory_bytes"].as_u64()?;
    let maximum = read_counter(&cgroup.join("memory.max"))?;
    let current = read_counter(&cgroup.join("memory.current"))?;
    if maximum != registered {
        return None;
    }
    Some(json!({"memory_bytes": maximum.saturating_sub(current)}))
}

fn task_cgroup(settings: &super::managed_executor::RuntimeSettings) -> Option<PathBuf> {
    let mut paths = settings
        .process_profiles
        .values()
        .map(|profile| profile.cgroup_parent.as_path())
        .chain(
            settings
                .docker
                .iter()
                .map(|engine| engine.cgroup_parent.as_path()),
        )
        .chain(
            settings
                .podman
                .iter()
                .map(|engine| engine.cgroup_parent.as_path()),
        );
    let first = paths.next()?.to_path_buf();
    paths.all(|path| path == first).then_some(first)
}

fn read_counter(path: &Path) -> Option<u64> {
    std::fs::read_to_string(path).ok()?.trim().parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::application::managed_executor::{ProcessProfile, RuntimeSettings};
    use std::collections::BTreeMap;

    pub(super) fn settings(root: &Path) -> RuntimeSettings {
        RuntimeSettings {
            python: "/usr/bin/python3".into(),
            role_python: "/usr/bin/python3".into(),
            platform_rootfs: root.into(),
            session_directory: root.into(),
            process_profiles: BTreeMap::from([(
                "default".into(),
                ProcessProfile {
                    rootfs: root.into(),
                    bubblewrap: root.join("bwrap"),
                    cgroup_parent: root.into(),
                },
            )]),
            default_process_profile: Some("default".into()),
            docker: None,
            podman: None,
            component_packages: vec![],
            dataset_selections: vec![],
            model_credentials_file: None,
            prepared_images: vec![],
            preparation: Default::default(),
        }
    }

    #[test]
    fn observes_new_publication_by_durable_owner_without_startup_binding() {
        use uenv_runtime::backends::LinuxBackend;
        let dir = tempfile::tempdir().unwrap();
        let mut settings = settings(dir.path());
        settings.session_directory = dir.path().join("sessions");
        std::fs::create_dir(&settings.session_directory).unwrap();
        for (name, value) in [
            ("memory.max", "1000000000"),
            ("memory.current", "1000"),
            ("memory.events", "oom_kill 0\n"),
        ] {
            std::fs::write(dir.path().join(name), value).unwrap();
        }
        let plan = json!({"plan_digest":"new-publication-plan", "attempt_id":1,
            "backend":{"implementation":{"id":"backends/process"}},
            "task":{"dataset":{"id":"new-data","revision":"new","split":"test","subset":""}}});
        // Startup settings intentionally have no task-local publication binding.
        assert!(super::super::runtime_resources::engine(&settings, &plan).is_err());
        let engines =
            super::super::runtime_resources::configured_engines(&settings, &plan).unwrap();
        let registration = json!({"instance_id":"test-instance",
            "resource_capacity":{"memory_bytes":1000000000}});
        let dispatch = json!({"plan":plan,"lease":{"lease_id":"new-lease"}});
        let observer = MemoryObserver::new(settings.clone());
        let pending = observer.observation(&registration, &[dispatch.clone()]);
        assert_eq!(pending["state"], "hold");
        assert_eq!(pending["observed_leases"], json!([]));
        let _backend =
            LinuxBackend::for_attempt(engines[0].clone(), &settings.session_directory, &plan)
                .unwrap();
        let scope = std::fs::read_dir(&settings.session_directory)
            .unwrap()
            .next()
            .unwrap()
            .unwrap();
        let group = dir.path().join(scope.file_name());
        std::fs::create_dir(&group).unwrap();
        std::fs::write(group.join("memory.current"), "123").unwrap();
        let running = observer.observation(&registration, &[dispatch.clone()]);
        assert_eq!(running["state"], "hold");
        assert_eq!(running["observed_leases"], json!(["new-lease"]));
        assert_eq!(observer.attempt_memory(&plan), Some(123));
        std::fs::write(scope.path().join("owner.json"), "{}").unwrap();
        assert_eq!(
            observer.observation(&registration, &[dispatch])["state"],
            "unknown"
        );
        assert_eq!(observer.attempt_memory(&plan), None);
    }

    #[test]
    fn reports_only_headroom_from_the_matching_worker_task_cgroup() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("memory.max"), "1000\n").unwrap();
        std::fs::write(dir.path().join("memory.current"), "275\n").unwrap();
        let registration = json!({"resource_capacity":{"memory_bytes":1000}});
        assert_eq!(
            sample(&settings(dir.path()), &registration),
            Some(json!({"memory_bytes":725}))
        );
        std::fs::write(dir.path().join("memory.current"), "1200\n").unwrap();
        assert_eq!(
            sample(&settings(dir.path()), &registration),
            Some(json!({"memory_bytes":0}))
        );
        assert_eq!(
            sample(
                &settings(dir.path()),
                &json!({"resource_capacity":{"memory_bytes":999}})
            ),
            None
        );
    }
}

/// One memory observation owner shared by heartbeat and final claim. No new
/// CPU, disk or I/O telemetry is introduced here.
pub struct MemoryObserver {
    settings: super::managed_executor::RuntimeSettings,
    state: std::sync::Mutex<PressureState>,
}
struct PressureState {
    sequence: u64,
    last: Option<std::time::Instant>,
    previous_oom: Option<u64>,
    previous_stall: Option<u64>,
    psi_supported: bool,
    headroom: std::collections::VecDeque<(std::time::Instant, u64)>,
    high_ms: u64,
    critical_ms: u64,
    healthy_ms: u64,
    held: bool,
    critical: bool,
}
impl Default for PressureState {
    fn default() -> Self {
        Self {
            sequence: 0,
            last: None,
            previous_oom: None,
            previous_stall: None,
            psi_supported: false,
            headroom: Default::default(),
            high_ms: 0,
            critical_ms: 0,
            healthy_ms: 0,
            held: true,
            critical: false,
        }
    }
}
impl PressureState {
    fn unknown(&mut self) {
        self.held = true;
        self.high_ms = 0;
        self.critical_ms = 0;
        self.healthy_ms = 0;
        self.last = None;
        self.previous_stall = None;
        self.headroom.clear();
    }
    fn update(
        &mut self,
        now: std::time::Instant,
        available: u64,
        guard: u64,
        oom: u64,
        stall: Option<u64>,
    ) -> &'static str {
        let new_oom = self.previous_oom.is_some_and(|old| oom > old);
        if self.previous_oom.is_some_and(|old| oom < old) {
            self.unknown();
            self.previous_oom = Some(oom);
            return "unknown";
        }
        if new_oom {
            self.held = true;
            self.critical = true;
            self.healthy_ms = 0;
        }
        self.previous_oom = Some(oom);
        if let Some(last) = self.last {
            let elapsed = now.saturating_duration_since(last);
            if elapsed >= std::time::Duration::from_secs(1) {
                let dt = elapsed.as_micros();
                let pressure = match (stall, self.previous_stall) {
                    (Some(a), Some(b)) if a >= b && u128::from(a - b) <= dt => {
                        Some(u128::from(a - b) * 10_000 / dt)
                    }
                    (None, None) if !self.psi_supported => Some(0),
                    _ => None,
                };
                if elapsed > std::time::Duration::from_secs(3) || pressure.is_none() {
                    self.unknown();
                    self.last = Some(now);
                    self.previous_stall = stall;
                    return "unknown";
                }
                self.headroom.push_back((now, available));
                while self.headroom.len() > 1
                    && now.saturating_duration_since(self.headroom[1].0).as_secs() >= 10
                {
                    self.headroom.pop_front();
                }
                let p = pressure.unwrap();
                let ms = elapsed.as_millis() as u64;
                self.high_ms = if available < guard || p >= 200 {
                    self.high_ms.saturating_add(ms)
                } else {
                    0
                };
                self.critical_ms = if available < guard / 2 || p >= 1000 {
                    self.critical_ms.saturating_add(ms)
                } else {
                    0
                };
                self.healthy_ms = if available >= guard.saturating_mul(2) && p < 100 && !new_oom {
                    self.healthy_ms.saturating_add(ms)
                } else {
                    0
                };
                if self.high_ms >= 3000 {
                    self.held = true;
                }
                if self.critical_ms >= 3000 {
                    self.held = true;
                    self.critical = true;
                }
                if self.healthy_ms >= 10_000 {
                    self.held = false;
                    self.critical = false;
                }
                self.last = Some(now);
                self.previous_stall = stall;
            }
        } else {
            self.last = Some(now);
            self.previous_stall = stall;
        }
        if self.critical {
            "critical"
        } else if self.held {
            "hold"
        } else {
            "normal"
        }
    }
}
impl MemoryObserver {
    pub fn new(settings: super::managed_executor::RuntimeSettings) -> Self {
        Self {
            settings,
            state: Default::default(),
        }
    }
    pub fn observation(&self, registration: &Value, dispatches: &[Value]) -> Value {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.sequence = state.sequence.saturating_add(1).max(1);
        let mut out = json!({"worker_instance":registration["instance_id"],"sequence":state.sequence,
            "age_ms":0,"state":"unknown","observed_leases":[]});
        let Some(root) = task_cgroup(&self.settings) else {
            state.unknown();
            return out;
        };
        // The installer delegates sibling daemon/tasks groups. Never
        // substitute the whole host or attribute this shared value to a task.
        if let Some(parent) = root.parent()
            && let Ok(daemon) = crate::bootstrap::current()
            && root.file_name().is_some_and(|name| name == "tasks")
            && daemon == parent.join("daemon")
            && let Some(bytes) = read_counter(&daemon.join("memory.current"))
        {
            out["worker_daemon_memory_bytes"] = json!(bytes);
        }
        // Credit only scopes that existed before the aggregate read. Pending
        // claims and just-removed scopes remain charged without add-back.
        let mut observed = Vec::new();
        for dispatch in dispatches {
            if dispatch["plan"]["execution_kind"] == "instance_interaction" {
                continue;
            }
            let scope =
                super::runtime_resources::configured_engines(&self.settings, &dispatch["plan"])
                    .and_then(|engine| {
                        uenv_runtime::backends::LinuxBackend::observes_attempt(
                            &engine,
                            &self.settings.session_directory,
                            &dispatch["plan"],
                        )
                    });
            match scope {
                Ok(true) => observed.push(dispatch["lease"]["lease_id"].clone()),
                Ok(false) => {}
                Err(_) => {
                    state.unknown();
                    return out;
                }
            }
        }
        if observed.len() > 8192 {
            state.unknown();
            return out;
        }
        let Some(available) =
            sample(&self.settings, registration).and_then(|v| v["memory_bytes"].as_u64())
        else {
            state.unknown();
            return out;
        };
        let Some(oom) = std::fs::read_to_string(root.join("memory.events"))
            .ok()
            .and_then(|s| counter(&s, "oom_kill"))
        else {
            state.unknown();
            return out;
        };
        let stall = match std::fs::read_to_string(root.join("memory.pressure")) {
            Ok(text) => {
                state.psi_supported = true;
                let value = text.lines().find(|l| l.starts_with("full ")).and_then(|l| {
                    l.split_whitespace()
                        .find_map(|v| v.strip_prefix("total=")?.parse().ok())
                });
                let Some(value) = value else {
                    state.unknown();
                    return out;
                };
                Some(value)
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound && !state.psi_supported => {
                None
            }
            Err(_) => {
                state.unknown();
                return out;
            }
        };
        let guard = uenv_common::resource_admission::memory_guard(
            registration["resource_capacity"]["memory_bytes"]
                .as_u64()
                .unwrap_or(0),
        );
        let pressure = state.update(std::time::Instant::now(), available, guard, oom, stall);
        out["observed_leases"] = json!(observed);
        out["available_bytes"] = json!(available);
        out["oom_kill_count"] = json!(oom);
        if let Some(stall) = stall {
            out["memory_full_stall_us"] = json!(stall);
        }
        out["state"] = json!(pressure);
        if pressure != "unknown" {
            if let (Some((start, first)), Some((end, last))) =
                (state.headroom.front(), state.headroom.back())
            {
                let ms = end.saturating_duration_since(*start).as_millis();
                if (10_000..=13_000).contains(&ms) {
                    out["growth_bytes_per_second"] =
                        json!((u128::from(first.saturating_sub(*last)) * 1000).div_ceil(ms) as u64);
                }
            }
        }
        out
    }
    pub fn attempt_memory(&self, plan: &Value) -> Option<u64> {
        let engine = super::runtime_resources::configured_engines(&self.settings, plan).ok()?;
        uenv_runtime::backends::LinuxBackend::attempt_memory(
            &engine,
            &self.settings.session_directory,
            plan,
        )
        .ok()
        .flatten()
    }
    pub fn admit(
        &self,
        registration: &Value,
        dispatch: &Value,
        active: &[Value],
    ) -> uenv_contracts::Result<()> {
        use uenv_common::resource_admission as arithmetic;
        use uenv_contracts::ControlError;
        let mut allocations = active
            .iter()
            .map(|d| {
                arithmetic::allocation(
                    registration,
                    &d["plan"],
                    &d["scheduling_estimate"]["resources"],
                )
            })
            .collect::<Vec<_>>();
        let mut capacity = registration["resource_capacity"].clone();
        if let Some(decision) = dispatch.pointer("/scheduling_estimate/decision") {
            let memory = registration["resource_capacity"]["memory_bytes"]
                .as_u64()
                .unwrap_or(0);
            if memory < arithmetic::memory_guard(memory).saturating_mul(4) {
                return Err(ControlError::new("WORKER_MEMORY_CAPACITY_TOO_SMALL"));
            }
            let observation = self.observation(registration, active);
            if observation["state"] == "unknown" {
                return Err(ControlError::new("WORKER_OBSERVATION_STALE"));
            }
            if observation["state"] != "normal" {
                return Err(ControlError::new("WORKER_PRESSURE_BLOCKED"));
            }
            let observed = active
                .iter()
                .filter(|d| {
                    observation["observed_leases"]
                        .as_array()
                        .unwrap()
                        .contains(&d["lease"]["lease_id"])
                })
                .map(|d| {
                    arithmetic::allocation(
                        registration,
                        &d["plan"],
                        &d["scheduling_estimate"]["resources"],
                    )
                })
                .collect::<Vec<_>>();
            capacity = arithmetic::clamp_to_available(
                &capacity,
                Some(&json!({"memory_bytes":observation["available_bytes"]})),
                &observed,
            )?;
            capacity = arithmetic::protect_capacity(
                &capacity,
                &registration["resource_capacity"],
                decision["exploration_reserve_ratio"]
                    .as_f64()
                    .ok_or_else(|| ControlError::new("INVALID_EXPLORATION_RESERVE"))?,
            )?;
        }
        allocations.push(arithmetic::allocation(
            registration,
            &dispatch["plan"],
            &dispatch["scheduling_estimate"]["resources"],
        ));
        if !arithmetic::fits(&capacity, &allocations)? {
            return Err(ControlError::new("WORKER_RESOURCE_REJECTED"));
        }
        Ok(())
    }
}
fn counter(text: &str, key: &str) -> Option<u64> {
    text.lines().find_map(|line| {
        let mut parts = line.split_whitespace();
        (parts.next()? == key)
            .then(|| parts.next()?.parse().ok())
            .flatten()
    })
}

#[cfg(test)]
mod pressure_tests {
    use super::*;
    use std::time::{Duration, Instant};
    #[test]
    fn pressure_requires_continuous_evidence_and_recovers_with_hysteresis() {
        let mut state = PressureState::default();
        state.psi_supported = true;
        let start = Instant::now();
        for t in 0..10 {
            assert_eq!(
                state.update(start + Duration::from_secs(t), 200, 64, 0, Some(0)),
                "hold"
            );
        }
        assert_eq!(
            state.update(start + Duration::from_secs(10), 200, 64, 0, Some(0)),
            "normal"
        );
        for t in 11..13 {
            assert_eq!(
                state.update(start + Duration::from_secs(t), 20, 64, 0, Some(0)),
                "normal"
            );
        }
        assert_eq!(
            state.update(start + Duration::from_secs(13), 20, 64, 0, Some(0)),
            "critical"
        );
        assert_eq!(
            state.update(start + Duration::from_secs(14), 200, 64, 0, Some(0)),
            "critical"
        );
        assert_eq!(
            state.update(start + Duration::from_secs(18), 200, 64, 0, Some(0)),
            "unknown"
        );
        for t in 19..28 {
            assert_ne!(
                state.update(start + Duration::from_secs(t), 200, 64, 0, Some(0)),
                "normal"
            );
        }
        assert_eq!(
            state.update(start + Duration::from_secs(28), 200, 64, 0, Some(0)),
            "normal"
        );
        assert_eq!(
            state.update(start + Duration::from_millis(28_100), 200, 64, 1, Some(0)),
            "critical"
        );
    }
    #[test]
    fn missing_or_rolled_back_pressure_is_never_healthy() {
        let mut state = PressureState::default();
        state.psi_supported = true;
        let now = Instant::now();
        state.update(now, 200, 64, 0, Some(100));
        assert_eq!(
            state.update(now + Duration::from_secs(1), 200, 64, 0, Some(99)),
            "unknown"
        );
        assert_eq!(
            state.update(now + Duration::from_secs(2), 200, 64, 0, None),
            "unknown"
        );
    }
    #[test]
    fn failed_read_after_supported_psi_marks_observation_unknown() {
        let dir = tempfile::tempdir().unwrap();
        for (name, value) in [
            ("memory.max", "1000"),
            ("memory.current", "0"),
            ("memory.events", "oom_kill 0"),
            ("memory.pressure", "full avg10=0 total=0"),
        ] {
            std::fs::write(dir.path().join(name), value).unwrap();
        }
        let observer = MemoryObserver::new(super::tests::settings(dir.path()));
        let registration = json!({"instance_id":"w","resource_capacity":{"memory_bytes":1000}});
        assert_eq!(observer.observation(&registration, &[])["state"], "hold");
        std::fs::remove_file(dir.path().join("memory.pressure")).unwrap();
        assert_eq!(observer.observation(&registration, &[])["state"], "unknown");
    }
}
