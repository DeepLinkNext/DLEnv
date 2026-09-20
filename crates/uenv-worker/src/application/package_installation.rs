//! Verified releases and Worker-local installation settings.
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;
use sha2::Digest;
use sha2::Sha256;
use std::collections::{BTreeMap, BTreeSet};
use std::io::Read;
use std::path::Component;
use std::path::Path;
use std::path::PathBuf;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::digest;
use uenv_contracts::string;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InstalledPackage {
    pub component: Value,
    /// Absolute path inside the platform rootfs, containing only published files.
    pub directory: PathBuf,
    /// Administrator-verified native profiles for this package, Worker-only.
    #[serde(default, skip_serializing_if = "std::collections::BTreeSet::is_empty")]
    pub native_profiles: std::collections::BTreeSet<String>,
}
#[derive(Clone)]
pub struct InstalledTool {
    pub implementation: Value,
    pub entrypoint: String,
    pub description: String,
    pub input_schema: Value,
}

pub struct VerifiedPackage {
    pub location: InstalledPackage,
    pub manifest: Value,
    pub tools: Vec<InstalledTool>,
}
fn fail() -> ControlError {
    ControlError::new("INSTALLED_PACKAGE_INTEGRITY_MISMATCH")
}

fn confined(root: &Path, relative: &Path) -> Result<PathBuf> {
    if relative.as_os_str().is_empty()
        || relative.to_string_lossy().contains(['\\', ','])
        || relative
            .to_string_lossy()
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
        || relative
            .components()
            .any(|c| !matches!(c, Component::Normal(_)))
    {
        return Err(fail());
    }
    let mut path = root.to_path_buf();
    for part in relative.components() {
        path.push(part);
        if std::fs::symlink_metadata(&path)
            .map_err(|_| fail())?
            .file_type()
            .is_symlink()
        {
            return Err(fail());
        }
    }
    Ok(path)
}

impl InstalledPackage {
    pub fn verify(&self, platform: &Path) -> Result<VerifiedPackage> {
        let schema = ContractSchema::bundled();
        schema.validate("ResolvedComponent", &self.component)?;
        let platform = platform.canonicalize().map_err(|_| fail())?;
        let relative = self.directory.strip_prefix("/").map_err(|_| fail())?;
        let root = confined(&platform, relative)?;
        let path = confined(&root, Path::new("manifest.json"))?;
        if std::fs::metadata(&path).map_err(|_| fail())?.len() > 16 * 1024 * 1024 {
            return Err(fail());
        }
        let bytes = std::fs::read(path).map_err(|_| fail())?;
        let manifest: Value = serde_json::from_slice(&bytes).map_err(|_| fail())?;
        schema.validate("PackageManifest", &manifest)?;
        if manifest["id"] != self.component["id"]
            || manifest["version"] != self.component["version"]
            || digest(&manifest)? != self.component["digest"]
        {
            return Err(fail());
        }
        let mut refs = BTreeMap::new();
        for r in manifest["artifacts"]
            .as_array()
            .unwrap()
            .iter()
            .chain(manifest["schemas"].as_array().unwrap())
        {
            let name = string(r, "uri")?;
            if name == "manifest.json" {
                return Err(fail());
            }
            if let Some(old) = refs.insert(name, r)
                && old != r
            {
                return Err(fail());
            }
            let path = confined(&root, Path::new(name))?;
            let mut file = std::fs::File::open(&path).map_err(|_| fail())?;
            let size = r["size_bytes"].as_u64().ok_or_else(fail)?;
            if file.metadata().map_err(|_| fail())?.len() != size {
                return Err(fail());
            }
            let mut hash = Sha256::new();
            let mut buf = [0u8; 65536];
            let mut total = 0u64;
            loop {
                let n = file.read(&mut buf).map_err(|_| fail())?;
                if n == 0 {
                    break;
                }
                total += n as u64;
                if total > size {
                    return Err(fail());
                }
                hash.update(&buf[..n]);
            }
            if total != size || format!("sha256:{:x}", hash.finalize()) != r["digest"] {
                return Err(fail());
            }
        }
        let mut tools = vec![];
        for tool in manifest["provided_tools"].as_array().unwrap() {
            let r = &tool["input_schema"];
            if refs.get(string(r, "uri")?).copied() != Some(r) {
                return Err(fail());
            }
            let path = confined(&root, Path::new(string(r, "uri")?))?;
            if r["size_bytes"].as_u64().unwrap() > 2 * 1024 * 1024 {
                return Err(fail());
            }
            let input_schema = serde_json::from_slice(&std::fs::read(path).map_err(|_| fail())?)
                .map_err(|_| fail())?;
            let mut implementation = tool["implementation"].clone();
            implementation["digest"] = self.component["digest"].clone();
            tools.push(InstalledTool {
                implementation,
                entrypoint: string(tool, "entrypoint")?.into(),
                description: string(tool, "description")?.into(),
                input_schema,
            });
        }
        Ok(VerifiedPackage {
            location: self.clone(),
            manifest,
            tools,
        })
    }
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HubSettings {
    pub endpoint: String,
    pub token_file: PathBuf,
}

pub async fn prepare_packages(
    python: &Path,
    platform_rootfs: &Path,
    component_packages: &[InstalledPackage],
    hub: Option<&HubSettings>,
) -> Result<()> {
    let Some(hub) = hub else {
        return Ok(());
    };
    if component_packages.is_empty() {
        return Ok(());
    }
    use tokio::io::AsyncWriteExt;
    let mut child = tokio::process::Command::new(python)
        .args(["-m", "uenv.sdk.installation", "--rootfs"])
        .arg(platform_rootfs)
        .arg("--hub")
        .arg(&hub.endpoint)
        .arg("--token-file")
        .arg(&hub.token_file)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::inherit())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| ControlError::new("PACKAGE_PREPARATION_START_FAILED"))?;
    let bytes = serde_json::to_vec(component_packages)
        .map_err(|_| ControlError::new("INVALID_PACKAGE_INSTALLATION"))?;
    if bytes.len() > 2 * 1024 * 1024 {
        return Err(ControlError::new("PACKAGE_INSTALLATION_TOO_LARGE"));
    }
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&bytes)
        .await
        .map_err(|_| ControlError::new("PACKAGE_PREPARATION_IO_FAILED"))?;
    let status = tokio::time::timeout(std::time::Duration::from_secs(300), child.wait())
        .await
        .map_err(|_| ControlError::new("PACKAGE_PREPARATION_TIMEOUT"))?
        .map_err(|_| ControlError::new("PACKAGE_PREPARATION_WAIT_FAILED"))?;
    if !status.success() {
        return Err(ControlError::new("PACKAGE_PREPARATION_FAILED"));
    }
    Ok(())
}

pub fn verified_packages(
    platform_rootfs: &Path,
    component_packages: &[InstalledPackage],
) -> Result<Vec<VerifiedPackage>> {
    let mut seen = BTreeSet::new();
    let mut result = vec![];
    for location in component_packages {
        if !seen.insert((
            string(&location.component, "id")?.to_owned(),
            string(&location.component, "version")?.to_owned(),
        )) {
            return Err(ControlError::new("DUPLICATE_PACKAGE_INSTALLATION"));
        }
        let package = location.verify(platform_rootfs)?;
        result.push(package);
    }
    Ok(result)
}
