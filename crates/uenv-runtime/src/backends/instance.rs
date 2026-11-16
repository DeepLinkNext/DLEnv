//! Interactive containers share the attempt owner, cgroup, workspace and
//! cleanup implementation with role containers. Only the launch contract differs.
use super::*;

/// Docker create tail for interactive instances: tini (`--init`) as PID 1 reaps
/// orphans from `detach`/`exec`; `sleep infinity` remains the keep-alive child.
fn instance_image_command(image: &str) -> [&str; 4] {
    ["--init", image, "sleep", "infinity"]
}

/// Network attached to interactive instances. Isolated sessions use `none`;
/// outbound sessions use the configured user network, defaulting to `bridge`.
fn instance_docker_network<'a>(internet_access: bool, internet_network: &'a str) -> &'a str {
    if !internet_access {
        return "none";
    }
    let network = internet_network.trim();
    if network.is_empty() {
        "bridge"
    } else {
        network
    }
}

impl LinuxBackend {
    pub fn instance_name(parent: &Path, plan: &Value) -> Result<String> {
        let parent = parent.canonicalize().map_err(io_error)?;
        Ok(format!("{}-instance", Self::attempt_name(plan, &parent)?))
    }

    pub fn open_instance(
        &mut self,
        resources: &Value,
        image: &str,
        internet_access: bool,
        // Docker network when outbound; empty falls back to "bridge".
        internet_network: &str,
        timeout_ms: u64,
        check: impl Fn() -> Result<()>,
    ) -> Result<()> {
        check()?;
        if !matches!(self.engine, Engine::Docker { .. }) || self.resources.is_some() {
            return Err(ControlError::new("LOCAL_INSTANCE_BACKEND_INVALID"));
        }
        let started = Instant::now();
        let remaining = || {
            check()?;
            timeout_ms
                .checked_sub(started.elapsed().as_millis() as u64)
                .filter(|value| *value > 0)
                .ok_or_else(|| ControlError::new("LOCAL_INSTANCE_READY_TIMEOUT"))
        };
        let cpu = resources["cpu_cores"]
            .as_f64()
            .filter(|v| v.is_finite() && *v >= 0.01 && *v <= 1024.0)
            .ok_or_else(|| ControlError::new("INVALID_CPU_LIMIT"))?;
        for field in ["memory_bytes", "process_limit", "disk_bytes"] {
            if u64_field(resources, field)? == 0 {
                return Err(ControlError::new("INVALID_RESOURCE_LIMIT"));
            }
        }
        self.engine.validate_container_runtime(remaining()?)?;
        self.create_resource_group(resources, cpu)?;
        self.mount_workspace(
            "workspace",
            u64_field(resources, "disk_bytes")?,
            remaining()?,
        )?;
        self.resources = Some(resources.clone());
        self.internet_access = internet_access;
        let network = instance_docker_network(internet_access, internet_network);
        let name = format!("{}-instance", self.session_id);
        let parent = self
            .cgroup
            .as_ref()
            .unwrap()
            .strip_prefix("/sys/fs/cgroup")
            .map_err(|_| ControlError::new("CGROUP_PATH_UNSUPPORTED"))?;
        let mut command = self.engine_command()?;
        // Interactive images retain their declared user, writable rootfs and
        // working directory. disk_bytes bounds /workspace, as in Resources.
        command
            .args(["create", "--name", &name, "--label"])
            .arg(format!("uenv.session_digest={}", self.container_owner()?))
            .args([
                "--pull",
                "never",
                "--network",
                network,
                "--cgroupns",
                "private",
                "--log-driver",
                "none",
                "--cgroup-parent",
            ])
            .arg(format!("/{}", parent.display()))
            .arg("--cpus")
            .arg(resources["cpu_cores"].to_string())
            .arg("--memory")
            .arg(resources["memory_bytes"].to_string())
            .arg("--memory-swap")
            .arg(resources["memory_bytes"].to_string())
            .arg("--pids-limit")
            .arg(resources["process_limit"].to_string())
            .arg("--mount")
            .arg(format!(
                "type=bind,src={},dst=/workspace",
                self.root.join("workspace").display()
            ))
            .args(instance_image_command(image));
        check()?;
        self.create_container_checked(&name, &mut command, remaining()?, &check)?;
        check()?;
        let output = crate::process::run_checked(
            self.engine_command()?.args(["start", &name]),
            remaining()?,
            OUTPUT_LIMIT,
            &check,
        )?;
        if output.exit_code != 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_START_FAILED"));
        }
        // This goes through the real container, not merely Docker's created flag.
        let probe = crate::process::run_checked(
            self.engine_command()?.args(["exec", &name, "/bin/true"]),
            remaining()?,
            OUTPUT_LIMIT,
            check,
        )?;
        if probe.exit_code != 0 {
            return Err(ControlError::new("LOCAL_INSTANCE_READY_FAILED"));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn backend(root: &Path) -> LinuxBackend {
        let executable = root.join("docker");
        fs::write(&executable, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
        LinuxBackend::for_attempt(
            Engine::Docker {
                executable,
                socket: root.join("docker.sock"),
                isolation: HostIsolation {
                    bubblewrap: root.join("bwrap"),
                    cgroup_parent: root.to_owned(),
                },
            },
            root,
            &json!({"plan_digest":"sha256:instance","episode_id":"instance","attempt_id":1}),
        )
        .unwrap()
    }

    #[test]
    fn instance_image_command_puts_init_before_sleep_infinity() {
        assert_eq!(
            instance_image_command("ubuntu:22.04"),
            ["--init", "ubuntu:22.04", "sleep", "infinity"]
        );
    }

    #[test]
    fn instance_docker_network_uses_configured_name_only_when_outbound() {
        assert_eq!(instance_docker_network(false, "uenv-internet"), "none");
        assert_eq!(instance_docker_network(false, ""), "none");
        assert_eq!(instance_docker_network(true, ""), "bridge");
        assert_eq!(instance_docker_network(true, "  "), "bridge");
        assert_eq!(
            instance_docker_network(true, "uenv-internet"),
            "uenv-internet"
        );
    }

    #[test]
    fn interrupted_instance_create_is_reconciled_by_existing_owner_records() {
        let root = tempfile::tempdir().unwrap();
        let mut backend = backend(root.path());
        let name = format!("{}-instance", backend.session_id);
        let created = root.path().join("created");
        let id = "a".repeat(64);
        let owner = backend.container_owner().unwrap();
        fs::write(
            root.path().join("docker"),
            format!(
                r#"#!/bin/sh
case "$*" in
  *"container ls"*) test ! -f '{created}' || echo {id}; exit 0 ;;
  *"container inspect"*) printf '%s\n' '{{"uenv.session_digest":"{owner}"}}' ;;
  *"rm -f"*) rm -f '{created}' ;;
  *"create"*) touch '{created}'; sleep 10 ;;
  *) exit 91 ;;
esac
"#,
                created = created.display()
            ),
        )
        .unwrap();
        let error = backend
            .create_container(&name, backend.engine_command().unwrap().arg("create"), 40)
            .unwrap_err();
        assert_eq!(error.code, "PROCESS_TIMEOUT");
        assert!(backend.root.join(format!("create-{name}.pending")).exists());
        assert!(!backend.root.join(format!("create-{name}.ack")).exists());
        backend.close().unwrap();
        assert!(!created.exists());
        assert!(!backend.root.exists());
    }

    #[test]
    fn empty_listing_after_unknown_create_is_not_cleanup_evidence() {
        let root = tempfile::tempdir().unwrap();
        let backend = backend(root.path());
        let name = format!("{}-instance", backend.session_id);
        uenv_common::storage::write_immutable(
            &backend.root.join(format!("create-{name}.pending")),
            name.as_bytes(),
        )
        .unwrap();
        assert_eq!(
            backend.cleanup_container_record(&name).unwrap_err().code,
            "CONTAINER_CREATION_UNCONFIRMED"
        );
        assert!(backend.root.join("owner.json").exists());
    }
}
