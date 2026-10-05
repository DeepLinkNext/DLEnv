//! Immutable image preparation shared by prewarming and attempt creation.
use crate::ControlError;
use crate::Result;
use crate::backends::Engine;
use crate::process::run;
use serde::Deserialize;
use serde_json::Value;
use serde_json::json;
use sha2::Digest;
use sha2::Sha256;
use std::collections::HashMap;
use std::io::Read;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::Mutex;
use std::sync::OnceLock;
use std::sync::Weak;

#[derive(Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ImageArchive {
    pub path: PathBuf,
    pub digest: String,
    /// Published image config digest survives Docker/Podman archive round trips.
    pub image_id: Option<String>,
}
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreparedImage {
    pub backend_id: String,
    pub image: String,
    pub archive: Option<ImageArchive>,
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
fn execution_image<'a>(image: &'a str, archive: Option<&'a ImageArchive>) -> Result<&'a str> {
    validate(image)?;
    if let Some(id) = archive.and_then(|archive| archive.image_id.as_deref()) {
        let hash = id.strip_prefix("sha256:").ok_or_else(|| ControlError::new("INVALID_IMAGE_CONTENT_ID"))?;
        if hash.len() != 64 || !hash.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
            return Err(ControlError::new("INVALID_IMAGE_CONTENT_ID"));
        }
        return Ok(id);
    }
    Ok(image)
}

pub fn prepare(
    engine: &Engine,
    image: &str,
    archive: Option<&ImageArchive>,
    remaining: impl Fn() -> Result<u64>,
) -> Result<String> {
    prepare_with_archive_resolver(engine, image, archive, remaining, |_| Ok(()))
}

/// Worker supplies publication retrieval; Runtime keeps engine identity checks,
/// serialization, digest validation and import in the same preparation path.
/// The resolver is never called for an already installed immutable image.
pub fn prepare_with_archive_resolver(
    engine: &Engine,
    image: &str,
    archive: Option<&ImageArchive>,
    remaining: impl Fn() -> Result<u64>,
    resolve: impl FnOnce(&ImageArchive) -> Result<()>,
) -> Result<String> {
    let executable_image = execution_image(image, archive)?;
    let command = engine.command()?;
    let key = format!(
        "{:?}/{:?}/{image}",
        command.get_program(),
        command.get_args().collect::<Vec<_>>()
    );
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
        // An unreachable engine is not a missing image: do not fetch large
        // archives or fall back to a registry when the daemon is unavailable.
        if archive.is_some() && execute(engine.command()?.arg("info"))?.exit_code != 0 {
            return Err(ControlError::new("IMAGE_INSPECTION_FAILED"));
        }
        let output = if let Some(archive) = archive {
            resolve(archive)?;
            let mut file = std::fs::File::open(&archive.path)
                .map_err(|_| ControlError::new("IMAGE_ARCHIVE_UNREADABLE"))?;
            let mut hash = Sha256::new();
            let mut buffer = [0u8; 65536];
            loop {
                remaining()?;
                let size = file
                    .read(&mut buffer)
                    .map_err(|_| ControlError::new("IMAGE_ARCHIVE_UNREADABLE"))?;
                if size == 0 {
                    break;
                }
                hash.update(&buffer[..size]);
            }
            if format!("sha256:{:x}", hash.finalize()) != archive.digest {
                return Err(ControlError::new("IMAGE_ARCHIVE_DIGEST_MISMATCH"));
            }
            execute(
                engine
                    .command()?
                    .args(["image", "load", "--input"])
                    .arg(&archive.path),
            )?
        } else {
            execute(engine.command()?.args(["image", "pull", "--quiet", image]))?
        };
        if output.exit_code != 0 {
            return Err(ControlError::new("IMAGE_PREPARATION_FAILED"));
        }
        platform = inspect()?;
        if platform.exit_code != 0 {
            return Err(ControlError::new(if archive.is_some() {
                "IMAGE_ARCHIVE_IDENTITY_MISMATCH"
            } else {
                "IMAGE_PREPARATION_FAILED"
            }));
        }
    }
    crate::backends::validate_image_platform(&platform.stdout, std::env::consts::ARCH)?;
    Ok(executable_image.to_owned())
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
load) echo load >> '{root}/calls'; touch '{root}/ready' ;;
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
    fn offline_archive_and_normal_preparation_share_cache_and_verify_digest() {
        if std::env::consts::ARCH != "x86_64" {
            return;
        }
        let temp = tempfile::tempdir().unwrap();
        let engine = engine(temp.path());
        let path = temp.path().join("image.tar");
        std::fs::write(&path, b"archive contents").unwrap();
        let mut archive = ImageArchive {
            path,
            digest: "sha256:wrong".into(),
            image_id: None,
        };
        let image =
            "repo/image@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        assert_eq!(
            prepare(&engine, image, Some(&archive), || Ok(1000))
                .unwrap_err()
                .code,
            "IMAGE_ARCHIVE_DIGEST_MISMATCH"
        );
        assert!(!temp.path().join("calls").exists());
        archive.digest = format!("sha256:{:x}", Sha256::digest(b"archive contents"));
        prepare(&engine, image, Some(&archive), || Ok(1000)).unwrap();
        prepare(&engine, image, None, || Ok(1000)).unwrap();
        assert_eq!(
            std::fs::read_to_string(temp.path().join("calls")).unwrap(),
            "load\n"
        );
        assert_eq!(
            ready(&engine, "backends/podman").unwrap()[0]["image"],
            image
        );
    }
    #[test]
    fn archive_content_id_is_used_and_verified_after_import() {
        let root = tempfile::tempdir().unwrap();
        let engine = engine(root.path());
        let id = format!("sha256:{}", "b".repeat(64));
        let script = root.path().join("engine");
        std::fs::write(&script, format!(r#"#!/bin/sh
case "$2" in
inspect) test "$5" = '{id}' && test -f '{root}/ready' || exit 1; echo linux/amd64 ;;
load) touch '{root}/ready' ;;
pull) exit 1 ;;
esac
"#, root=root.path().display())).unwrap();
        let path = root.path().join("image.tar");
        std::fs::write(&path, b"archive").unwrap();
        let mut archive = ImageArchive { path, digest: format!("sha256:{:x}", Sha256::digest(b"archive")), image_id: Some(format!("sha256:{}", "c".repeat(64))) };
        let image = format!("repo/image@sha256:{}", "a".repeat(64));
        assert_eq!(prepare(&engine, &image, Some(&archive), || Ok(1000)).unwrap_err().code, "IMAGE_ARCHIVE_IDENTITY_MISMATCH");
        archive.image_id = Some(id.clone());
        assert_eq!(prepare(&engine, &image, Some(&archive), || Ok(1000)).unwrap(), id);
        archive.path = root.path().join("missing");
        verify(&engine, &image, Some(&archive), 1000).unwrap();
        assert_eq!(prepare(&engine, &image, Some(&archive), || Ok(1000)).unwrap(), id);
        archive.image_id = Some("mutable:tag".into());
        assert_eq!(prepare(&engine, &image, Some(&archive), || Ok(1000)).unwrap_err().code, "INVALID_IMAGE_CONTENT_ID");
    }

    #[test]
    fn resolver_is_lazy_and_recovers_evicted_images_without_trusting_bad_bytes() {
        let root = tempfile::tempdir().unwrap();
        let engine = engine(root.path());
        let image = format!("repo/image@sha256:{}", "a".repeat(64));
        let archive = ImageArchive { path: root.path().join("archive"),
            digest: format!("sha256:{:x}", Sha256::digest(b"archive")),
            image_id: Some(format!("sha256:{}", "b".repeat(64))) };
        std::fs::write(root.path().join("ready"), b"").unwrap();
        prepare_with_archive_resolver(&engine, &image, Some(&archive), || Ok(1000),
            |_| panic!("installed image must not resolve an archive")).unwrap();
        std::fs::remove_file(root.path().join("ready")).unwrap();
        assert_eq!(prepare_with_archive_resolver(&engine, &image, Some(&archive), || Ok(1000),
            |a| { std::fs::write(&a.path, b"bad").unwrap(); Ok(()) }).unwrap_err().code,
            "IMAGE_ARCHIVE_DIGEST_MISMATCH");
        prepare_with_archive_resolver(&engine, &image, Some(&archive), || Ok(1000),
            |a| { std::fs::write(&a.path, b"archive").unwrap(); Ok(()) }).unwrap();
        std::fs::remove_file(&archive.path).unwrap();
        prepare_with_archive_resolver(&engine, &image, Some(&archive), || Ok(1000),
            |_| panic!("archive deletion must not affect installed image")).unwrap();
        assert_eq!(std::fs::read_to_string(root.path().join("calls")).unwrap(), "load\n");
    }

    #[test]
    fn engine_failure_never_downloads_or_imports_an_archive() {
        let root = tempfile::tempdir().unwrap();
        let engine = engine(root.path());
        std::fs::write(root.path().join("engine"), "#!/bin/sh\nexit 1\n").unwrap();
        let archive = ImageArchive { path: root.path().join("missing"),
            digest: format!("sha256:{}", "a".repeat(64)), image_id: None };
        assert_eq!(prepare_with_archive_resolver(&engine,
            &format!("repo/image@sha256:{}", "a".repeat(64)), Some(&archive), || Ok(1000),
            |_| panic!("unreachable engine is not a cache miss")).unwrap_err().code,
            "IMAGE_INSPECTION_FAILED");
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
pub fn verify(engine: &Engine, image: &str, archive: Option<&ImageArchive>, timeout_ms: u64) -> Result<()> {
    let image = execution_image(image, archive)?;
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
