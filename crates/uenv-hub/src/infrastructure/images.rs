//! Hub-side engine access; archives enter the ordinary BlobStore before publication.
use crate::{Result, config::ImagesConfig, domain::registry::invalid};
use sha2::{Digest, Sha256};
use std::{
    io::Read,
    path::{Component, Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::io::{AsyncRead, AsyncReadExt};

pub struct ExportedImage {
    stage: tempfile::TempDir,
    pub digest: String,
    pub size: u64,
    pub image_id: String,
}
impl ExportedImage {
    pub fn path(&self) -> PathBuf {
        self.stage.path().join("image.tar")
    }
}

pub fn validate_config(config: &ImagesConfig) -> Result<()> {
    if !matches!(config.engine.as_str(), "docker" | "podman") {
        return Err(invalid("IMAGE_ENGINE_REQUIRES_DOCKER_OR_PODMAN"));
    }
    if !matches!(config.platform.as_str(), "linux/amd64" | "linux/arm64") {
        return Err(invalid("IMAGE_PLATFORM_REQUIRES_LINUX_AMD64_OR_ARM64"));
    }
    Ok(())
}

async fn bounded(mut reader: impl AsyncRead + Unpin) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    (&mut reader)
        .take(1024 * 1024 + 1)
        .read_to_end(&mut bytes)
        .await
        .map_err(|e| invalid(e.to_string()))?;
    if bytes.len() > 1024 * 1024 {
        return Err(invalid("IMAGE_ENGINE_OUTPUT_TOO_LARGE"));
    }
    Ok(bytes)
}

async fn command(engine: &str, args: &[&str], seconds: u64) -> Result<Vec<u8>> {
    let mut child = tokio::process::Command::new(engine)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| invalid(format!("IMAGE_ENGINE_UNAVAILABLE: {e}")))?;
    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();
    let result = tokio::time::timeout(Duration::from_secs(seconds), async {
        tokio::try_join!(bounded(stdout), bounded(stderr), async {
            child.wait().await.map_err(|e| invalid(e.to_string()))
        })
    })
    .await;
    let (stdout, stderr, status) = match result {
        Ok(Ok(value)) => value,
        error => {
            let _ = child.kill().await;
            return Err(match error {
                Ok(Err(error)) => error,
                _ => invalid("IMAGE_ENGINE_TIMEOUT"),
            });
        }
    };
    if !status.success() {
        return Err(invalid(format!(
            "IMAGE_ENGINE_FAILED: {}",
            String::from_utf8_lossy(&stderr[..stderr.len().min(4096)])
        )));
    }
    Ok(stdout)
}

fn archive_member(path: &Path, name: &Path, limit: u64) -> Result<Vec<u8>> {
    let file = std::fs::File::open(path).map_err(|e| invalid(e.to_string()))?;
    let mut archive = tar::Archive::new(file);
    let mut found = None;
    // Seek past layer payloads; read only bounded metadata, never unpack files.
    for entry in archive
        .entries_with_seek()
        .map_err(|e| invalid(e.to_string()))?
    {
        let entry = entry.map_err(|e| invalid(e.to_string()))?;
        if entry.path().map_err(|e| invalid(e.to_string()))? != name {
            continue;
        }
        if found.is_some() || !entry.header().entry_type().is_file() || entry.size() > limit {
            return Err(invalid("INVALID_IMAGE_ARCHIVE_METADATA"));
        }
        let mut bytes = Vec::new();
        entry
            .take(limit + 1)
            .read_to_end(&mut bytes)
            .map_err(|e| invalid(e.to_string()))?;
        if bytes.len() as u64 > limit {
            return Err(invalid("IMAGE_ARCHIVE_METADATA_TOO_LARGE"));
        }
        found = Some(bytes);
    }
    found.ok_or_else(|| invalid("IMAGE_ARCHIVE_METADATA_MISSING"))
}

pub(crate) fn archive_image_id(path: &Path, platform: &str) -> Result<String> {
    let manifest = archive_member(path, Path::new("manifest.json"), 1024 * 1024)?;
    let entries: Vec<serde_json::Value> =
        serde_json::from_slice(&manifest).map_err(|_| invalid("INVALID_IMAGE_ARCHIVE_MANIFEST"))?;
    if entries.is_empty() || entries.len() > 128 {
        return Err(invalid("INVALID_IMAGE_ARCHIVE_MANIFEST"));
    }
    let mut selected = None;
    for entry in entries {
        let name = entry["Config"]
            .as_str()
            .ok_or_else(|| invalid("INVALID_IMAGE_ARCHIVE_CONFIG"))?;
        let name = Path::new(name);
        if name.as_os_str().is_empty()
            || !name.components().all(|p| matches!(p, Component::Normal(_)))
        {
            return Err(invalid("INVALID_IMAGE_ARCHIVE_CONFIG"));
        }
        let bytes = archive_member(path, name, 16 * 1024 * 1024)?;
        let config: serde_json::Value =
            serde_json::from_slice(&bytes).map_err(|_| invalid("INVALID_IMAGE_ARCHIVE_CONFIG"))?;
        let os = config["os"]
            .as_str()
            .ok_or_else(|| invalid("INVALID_IMAGE_ARCHIVE_CONFIG"))?;
        let arch = config["architecture"]
            .as_str()
            .ok_or_else(|| invalid("INVALID_IMAGE_ARCHIVE_CONFIG"))?;
        if format!("{os}/{arch}") != platform {
            continue;
        }
        let id = format!("sha256:{:x}", Sha256::digest(&bytes));
        if selected.as_ref().is_some_and(|previous| previous != &id) {
            return Err(invalid("AMBIGUOUS_IMAGE_ARCHIVE_PLATFORM"));
        }
        selected = Some(id);
    }
    selected.ok_or_else(|| invalid("IMAGE_PLATFORM_MISMATCH"))
}

pub async fn export(
    config: &ImagesConfig,
    image: &str,
    stage: tempfile::TempDir,
) -> Result<ExportedImage> {
    validate_config(config)?;
    // The validated fixed registry reference, not a mutable local tag, selects content.
    command(
        &config.engine,
        &[
            "image",
            "pull",
            "--quiet",
            "--platform",
            &config.platform,
            image,
        ],
        1800,
    )
    .await?;
    let output = command(
        &config.engine,
        &[
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Os}}/{{.Architecture}}",
            image,
        ],
        60,
    )
    .await?;
    let output = std::str::from_utf8(&output).map_err(|_| invalid("INVALID_IMAGE_IDENTITY"))?;
    let fields: Vec<_> = output.split_whitespace().collect();
    if fields.len() != 2 || fields[1] != config.platform {
        return Err(invalid("IMAGE_PLATFORM_MISMATCH"));
    }
    let export_id = if fields[0].starts_with("sha256:") {
        fields[0].to_owned()
    } else {
        format!("sha256:{}", fields[0])
    };
    let hex = export_id.strip_prefix("sha256:").unwrap();
    if hex.len() != 64
        || !hex
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return Err(invalid("INVALID_IMAGE_CONTENT_ID"));
    }
    let path = stage.path().join("image.tar");
    let filename = path
        .to_str()
        .ok_or_else(|| invalid("INVALID_IMAGE_ARCHIVE_PATH"))?;
    let mut args = vec!["image", "save"];
    if config.engine == "podman" {
        args.extend(["--format", "docker-archive"]);
    }
    // Pin the engine's inspected identity during export. With containerd storage
    // this can be a manifest ID, not the config digest used across engines.
    args.extend(["--output", filename, &export_id]);
    command(&config.engine, &args, 1800).await?;
    let meta = std::fs::symlink_metadata(&path).map_err(|e| invalid(e.to_string()))?;
    if !meta.is_file() || meta.len() == 0 {
        return Err(invalid("INVALID_IMAGE_ARCHIVE"));
    }
    let platform = config.platform.clone();
    let (digest, image_id) = tokio::task::spawn_blocking(move || {
        let image_id = archive_image_id(&path, &platform)?;
        Ok::<_, crate::HubError>((super::files::sha256_hex_file(&path)?, image_id))
    })
    .await
    .map_err(|e| invalid(e.to_string()))??;
    Ok(ExportedImage {
        stage,
        digest,
        size: meta.len(),
        image_id,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn archive(files: &[(&str, &[u8])]) -> tempfile::NamedTempFile {
        let mut file = tempfile::NamedTempFile::new().unwrap();
        {
            let mut builder = tar::Builder::new(&mut file);
            for (name, bytes) in files {
                let mut header = tar::Header::new_gnu();
                header.set_size(bytes.len() as u64);
                header.set_mode(0o644);
                header.set_cksum();
                builder.append_data(&mut header, name, *bytes).unwrap();
            }
            builder.finish().unwrap();
        }
        file
    }

    #[test]
    fn config_identity_comes_from_content_and_selected_platform() {
        let amd = br#"{"os":"linux","architecture":"amd64"}"#;
        let arm = br#"{"os":"linux","architecture":"arm64"}"#;
        for path in ["arbitrary-config.json", "blobs/sha256/abc"] {
            let manifest =
                serde_json::to_vec(&json!([{"Config":path},{"Config":"arm.json"}])).unwrap();
            let file = archive(&[("manifest.json", &manifest), (path, amd), ("arm.json", arm)]);
            assert_eq!(
                archive_image_id(file.path(), "linux/amd64").unwrap(),
                format!("sha256:{:x}", Sha256::digest(amd))
            );
            assert_eq!(
                archive_image_id(file.path(), "linux/arm64").unwrap(),
                format!("sha256:{:x}", Sha256::digest(arm))
            );
            assert!(archive_image_id(file.path(), "other/platform").is_err());
        }
    }

    #[test]
    fn malformed_missing_duplicate_and_ambiguous_metadata_are_rejected() {
        let a = br#"{"os":"linux","architecture":"amd64"}"#;
        let b = br#"{"os":"linux","architecture":"amd64","history":[]}"#;
        let one = br#"[{"Config":"a"}]"#;
        let both = br#"[{"Config":"a"},{"Config":"b"}]"#;
        for files in [
            vec![("manifest.json", b"[]".as_slice())],
            vec![("manifest.json", one.as_slice())],
            vec![
                ("manifest.json", one.as_slice()),
                ("a", a.as_slice()),
                ("a", a.as_slice()),
            ],
            vec![
                ("manifest.json", one.as_slice()),
                ("manifest.json", one.as_slice()),
                ("a", a.as_slice()),
            ],
            vec![
                ("manifest.json", both.as_slice()),
                ("a", a.as_slice()),
                ("b", b.as_slice()),
            ],
            vec![
                ("manifest.json", one.as_slice()),
                ("a", b"invalid".as_slice()),
            ],
        ] {
            assert!(archive_image_id(archive(&files).path(), "linux/amd64").is_err());
        }
    }

    #[test]
    fn metadata_reads_are_bounded() {
        let file = archive(&[("manifest.json", b"12345")]);
        assert!(archive_member(file.path(), Path::new("manifest.json"), 4).is_err());
    }
}
