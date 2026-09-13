//! Administrator-owned image preparation; no dataset or Agent code is loaded.
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeSet;
use std::path::PathBuf;
use std::process::Command;
use std::time::Instant;
use uenv_common::process::run;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ImageResolverSettings {
    pub executable: PathBuf,
    #[serde(default)]
    pub args: Vec<String>,
    pub allowed_registries: BTreeSet<String>,
}
impl ImageResolverSettings {
    pub fn validate(&self) -> Result<()> {
        if !self.executable.is_absolute()
            || !self.executable.is_file()
            || self.args.len() > 32
            || self.args.iter().map(String::len).sum::<usize>() > 16384
            || self.allowed_registries.is_empty()
            || self.allowed_registries.len() > 64
            || self.allowed_registries.iter().any(|host| {
                host.is_empty()
                    || !host
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b".-:".contains(&b))
            })
        {
            return Err(ControlError::new("INVALID_IMAGE_RESOLVER_SETTINGS"));
        }
        Ok(())
    }
    fn command(&self) -> Command {
        let mut command = Command::new(&self.executable);
        command
            .args(&self.args)
            .env_clear()
            .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin");
        command
    }
}

fn repository(reference: &str) -> Result<String> {
    if reference.is_empty()
        || reference.len() > 512
        || reference.starts_with('-')
        || !reference
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:/@-".contains(&b))
        || reference.matches('@').count() > 1
    {
        return Err(ControlError::new("INVALID_IMAGE_REFERENCE"));
    }
    let mut repository = reference.split('@').next().unwrap();
    if let Some(colon) = repository.rfind(':')
        && repository.rfind('/').is_none_or(|slash| colon > slash)
    {
        repository = &repository[..colon];
    }
    let first = repository.split('/').next().unwrap();
    if !(first.contains('.') || first.contains(':') || first == "localhost") {
        repository = repository.strip_prefix("library/").unwrap_or(repository);
        return Ok(if repository.contains('/') {
            format!("docker.io/{repository}")
        } else {
            format!("docker.io/library/{repository}")
        });
    }
    Ok(repository.to_owned())
}
pub fn validate_pinned(image: &Value) -> Result<Value> {
    let value = image
        .as_str()
        .ok_or_else(|| ControlError::new("INVALID_IMAGE_REFERENCE"))?;
    repository(value)?;
    let Some((_, digest)) = value.split_once("@sha256:") else {
        return Err(ControlError::new("IMAGE_DIGEST_REQUIRED"));
    };
    if digest.len() != 64
        || !digest
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(ControlError::new("INVALID_IMAGE_REFERENCE"));
    }
    Ok(image.clone())
}
pub fn resolve(image: &Value, settings: Option<&ImageResolverSettings>) -> Result<Value> {
    let value = image
        .as_str()
        .ok_or_else(|| ControlError::new("INVALID_IMAGE_REFERENCE"))?;
    let repo = repository(value)?;
    if let Some(settings) = settings {
        let registry = repo.split('/').next().unwrap();
        if !settings.allowed_registries.contains(registry) {
            return Err(ControlError::new("IMAGE_REGISTRY_NOT_ALLOWED"));
        }
    }
    if value.contains('@') {
        return validate_pinned(image);
    }
    let settings = settings.ok_or_else(|| ControlError::new("IMAGE_DIGEST_REQUIRED"))?;
    let started = Instant::now();
    let remaining = || {
        60000u64
            .checked_sub(started.elapsed().as_millis() as u64)
            .filter(|n| *n > 0)
            .ok_or_else(|| ControlError::retryable("IMAGE_PREPARATION_TIMEOUT"))
    };
    let pulled = run(
        settings.command().args(["image", "pull", "--quiet", value]),
        remaining()?,
        1024 * 1024,
    )?;
    if pulled.exit_code != 0 {
        return Err(ControlError::new("IMAGE_PREPARATION_FAILED"));
    }
    let inspected = run(
        settings.command().args([
            "image",
            "inspect",
            "--format",
            "{{json .RepoDigests}}",
            value,
        ]),
        remaining()?,
        1024 * 1024,
    )?;
    if inspected.exit_code != 0 {
        return Err(ControlError::new("IMAGE_PREPARATION_FAILED"));
    }
    let digests: Vec<String> = serde_json::from_slice(&inspected.stdout)
        .map_err(|_| ControlError::new("INVALID_IMAGE_INSPECTION"))?;
    let mut matches = BTreeSet::new();
    for candidate in digests {
        if repository(&candidate)? == repo {
            validate_pinned(&Value::String(candidate.clone()))?;
            let digest = candidate.split_once('@').unwrap().1;
            matches.insert(format!("{repo}@{digest}"));
        }
    }
    if matches.len() != 1 {
        return Err(ControlError::new("IMAGE_DIGEST_AMBIGUOUS"));
    }
    Ok(Value::String(matches.pop_first().unwrap()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn rejects_options_credentials_and_unapproved_registries() {
        for bad in [
            "--help",
            "https://user:password@host/repo",
            "x/y@sha256:abc",
            "x/y\n--privileged",
        ] {
            assert!(validate_pinned(&json!(bad)).is_err());
        }
        let settings = ImageResolverSettings {
            executable: "/bin/false".into(),
            args: vec![],
            allowed_registries: ["allowed.example".into()].into(),
        };
        assert_eq!(
            resolve(&json!("denied.example/repo:1"), Some(&settings))
                .unwrap_err()
                .code,
            "IMAGE_REGISTRY_NOT_ALLOWED"
        );
        let pinned = json!(format!("allowed.example/repo@sha256:{}", "a".repeat(64)));
        assert_eq!(resolve(&pinned, Some(&settings)).unwrap(), pinned);
    }
    #[test]
    fn pins_inspected_digest_and_rejects_foreign_or_ambiguous_results() {
        use std::os::unix::fs::PermissionsExt;
        let temp = tempfile::tempdir().unwrap();
        let engine = temp.path().join("test-engine");
        for (digests, succeeds) in [
            (
                vec![format!("allowed.example/repo@sha256:{}", "a".repeat(64))],
                true,
            ),
            (
                vec![format!("foreign.example/repo@sha256:{}", "a".repeat(64))],
                false,
            ),
            (
                vec![
                    format!("allowed.example/repo@sha256:{}", "a".repeat(64)),
                    format!("allowed.example/repo@sha256:{}", "b".repeat(64)),
                ],
                false,
            ),
        ] {
            let output = serde_json::to_string(&digests).unwrap();
            std::fs::write(
                &engine,
                format!(
                    "#!/bin/sh\nif [ \"$2\" = pull ]; then exit 0; fi\nprintf '%s\\n' '{output}'\n"
                ),
            )
            .unwrap();
            std::fs::set_permissions(&engine, std::fs::Permissions::from_mode(0o700)).unwrap();
            let settings = ImageResolverSettings {
                executable: engine.clone(),
                args: vec![],
                allowed_registries: ["allowed.example".into()].into(),
            };
            settings.validate().unwrap();
            let result = resolve(&json!("allowed.example/repo:mutable"), Some(&settings));
            assert_eq!(result.is_ok(), succeeds, "{result:?}");
        }
    }
}
