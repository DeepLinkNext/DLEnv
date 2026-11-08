//! Durable ownership of short-lived platform/component probes. Probes have no
//! episode ledger; their resources still use LinuxBackend's normal close path.
use super::*;
use serde::{Deserialize, Serialize};
use std::os::unix::fs::OpenOptionsExt;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Creator {
    boot_id: String,
    pid: u32,
    start_ticks: u64,
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum ProbeDriver {
    Process {
        profile_id: String,
        bubblewrap: PathBuf,
        cgroup_parent: PathBuf,
    },
    Docker {
        executable: PathBuf,
        socket: PathBuf,
        bubblewrap: PathBuf,
        cgroup_parent: PathBuf,
    },
    Podman {
        executable: PathBuf,
        bubblewrap: PathBuf,
        cgroup_parent: PathBuf,
    },
}
impl ProbeDriver {
    fn cgroup_parent(&self) -> &Path {
        match self {
            Self::Process { cgroup_parent, .. }
            | Self::Docker { cgroup_parent, .. }
            | Self::Podman { cgroup_parent, .. } => cgroup_parent,
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ProbeOwner {
    version: u32,
    session_parent: PathBuf,
    session_id: String,
    creator: Creator,
    sequence: u64,
    driver: ProbeDriver,
    // Execution material, not a cleanup authority. Prepared roots may disappear.
    rootfs: Option<PathBuf>,
}

fn boot_id() -> Result<String> {
    let id = fs::read_to_string("/proc/sys/kernel/random/boot_id").map_err(io_error)?;
    let id = id.trim().replace('-', "");
    if id.len() != 32 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(ControlError::new("PROBE_PROCESS_IDENTITY_UNAVAILABLE"));
    }
    Ok(id)
}

fn process_identity(pid: u32) -> Result<Option<(u64, bool)>> {
    let stat = match fs::read_to_string(format!("/proc/{pid}/stat")) {
        Ok(stat) => stat,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(ControlError::new("PROBE_PROCESS_IDENTITY_UNAVAILABLE")),
    };
    let invalid = || ControlError::new("PROBE_PROCESS_IDENTITY_UNAVAILABLE");
    let (_, fields) = stat.rsplit_once(") ").ok_or_else(invalid)?;
    let fields: Vec<_> = fields.split_whitespace().collect();
    let ticks = fields
        .get(19)
        .ok_or_else(invalid)?
        .parse()
        .map_err(|_| invalid())?;
    Ok(Some((ticks, !matches!(fields.first(), Some(&"Z" | &"X")))))
}

impl Creator {
    fn current() -> Result<Self> {
        let pid = std::process::id();
        let (start_ticks, _) = process_identity(pid)?
            .ok_or_else(|| ControlError::new("PROBE_PROCESS_IDENTITY_UNAVAILABLE"))?;
        Ok(Self {
            boot_id: boot_id()?,
            pid,
            start_ticks,
        })
    }

    fn live(&self) -> Result<bool> {
        if self.boot_id != boot_id()? {
            return Ok(false);
        }
        Ok(process_identity(self.pid)?
            .is_some_and(|(ticks, live)| live && ticks == self.start_ticks))
    }

    fn session_name(&self, sequence: u64) -> String {
        format!(
            "uenv-probe-{}-{}-{}-{sequence}",
            self.boot_id, self.pid, self.start_ticks
        )
    }

    fn from_session_name(name: &str) -> Option<(Self, u64)> {
        let mut fields = name.strip_prefix("uenv-probe-")?.split('-');
        let boot_id = fields.next()?.to_owned();
        if boot_id.len() != 32 || !boot_id.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        let creator = Self {
            boot_id,
            pid: fields.next()?.parse().ok()?,
            start_ticks: fields.next()?.parse().ok()?,
        };
        let sequence = fields.next()?.parse().ok()?;
        (fields.next().is_none() && creator.pid > 0 && creator.session_name(sequence) == name)
            .then_some((creator, sequence))
    }
}

fn driver(engine: &Engine) -> Result<(ProbeDriver, Option<PathBuf>)> {
    let cgroup_parent = LinuxBackend::host_isolation(engine)
        .1
        .canonicalize()
        .map_err(io_error)?;
    Ok(match engine {
        Engine::Process {
            profile_id,
            bubblewrap,
            rootfs,
            ..
        } => (
            ProbeDriver::Process {
                profile_id: profile_id.clone(),
                bubblewrap: bubblewrap.clone(),
                cgroup_parent,
            },
            Some(rootfs.clone()),
        ),
        Engine::Docker {
            executable,
            socket,
            isolation,
        } => (
            ProbeDriver::Docker {
                executable: executable.clone(),
                socket: socket.clone(),
                bubblewrap: isolation.bubblewrap.clone(),
                cgroup_parent,
            },
            None,
        ),
        Engine::Podman {
            executable,
            isolation,
        } => (
            ProbeDriver::Podman {
                executable: executable.clone(),
                bubblewrap: isolation.bubblewrap.clone(),
                cgroup_parent,
            },
            None,
        ),
    })
}

fn registry_lock(parent: &Path) -> Result<fs::File> {
    let mut name = parent
        .file_name()
        .ok_or_else(|| ControlError::new("RESOURCE_OWNER_INVALID"))?
        .to_os_string();
    name.push(".probe.lock");
    // Kept beside sessions, not inside: an idle session directory stays empty.
    // Never unlink a lock inode while another process may still hold it.
    let file = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(parent.with_file_name(name))
        .map_err(io_error)?;
    let metadata = file.metadata().map_err(io_error)?;
    if !metadata.is_file()
        || metadata.nlink() != 1
        || metadata.permissions().mode() & 0o077 != 0
        || metadata.uid() != fs::metadata(parent).map_err(io_error)?.uid()
    {
        return Err(ControlError::new("RESOURCE_OWNER_INVALID"));
    }
    file.lock().map_err(io_error)?;
    Ok(file)
}

fn validate_directory(root: &Path, parent: &Path) -> Result<()> {
    let metadata = fs::symlink_metadata(root).map_err(io_error)?;
    if !metadata.is_dir()
        || metadata.permissions().mode() & 0o077 != 0
        || metadata.uid() != fs::metadata(parent).map_err(io_error)?.uid()
    {
        return Err(ControlError::new("RESOURCE_OWNER_INVALID"));
    }
    Ok(())
}

fn legacy_probe_name(name: &str) -> bool {
    let Some(rest) = name.strip_prefix("uenv-") else {
        return false;
    };
    let Some((pid, sequence)) = rest.split_once('-') else {
        return false;
    };
    !pid.is_empty()
        && !sequence.is_empty()
        && pid.bytes().all(|b| b.is_ascii_digit())
        && sequence.bytes().all(|b| b.is_ascii_digit())
}

impl LinuxBackend {
    /// Persist probe ownership before opening any process, cgroup or mount.
    pub fn for_probe(engine: Engine, parent: &Path) -> Result<Self> {
        let parent = parent.canonicalize().map_err(io_error)?;
        let _lock = registry_lock(&parent)?;
        let creator = Creator::current()?;
        let sequence = SESSION_COUNTER.fetch_add(1, Ordering::Relaxed);
        let session_id = creator.session_name(sequence);
        let (driver, rootfs) = driver(&engine)?;
        let owner = ProbeOwner {
            version: 1,
            session_parent: parent.clone(),
            session_id: session_id.clone(),
            creator,
            sequence,
            driver,
            rootfs,
        };
        let owner =
            serde_json::to_value(owner).map_err(|_| ControlError::new("RESOURCE_OWNER_INVALID"))?;
        Self::owned_session(engine, &parent, session_id, &owner, false)
    }

    /// Reclaim abandoned probes in this configured session/control boundary.
    /// Live creators are skipped, including concurrent component preparations.
    pub fn recover_probes(engines: Vec<Engine>, parent: &Path) -> Result<()> {
        // Remote-instance-only Workers need not provision local sessions. A
        // missing parent contains no ownership records; later local creation
        // still validates its configured directory through for_probe.
        match fs::symlink_metadata(parent) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(io_error(error)),
            Ok(_) => {}
        }
        let parent = parent.canonicalize().map_err(io_error)?;
        let _lock = registry_lock(&parent)?;
        let engines = engines
            .into_iter()
            .map(|engine| driver(&engine).map(|(driver, _)| (engine, driver)))
            .collect::<Result<Vec<_>>>()?;
        for entry in fs::read_dir(&parent).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            let name = entry.file_name().to_string_lossy().into_owned();
            let root = entry.path();
            if legacy_probe_name(&name) {
                // Old constructors did not persist creator identity. Never infer
                // ownership from a PID alone or adopt these resources by prefix.
                return Err(ControlError::new("PROBE_LEGACY_OWNER_MISSING")
                    .with_diagnostic(json!({"session_directory":root})));
            }
            if !name.starts_with("uenv-probe-") {
                continue;
            }
            let result = (|| {
                let (creator, sequence) = Creator::from_session_name(&name)
                    .ok_or_else(|| ControlError::new("RESOURCE_OWNER_INVALID"))?;
                // Check before reading files: a live probe may concurrently close.
                if creator.live()? {
                    return Ok(());
                }
                validate_directory(&root, &parent)?;
                let marker = root.join("owner.json");
                if !marker.try_exists().map_err(io_error)? {
                    // Registry locking rules out a live mkdir/write interval.
                    // Without an owner only an interrupted pre-resource write is safe.
                    if engines
                        .iter()
                        .any(|(_, d)| d.cgroup_parent().join(&name).exists())
                        || !mounts_below(&root)?.is_empty()
                    {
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
                let metadata = fs::symlink_metadata(&marker).map_err(io_error)?;
                if !metadata.is_file()
                    || metadata.uid() != fs::metadata(&parent).map_err(io_error)?.uid()
                    || metadata.permissions().mode() & 0o077 != 0
                {
                    return Err(ControlError::new("RESOURCE_OWNER_INVALID"));
                }
                let owner: ProbeOwner =
                    serde_json::from_slice(&fs::read(&marker).map_err(io_error)?)
                        .map_err(|_| ControlError::new("RESOURCE_OWNER_INVALID"))?;
                if owner.version != 1
                    || owner.session_parent != parent
                    || owner.session_id != name
                    || owner.creator != creator
                    || owner.sequence != sequence
                {
                    return Err(ControlError::new("RESOURCE_OWNER_MISMATCH"));
                }
                let (engine, driver) = engines
                    .iter()
                    .find(|(_, d)| *d == owner.driver)
                    .ok_or_else(|| ControlError::new("RESOURCE_OWNER_MISMATCH"))?;
                Self::recover_owned_session(
                    engine.clone(),
                    root.clone(),
                    name.clone(),
                    driver.cgroup_parent().join(&name),
                )
            })();
            result.map_err(|error| error.with_diagnostic(json!({"session_directory":root})))?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> (tempfile::TempDir, PathBuf, Engine) {
        let temp = tempfile::tempdir().unwrap();
        let sessions = temp.path().join("sessions");
        let groups = temp.path().join("groups");
        fs::create_dir(&sessions).unwrap();
        fs::create_dir(&groups).unwrap();
        let engine = Engine::Process {
            profile_id: "tutorial".into(),
            rootfs: temp.path().join("rootfs"),
            bubblewrap: "/unused/bwrap".into(),
            cgroup_parent: groups,
        };
        (temp, sessions, engine)
    }

    fn orphan(backend: LinuxBackend) -> PathBuf {
        let old_root = backend.root.clone();
        let mut owner: ProbeOwner =
            serde_json::from_slice(&fs::read(old_root.join("owner.json")).unwrap()).unwrap();
        // Same PID with a different starttime represents PID reuse, not death
        // inferred merely because a PID differs from the recovering process.
        owner.creator.start_ticks = 0;
        owner.session_id = owner.creator.session_name(owner.sequence);
        let root = owner.session_parent.join(&owner.session_id);
        fs::write(
            old_root.join("owner.json"),
            serde_json::to_vec(&owner).unwrap(),
        )
        .unwrap();
        fs::rename(&old_root, &root).unwrap();
        std::mem::forget(backend);
        root
    }

    #[test]
    fn live_concurrent_probes_are_not_reclaimed_and_close_leaves_sessions_empty() {
        let (_temp, sessions, engine) = fixture();
        std::thread::scope(|scope| {
            for _ in 0..8 {
                let sessions = &sessions;
                let engine = &engine;
                scope.spawn(move || {
                    let mut backend = LinuxBackend::for_probe(engine.clone(), sessions).unwrap();
                    LinuxBackend::recover_probes(vec![engine.clone()], sessions).unwrap();
                    assert!(backend.root.join("owner.json").is_file());
                    backend.close().unwrap();
                });
            }
        });
        assert_eq!(fs::read_dir(&sessions).unwrap().count(), 0);
        assert!(sessions.with_file_name("sessions.probe.lock").is_file());
    }

    #[test]
    fn pid_reuse_and_missing_execution_root_do_not_prevent_owned_cleanup() {
        let (_temp, sessions, engine) = fixture();
        let root = orphan(LinuxBackend::new(engine.clone(), &sessions).unwrap());
        let mut changed = engine;
        if let Engine::Process { rootfs, .. } = &mut changed {
            *rootfs = "/removed/other-root".into();
        }
        LinuxBackend::recover_probes(vec![changed], &sessions).unwrap();
        assert!(!root.exists());
    }

    #[test]
    fn mismatched_driver_or_parent_preserves_owner() {
        let (_temp, sessions, engine) = fixture();
        let root = orphan(LinuxBackend::for_probe(engine.clone(), &sessions).unwrap());
        let mut changed = engine.clone();
        if let Engine::Process { bubblewrap, .. } = &mut changed {
            *bubblewrap = "/other/bwrap".into();
        }
        assert_eq!(
            LinuxBackend::recover_probes(vec![changed], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISMATCH"
        );
        let marker = root.join("owner.json");
        let original = fs::read(&marker).unwrap();
        let mut owner: Value = serde_json::from_slice(&original).unwrap();
        owner["session_parent"] = json!("/other/sessions");
        fs::write(&marker, owner.to_string()).unwrap();
        assert_eq!(
            LinuxBackend::recover_probes(vec![engine.clone()], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISMATCH"
        );
        fs::write(&marker, original).unwrap();
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
    }

    #[test]
    fn old_boot_creator_is_reclaimed_even_if_pid_and_ticks_match() {
        let (_temp, sessions, engine) = fixture();
        let backend = LinuxBackend::for_probe(engine.clone(), &sessions).unwrap();
        let old_root = backend.root.clone();
        let mut owner: ProbeOwner =
            serde_json::from_slice(&fs::read(old_root.join("owner.json")).unwrap()).unwrap();
        owner.creator.boot_id = "0".repeat(32);
        owner.session_id = owner.creator.session_name(owner.sequence);
        let root = sessions.join(&owner.session_id);
        fs::write(
            old_root.join("owner.json"),
            serde_json::to_vec(&owner).unwrap(),
        )
        .unwrap();
        fs::rename(&old_root, &root).unwrap();
        std::mem::forget(backend);
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
        assert!(!root.exists());
    }

    #[test]
    fn legacy_ownerless_probe_is_diagnosed_without_deletion() {
        let (_temp, sessions, engine) = fixture();
        let root = sessions.join("uenv-123-1");
        fs::create_dir(&root).unwrap();
        let error = LinuxBackend::recover_probes(vec![engine], &sessions).unwrap_err();
        assert_eq!(error.code, "PROBE_LEGACY_OWNER_MISSING");
        assert_eq!(
            error.diagnostic_ref.unwrap()["session_directory"],
            json!(root)
        );
        assert!(root.is_dir());
    }

    #[test]
    fn symlink_owner_and_directory_are_not_adopted() {
        let (temp, sessions, engine) = fixture();
        let root = orphan(LinuxBackend::for_probe(engine.clone(), &sessions).unwrap());
        let marker = root.join("owner.json");
        let outside = temp.path().join("owner.json");
        fs::rename(&marker, &outside).unwrap();
        std::os::unix::fs::symlink(&outside, &marker).unwrap();
        assert_eq!(
            LinuxBackend::recover_probes(vec![engine.clone()], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_INVALID"
        );
        fs::remove_file(&marker).unwrap();
        fs::rename(&outside, &marker).unwrap();
        let moved = temp.path().join("moved");
        fs::rename(&root, &moved).unwrap();
        std::os::unix::fs::symlink(&moved, &root).unwrap();
        assert_eq!(
            LinuxBackend::recover_probes(vec![engine.clone()], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_INVALID"
        );
        assert!(moved.join("owner.json").is_file());
        fs::remove_file(&root).unwrap();
        fs::rename(&moved, &root).unwrap();
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
    }

    #[test]
    fn cleanup_failure_retains_exact_owner_for_retry() {
        let (_temp, sessions, engine) = fixture();
        let root = orphan(LinuxBackend::for_probe(engine.clone(), &sessions).unwrap());
        let group = LinuxBackend::host_isolation(&engine)
            .1
            .join(root.file_name().unwrap());
        fs::create_dir(&group).unwrap();
        // A regular file emulates a cgroup that cannot yet be removed.
        fs::write(group.join("not-removable"), "").unwrap();
        let original = fs::read(root.join("owner.json")).unwrap();
        assert!(LinuxBackend::recover_probes(vec![engine.clone()], &sessions).is_err());
        assert_eq!(fs::read(root.join("owner.json")).unwrap(), original);
        assert!(group.is_dir());
        fs::remove_file(group.join("not-removable")).unwrap();
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
        assert!(!root.exists());
        assert!(!group.exists());
    }

    #[test]
    fn interrupted_owner_write_is_only_removed_before_any_resources() {
        let (_temp, sessions, engine) = fixture();
        let root = orphan(LinuxBackend::for_probe(engine.clone(), &sessions).unwrap());
        fs::remove_file(root.join("owner.json")).unwrap();
        fs::write(root.join("unexpected"), "keep").unwrap();
        assert_eq!(
            LinuxBackend::recover_probes(vec![engine.clone()], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISSING"
        );
        assert!(root.join("unexpected").exists());
        fs::remove_file(root.join("unexpected")).unwrap();
        let group = LinuxBackend::host_isolation(&engine)
            .1
            .join(root.file_name().unwrap());
        fs::create_dir(&group).unwrap();
        assert_eq!(
            LinuxBackend::recover_probes(vec![engine.clone()], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISSING"
        );
        fs::remove_dir(group).unwrap();
        fs::write(root.join(".pending-owner"), "partial").unwrap();
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
        assert!(!root.exists());
    }

    #[test]
    fn private_directory_created_before_owner_can_be_reclaimed() {
        let (_temp, sessions, engine) = fixture();
        let mut creator = Creator::current().unwrap();
        creator.start_ticks = 0;
        let root = sessions.join(creator.session_name(0));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        assert_eq!(
            fs::metadata(&root).unwrap().permissions().mode() & 0o777,
            0o700
        );
        LinuxBackend::recover_probes(vec![engine], &sessions).unwrap();
        assert!(!root.exists());
    }

    #[test]
    fn absent_session_directory_is_optional_but_unknown_owners_are_not() {
        let (temp, sessions, engine) = fixture();
        let absent = temp.path().join("remote-worker-no-local-sessions");
        LinuxBackend::recover_probes(vec![], &absent).unwrap();
        assert!(!absent.exists());
        let root = orphan(LinuxBackend::for_probe(engine, &sessions).unwrap());
        assert_eq!(
            LinuxBackend::recover_probes(vec![], &sessions)
                .unwrap_err()
                .code,
            "RESOURCE_OWNER_MISMATCH"
        );
        assert!(root.join("owner.json").is_file());
    }
}
