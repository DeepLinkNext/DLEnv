//! Immutable image preparation shared by prewarming and attempt creation.
use crate::ControlError;
use crate::Result;
use crate::backends::Engine;
use crate::process::run;
use serde::Deserialize;
use serde_json::Value;
use serde_json::json;
use std::collections::HashMap;
use std::sync::Arc;
use std::sync::Mutex;
use std::sync::OnceLock;
use std::sync::Weak;

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreparedImage {
    pub backend_id: String,
    pub image: String,
    pub registry_image: Option<String>,
}
type Locks = Mutex<HashMap<String, Weak<Mutex<()>>>>;
static LOCKS: OnceLock<Locks> = OnceLock::new();

fn validate(image: &str) -> Result<()> {
    let Some((name, hash)) = image.rsplit_once("@sha256:") else {
        return Err(ControlError::new("UNPINNED_IMAGE"));
    };
    if name.is_empty()
        || name.starts_with('-')
        || name.bytes().any(|b| b.is_ascii_whitespace())
        || hash.len() != 64
        || !hash
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(ControlError::new("INVALID_IMAGE_DIGEST"));
    }
    Ok(())
}
/// Validate an immutable source/Registry mapping without engine I/O. Startup
/// readiness and attempt preparation share this exact validation.
pub fn execution_image<'a>(image: &'a str, registry_image: Option<&'a str>) -> Result<&'a str> {
    validate(image)?;
    let target = registry_image.unwrap_or(image);
    validate(target)?;
    if target.rsplit_once('@').map(|v| v.1) != image.rsplit_once('@').map(|v| v.1) {
        return Err(ControlError::new("IMAGE_REGISTRY_DIGEST_MISMATCH"));
    }
    Ok(target)
}

/// Identity of the engine endpoint and host platform owning cached images.
pub fn store_identity(engine: &Engine) -> Result<String> {
    let command = engine.command()?;
    Ok(format!(
        "{:?}/{:?}/{}",
        command.get_program(),
        command.get_args().collect::<Vec<_>>(),
        std::env::consts::ARCH
    ))
}

/// Query the configured engine's local image store, rather than assuming /var/lib/docker.
pub fn store_directory(engine: &Engine, timeout_ms: u64) -> Result<std::path::PathBuf> {
    let format = match engine {
        Engine::Docker { .. } => "{{.DockerRootDir}}",
        Engine::Podman { .. } => "{{.Store.GraphRoot}}",
        _ => return Err(ControlError::new("IMAGE_BACKEND_REQUIRED")),
    };
    let output = run(
        engine.command()?.args(["info", "--format", format]),
        timeout_ms,
        4096,
    )?;
    let path = std::path::PathBuf::from(String::from_utf8_lossy(&output.stdout).trim());
    if output.exit_code != 0 || !path.is_absolute() || !path.is_dir() {
        return Err(ControlError::new("STORAGE_CAPACITY_UNAVAILABLE"));
    }
    Ok(path)
}

pub fn prepare(
    engine: &Engine,
    image: &str,
    registry_image: Option<&str>,
    remaining: impl Fn() -> Result<u64>,
) -> Result<String> {
    prepare_managed(engine, image, registry_image, remaining, || Ok(()))
}

/// Record ownership only after the engine proves this immutable image absent.
pub fn prepare_managed(
    engine: &Engine,
    image: &str,
    registry_image: Option<&str>,
    remaining: impl Fn() -> Result<u64>,
    before_pull: impl Fn() -> Result<()>,
) -> Result<String> {
    let executable_image = execution_image(image, registry_image)?;
    let key = format!("{}/{image}", store_identity(engine)?);
    let lock = {
        let mut map = LOCKS
            .get_or_init(Default::default)
            .lock()
            .map_err(|_| ControlError::new("IMAGE_LOCK_POISONED"))?;
        map.retain(|_, value| value.strong_count() > 0);
        let lock = map
            .get(&key)
            .and_then(Weak::upgrade)
            .unwrap_or_else(|| Arc::new(Mutex::new(())));
        map.insert(key, Arc::downgrade(&lock));
        lock
    };
    let _guard = loop {
        match lock.try_lock() {
            Ok(guard) => break guard,
            Err(std::sync::TryLockError::WouldBlock) => {
                let ms = remaining()?.min(20);
                std::thread::sleep(std::time::Duration::from_millis(ms));
            }
            Err(_) => return Err(ControlError::new("IMAGE_LOCK_POISONED")),
        }
    };
    let execute = |command: &mut std::process::Command| {
        crate::process::run_checked(command, remaining()?, 1024 * 1024, || {
            remaining().map(|_| ())
        })
    };
    let inspect = || {
        execute(engine.command()?.args([
            "image",
            "inspect",
            "--format",
            "{{.Os}}/{{.Architecture}}",
            executable_image,
        ]))
    };
    let mut platform = inspect()?;
    if platform.exit_code != 0 {
        // An unreachable engine is not an absent image. Never change source on failure.
        if execute(engine.command()?.arg("info"))?.exit_code != 0 {
            return Err(ControlError::new("IMAGE_INSPECTION_FAILED"));
        }
        before_pull()?;
        let output =
            execute(
                engine
                    .command()?
                    .args(["image", "pull", "--quiet", executable_image]),
            )?;
        if output.exit_code != 0 {
            return Err(ControlError::new("IMAGE_PREPARATION_FAILED"));
        }
        platform = inspect()?;
        if platform.exit_code != 0 {
            return Err(ControlError::new("IMAGE_PREPARATION_FAILED"));
        }
    }
    crate::backends::validate_image_platform(&platform.stdout, std::env::consts::ARCH)?;
    Ok(executable_image.to_owned())
}
/// Remove only the exact registered object, without force or global pruning.
pub fn remove(
    engine: &Engine,
    image: &str,
    registry_image: Option<&str>,
    timeout_ms: u64,
) -> Result<()> {
    let target = execution_image(image, registry_image)?;
    if run(
        engine.command()?.args(["image", "inspect", target]),
        timeout_ms,
        1024 * 1024,
    )?
    .exit_code
        != 0
    {
        if run(engine.command()?.arg("info"), timeout_ms, 1024 * 1024)?.exit_code != 0 {
            return Err(ControlError::new("IMAGE_INSPECTION_FAILED"));
        }
        // Same absence semantics as preparation; already removed is success.
        return Ok(());
    }
    let output = run(
        engine.command()?.args(["image", "rm", target]),
        timeout_ms,
        1024 * 1024,
    )?;
    if output.exit_code != 0 {
        return Err(ControlError::new("IMAGE_RECLAMATION_DEFERRED"));
    }
    Ok(())
}

pub fn ready(engine: &Engine, backend_id: &str) -> Result<Vec<Value>> {
    let output = run(
        engine.command()?.args([
            "image",
            "ls",
            "--digests",
            "--no-trunc",
            "--format",
            "{{.Repository}}@{{.Digest}}",
        ]),
        1000,
        1024 * 1024,
    )?;
    if output.exit_code != 0 {
        return Err(ControlError::new("IMAGE_INSPECTION_FAILED"));
    }
    let mut images = std::collections::BTreeSet::new();
    for line in String::from_utf8_lossy(&output.stdout).lines() {
        if validate(line).is_ok() {
            images.insert(line.to_owned());
        }
    }
    Ok(images
        .into_iter()
        .take(256)
        .map(|image| json!({"backend_id":backend_id,"image":image}))
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    fn engine(root: &std::path::Path) -> Engine {
        let script = root.join("engine");
        let source = format!(
            r#"#!/bin/sh
case "$2" in
inspect) test -f '{root}/ready' || exit 1; echo linux/amd64 ;;
pull) echo pull >> '{root}/calls'; touch '{root}/ready' ;;
ls) echo repo/image@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;
esac
"#,
            root = root.display()
        );
        std::fs::write(&script, source).unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        Engine::Podman {
            executable: script,
            isolation: crate::backends::HostIsolation {
                bubblewrap: root.join("unused"),
                cgroup_parent: root.to_owned(),
            },
        }
    }
    #[test]
    fn registry_pull_is_lazy_pinned_and_recovers_after_eviction() {
        let root = tempfile::tempdir().unwrap();
        let engine = engine(root.path());
        let image = format!("origin/image@sha256:{}", "a".repeat(64));
        let target = image.replace("origin/image", "registry/uenv/image");
        assert_eq!(
            prepare(&engine, &image, Some(&target), || Ok(1000)).unwrap(),
            target
        );
        prepare(&engine, &image, Some(&target), || Ok(1000)).unwrap();
        verify(&engine, &image, Some(&target), 1000).unwrap();
        assert_eq!(
            std::fs::read_to_string(root.path().join("calls")).unwrap(),
            "pull\n"
        );
        std::fs::remove_file(root.path().join("ready")).unwrap();
        assert!(verify(&engine, &image, Some(&target), 1000).is_err());
        prepare(&engine, &image, Some(&target), || Ok(1000)).unwrap();
        assert_eq!(
            std::fs::read_to_string(root.path().join("calls")).unwrap(),
            "pull\npull\n"
        );
        assert!(
            prepare(
                &engine,
                &image,
                Some(&target.replace(&"a".repeat(64), &"b".repeat(64))),
                || Ok(1000)
            )
            .is_err()
        );
        assert!(prepare(&engine, &image, Some("registry/image:latest"), || Ok(1000)).is_err());
    }
    #[test]
    fn unavailable_engine_does_not_pull() {
        let root = tempfile::tempdir().unwrap();
        let engine = engine(root.path());
        std::fs::write(root.path().join("engine"), "#!/bin/sh\nexit 1\n").unwrap();
        assert_eq!(
            prepare(
                &engine,
                &format!("image@sha256:{}", "a".repeat(64)),
                None,
                || Ok(1000)
            )
            .unwrap_err()
            .code,
            "IMAGE_INSPECTION_FAILED"
        );
    }

    #[test]
    fn cancellation_stops_inflight_engine_without_waiting_for_timeout() {
        let temp = tempfile::tempdir().unwrap();
        let script = temp.path().join("engine");
        std::fs::write(&script, "#!/bin/sh\nsleep 10\n").unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o700)).unwrap();
        let engine = Engine::Podman {
            executable: script,
            isolation: crate::backends::HostIsolation {
                bubblewrap: temp.path().join("unused"),
                cgroup_parent: temp.path().to_owned(),
            },
        };
        let start = std::time::Instant::now();
        let result = prepare(
            &engine,
            "repo/image@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            None,
            || {
                if start.elapsed().as_millis() > 50 {
                    Err(ControlError::new("CANCELLED"))
                } else {
                    Ok(10000)
                }
            },
        );
        assert_eq!(result.unwrap_err().code, "CANCELLED");
        assert!(start.elapsed() < std::time::Duration::from_secs(2));
    }
}

/// Verify the exact immutable image and platform without fetching or truncating inventory.
pub fn verify(
    engine: &Engine,
    image: &str,
    registry_image: Option<&str>,
    timeout_ms: u64,
) -> Result<()> {
    let image = execution_image(image, registry_image)?;
    let output = run(
        engine.command()?.args([
            "image",
            "inspect",
            "--format",
            "{{.Os}}/{{.Architecture}}",
            image,
        ]),
        timeout_ms,
        1024 * 1024,
    )?;
    if output.exit_code != 0 {
        return Err(ControlError::new("IMAGE_NOT_PREPARED"));
    }
    crate::backends::validate_image_platform(&output.stdout, std::env::consts::ARCH)
}
