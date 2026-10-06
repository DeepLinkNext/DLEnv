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
use std::sync::OnceLock;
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
    pub schemas: Vec<Value>,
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
        // These two platform contracts are immutable. Share their compiled
        // validators, while re-reading and checking every package byte below.
        static SCHEMA: OnceLock<ContractSchema> = OnceLock::new();
        let schema = SCHEMA.get_or_init(ContractSchema::bundled);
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
        // Only published, integrity-verified schemas from this package belong
        // in a task role. Other installed package versions remain host metadata.
        let schemas = manifest["schemas"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| {
                let path = confined(&root, Path::new(string(r, "uri")?))?;
                serde_json::from_slice(&std::fs::read(path).map_err(|_| fail())?)
                    .map_err(|_| fail())
            })
            .collect::<Result<Vec<Value>>>()?;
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
            schemas,
        })
    }
}

/// Reuse the complete verified publication schemas of the selected dataset,
/// Agent and tool packages. Deduplicate shared publications, never all installs.
pub fn role_schemas<'a>(
    packages: impl IntoIterator<Item = &'a VerifiedPackage>,
) -> Result<Vec<Value>> {
    let mut schemas = BTreeMap::new();
    for package in packages {
        for schema in &package.schemas {
            let id = string(schema, "$id")?.to_owned();
            if let Some(existing) = schemas.insert(id, schema.clone())
                && existing != *schema
            {
                return Err(ControlError::new("SCHEMA_VERSION_CONFLICT"));
            }
        }
    }
    Ok(schemas.into_values().collect())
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

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn shared_contract_validators_do_not_cache_package_contents() {
        let fixture = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/contracts/packages/gsm8k");
        let root = tempfile::tempdir().unwrap();
        let directory = root.path().join("package");
        std::fs::create_dir_all(directory.join("schemas")).unwrap();
        let mut manifest: Value =
            serde_json::from_slice(&std::fs::read(fixture.join("manifest.json")).unwrap()).unwrap();
        for reference in manifest["schemas"].as_array_mut().unwrap() {
            let bytes = std::fs::read(fixture.join(reference["uri"].as_str().unwrap())).unwrap();
            std::fs::write(directory.join(reference["uri"].as_str().unwrap()), &bytes).unwrap();
            reference["digest"] = json!(format!("sha256:{:x}", Sha256::digest(&bytes)));
            reference["size_bytes"] = json!(bytes.len());
        }
        std::fs::write(directory.join("manifest.json"), manifest.to_string()).unwrap();
        let mut package = InstalledPackage {
            component: json!({"id":manifest["id"], "version":manifest["version"], "digest":digest(&manifest).unwrap()}),
            directory: "/package".into(),
            native_profiles: Default::default(),
        };
        std::thread::scope(|scope| {
            for _ in 0..8 {
                scope.spawn(|| {
                    package.verify(root.path()).unwrap();
                });
            }
        });
        let artifact = directory.join(manifest["schemas"][0]["uri"].as_str().unwrap());
        let original = std::fs::read(&artifact).unwrap();
        let mut changed = original.clone();
        changed[0] ^= 1;
        std::fs::write(&artifact, changed).unwrap();
        assert_eq!(
            package.verify(root.path()).err().unwrap().code,
            "INSTALLED_PACKAGE_INTEGRITY_MISMATCH"
        );
        std::fs::write(&artifact, original).unwrap();
        let verified = package.verify(root.path()).unwrap();
        let selected = role_schemas([&verified, &verified]).unwrap();
        assert!(!selected.is_empty());
        assert_eq!(selected.len(), verified.schemas.len());
        let mut registry = ContractSchema::bundled();
        for extension in selected {
            registry.register_extension(extension).unwrap();
        }
        registry
            .validate("PackageManifest", &verified.manifest)
            .unwrap();
        manifest["internet_access"] = json!("invalid");
        package.component["digest"] = json!(digest(&manifest).unwrap());
        std::fs::write(directory.join("manifest.json"), manifest.to_string()).unwrap();
        assert_eq!(
            package.verify(root.path()).err().unwrap().code,
            "INVALID_CONTRACT:PackageManifest"
        );
    }
}
