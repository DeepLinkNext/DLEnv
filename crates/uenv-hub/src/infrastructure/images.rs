//! Hub-side engine access; archives enter the ordinary BlobStore before publication.
use crate::{Result, config::ImagesConfig, domain::registry::invalid};
use std::{path::PathBuf, process::Stdio, time::Duration};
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
    let image_id = if fields[0].starts_with("sha256:") {
        fields[0].to_owned()
    } else {
        format!("sha256:{}", fields[0])
    };
    let hex = image_id.strip_prefix("sha256:").unwrap();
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
    // Export by the inspected config ID, so a concurrent tag change cannot change bytes.
    args.extend(["--output", filename, &image_id]);
    command(&config.engine, &args, 1800).await?;
    let meta = std::fs::symlink_metadata(&path).map_err(|e| invalid(e.to_string()))?;
    if !meta.is_file() || meta.len() == 0 {
        return Err(invalid("INVALID_IMAGE_ARCHIVE"));
    }
    let digest = tokio::task::spawn_blocking(move || super::files::sha256_hex_file(&path))
        .await
        .map_err(|e| invalid(e.to_string()))??;
    Ok(ExportedImage {
        stage,
        digest,
        size: meta.len(),
        image_id,
    })
}
