//! Hub copies immutable manifests/layers directly between registries; no engine or TAR cache.
use crate::{
    Result,
    config::ImagesConfig,
    domain::registry::{contract, invalid},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{process::Stdio, time::Duration};
use tokio::io::{AsyncRead, AsyncReadExt};

pub fn validate_config(config: &ImagesConfig) -> Result<()> {
    let registry = &config.registry;
    if registry.is_empty()
        || registry.starts_with('-')
        || !registry.contains('/')
        || registry.contains("//")
        || registry.ends_with('/')
        || !registry
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"._:/-".contains(&b))
    {
        return Err(invalid("IMAGE_REGISTRY_REQUIRES_HOST_AND_NAMESPACE"));
    }
    if !matches!(config.platform.as_str(), "linux/amd64" | "linux/arm64") {
        return Err(invalid("IMAGE_PLATFORM_REQUIRES_LINUX_AMD64_OR_ARM64"));
    }
    Ok(())
}

pub fn reference(config: &ImagesConfig, image: &str) -> Result<String> {
    validate_config(config)?;
    contract("HubImageImport", &json!({"image":image}))?;
    let (repository, digest) = image.rsplit_once('@').unwrap();
    Ok(format!(
        "{}/{:x}@{}",
        config.registry,
        Sha256::digest(repository.as_bytes()),
        digest
    ))
}

/// Digest-pinned HubImageImport / DatasetImage identity.
pub fn is_pinned(image: &str) -> bool {
    image
        .rsplit_once("@sha256:")
        .is_some_and(|(name, hash)| {
            !name.is_empty()
                && hash.len() == 64
                && hash
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        })
}

/// Repository portion of `repo@sha256:…` or `repo:tag` (no digest/tag suffix).
pub fn repository_name(image: &str) -> Result<&str> {
    let image = image.trim();
    if image.is_empty() {
        return Err(invalid("IMAGE_REQUIRED"));
    }
    if let Some((repo, _)) = image.rsplit_once("@sha256:") {
        if repo.is_empty() {
            return Err(invalid("IMAGE_REQUIRED"));
        }
        return Ok(repo);
    }
    if let Some((repo, tag)) = image.rsplit_once(':') {
        if repo.is_empty() || tag.is_empty() || tag.contains('/') {
            return Err(invalid("IMAGE_REF_INVALID"));
        }
        return Ok(repo);
    }
    Err(invalid("IMAGE_REF_INVALID"))
}

/// Resolve a floating `repo:tag` (or already-pinned ref) to `repo@sha256:…`.
pub async fn pin_reference(config: &ImagesConfig, image_ref: &str) -> Result<String> {
    validate_config(config)?;
    let image_ref = image_ref.trim();
    if is_pinned(image_ref) {
        return Ok(image_ref.to_owned());
    }
    let repository = repository_name(image_ref)?;
    let (os, arch) = config
        .platform
        .split_once('/')
        .ok_or_else(|| invalid("IMAGE_PLATFORM_REQUIRES_LINUX_AMD64_OR_ARM64"))?;
    let raw = command(
        &[
            "--override-os",
            os,
            "--override-arch",
            arch,
            "inspect",
            &format!("docker://{image_ref}"),
        ],
        120,
    )
    .await?;
    let value: Value = serde_json::from_slice(&raw).map_err(|e| invalid(e.to_string()))?;
    let digest = value
        .get("Digest")
        .and_then(Value::as_str)
        .filter(|d| d.starts_with("sha256:") && d.len() == 71)
        .ok_or_else(|| invalid("IMAGE_DIGEST_UNAVAILABLE"))?;
    Ok(format!("{repository}@{digest}"))
}
async fn bounded(mut reader: impl AsyncRead + Unpin) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    (&mut reader)
        .take(1024 * 1024 + 1)
        .read_to_end(&mut bytes)
        .await
        .map_err(|e| invalid(e.to_string()))?;
    if bytes.len() > 1024 * 1024 {
        return Err(invalid("IMAGE_REGISTRY_OUTPUT_TOO_LARGE"));
    }
    Ok(bytes)
}

async fn command(args: &[&str], seconds: u64) -> Result<Vec<u8>> {
    let mut child = tokio::process::Command::new("skopeo")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|e| invalid(format!("IMAGE_REGISTRY_UNAVAILABLE: {e}")))?;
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
                _ => invalid("IMAGE_REGISTRY_TIMEOUT"),
            });
        }
    };
    if !status.success() {
        return Err(invalid(format!(
            "IMAGE_REGISTRY_FAILED: {}",
            String::from_utf8_lossy(&stderr[..stderr.len().min(4096)])
        )));
    }
    Ok(stdout)
}

async fn verify(config: &ImagesConfig, target: &str) -> Result<()> {
    let transport = format!("docker://{target}");
    let raw = command(&["inspect", "--raw", &transport], 60).await?;
    if format!("sha256:{:x}", Sha256::digest(&raw)) != target.rsplit_once('@').unwrap().1 {
        return Err(invalid("IMAGE_REGISTRY_DIGEST_MISMATCH"));
    }
    let (os, arch) = config.platform.split_once('/').unwrap();
    let raw = command(
        &[
            "--override-os",
            os,
            "--override-arch",
            arch,
            "inspect",
            "--config",
            &transport,
        ],
        60,
    )
    .await?;
    let value: Value = serde_json::from_slice(&raw).map_err(|e| invalid(e.to_string()))?;
    if value["os"] != os || value["architecture"] != arch {
        return Err(invalid("IMAGE_PLATFORM_MISMATCH"));
    }
    Ok(())
}

pub async fn mirror(config: &ImagesConfig, image: &str) -> Result<Value> {
    let target = reference(config, image)?;
    if verify(config, &target).await.is_err() {
        let (repository, digest) = target.rsplit_once('@').unwrap();
        let tag = digest.replace(':', "-");
        // --all preserves a multi-platform index and its children. Do not rewrite
        // media types, digests or fall back to an engine's archive format.
        command(
            &[
                "copy",
                "--all",
                "--preserve-digests",
                "--quiet",
                &format!("docker://{image}"),
                &format!("docker://{repository}:{tag}"),
            ],
            3600,
        )
        .await?;
        verify(config, &target).await?;
    }
    Ok(json!({"image":image,"registry_image":target,"platform":config.platform}))
}

/// Account all platforms copied by --all, including index/manifest bytes. Layer
/// digests shared within this image count once; distinct images are quota units.
pub async fn content_bytes(image: &str) -> Result<u64> {
    tokio::time::timeout(Duration::from_secs(600), content_bytes_inner(image))
        .await
        .map_err(|_| invalid("IMAGE_INSPECTION_TIMEOUT"))?
}
async fn content_bytes_inner(image: &str) -> Result<u64> {
    contract("HubImageImport", &json!({"image":image}))?;
    let (repository, root) = image.rsplit_once('@').unwrap();
    let mut pending = vec![(root.to_owned(), None)];
    let mut visited = std::collections::BTreeSet::new();
    let mut sizes = std::collections::BTreeMap::<String, u64>::new();
    while let Some((digest, declared)) = pending.pop() {
        if !visited.insert(digest.clone()) {
            continue;
        }
        if visited.len() > 64 {
            return Err(invalid("IMAGE_MANIFEST_LIMIT"));
        }
        let raw = command(
            &[
                "inspect",
                "--raw",
                &format!("docker://{repository}@{digest}"),
            ],
            60,
        )
        .await?;
        if format!("sha256:{:x}", Sha256::digest(&raw)) != digest
            || declared.is_some_and(|size| size != raw.len() as u64)
        {
            return Err(invalid("IMAGE_REGISTRY_DIGEST_MISMATCH"));
        }
        sizes.insert(digest, raw.len() as u64);
        let manifest: Value = serde_json::from_slice(&raw)?;
        if manifest["schemaVersion"] != 2 {
            return Err(invalid("IMAGE_SCHEMA_UNSUPPORTED"));
        }
        if let Some(children) = manifest["manifests"].as_array() {
            for child in children {
                let (digest, size) = descriptor(child)?;
                pending.push((digest, Some(size)));
            }
        } else {
            let layers = manifest["layers"]
                .as_array()
                .ok_or_else(|| invalid("IMAGE_LAYERS_REQUIRED"))?;
            for item in std::iter::once(&manifest["config"]).chain(layers) {
                let (digest, size) = descriptor(item)?;
                if sizes.insert(digest, size).is_some_and(|old| old != size) {
                    return Err(invalid("IMAGE_SIZE_CONFLICT"));
                }
            }
        }
        if sizes.len() + pending.len() > 10000 {
            return Err(invalid("IMAGE_DESCRIPTOR_LIMIT"));
        }
    }
    sizes
        .values()
        .try_fold(0u64, |total, size| {
            total.checked_add(*size).filter(|v| *v <= i64::MAX as u64)
        })
        .ok_or_else(|| invalid("IMAGE_SIZE_OVERFLOW"))
}
fn descriptor(value: &Value) -> Result<(String, u64)> {
    let digest = value["digest"]
        .as_str()
        .ok_or_else(|| invalid("IMAGE_DESCRIPTOR_DIGEST"))?;
    if !digest.starts_with("sha256:")
        || digest.len() != 71
        || !digest[7..]
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(invalid("IMAGE_DESCRIPTOR_DIGEST"));
    }
    let size = value["size"]
        .as_u64()
        .filter(|n| *n <= i64::MAX as u64)
        .ok_or_else(|| invalid("IMAGE_DESCRIPTOR_SIZE"))?;
    Ok((digest.to_owned(), size))
}

pub async fn remove(config: &ImagesConfig, target: &str) -> Result<()> {
    validate_config(config)?;
    contract("HubImageImport", &json!({"image":target}))?;
    let repository = target.rsplit_once('@').unwrap().0;
    let suffix = repository
        .strip_prefix(&format!("{}/", config.registry))
        .ok_or_else(|| invalid("IMAGE_OUTSIDE_MANAGED_REGISTRY"))?;
    if suffix.len() != 64
        || !suffix
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(invalid("IMAGE_OUTSIDE_MANAGED_REGISTRY"));
    }
    match command(&["delete",&format!("docker://{target}")],120).await {
        Ok(_) => Ok(()),
        // containers/image emits this exact diagnostic only for a Registry
        // manifest GET returning 404. Other errors (auth, timeout, TLS) retain
        // the reservation. This permits retry after a successful unlink/crash.
        Err(error) if error.to_string().contains(&format!("Unable to delete {target}. Image may not exist or is not stored with a v2 Schema in a v2 registry")) => Ok(()),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn mapping_is_pinned_distinguishes_repositories_and_rejects_bad_config() {
        let mut c = ImagesConfig {
            registry: "registry.example:5000/uenv".into(),
            platform: "linux/amd64".into(),
        };
        let a = format!("origin/a@sha256:{}", "a".repeat(64));
        let b = a.replace("origin/a", "origin/b");
        let mapped = reference(&c, &a).unwrap();
        assert!(mapped.starts_with("registry.example:5000/uenv/"));
        assert!(mapped.ends_with(a.split_once('@').unwrap().1));
        assert_ne!(mapped, reference(&c, &b).unwrap());
        assert!(reference(&c, "origin/a:latest").is_err());
        for bad in [
            "",
            "https://registry/uenv",
            "registry/uenv/",
            "registry/uenv;evil",
        ] {
            c.registry = bad.into();
            assert!(reference(&c, &a).is_err());
        }
    }
}
