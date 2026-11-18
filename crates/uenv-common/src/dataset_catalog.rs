//! Trusted immutable data publications. Data splits may share one immutable implementation version.
use crate::{ControlError, Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use uenv_contracts::{ContractSchema, canonical_bytes, digest, string};

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DatasetRelease {
    pub manifest: Value,
    pub execution_index: Value,
}

/// Public task bytes and private scoring bytes are independently authenticated.
pub fn sample_entry(sample: &Value) -> Result<Value> {
    let task = &sample["task"];
    let mut entry = json!({"sample_id":string(task,"sample_id")?,"task_digest":digest(task)?});
    if let Some(private) = sample.get("private_data") {
        entry["private_digest"] = json!(digest(private)?);
    }
    if let Some(runtime) = task.get("runtime") {
        entry["runtime"] = runtime.clone();
    }
    Ok(entry)
}

impl DatasetRelease {
    pub fn identity(&self) -> Result<Value> {
        Ok(json!({"dataset":self.manifest["dataset"],"manifest_digest":digest(&self.manifest)?}))
    }

    pub(crate) fn validate_schema(&self, schema: &ContractSchema) -> Result<()> {
        schema.validate("HubDataManifest", &self.manifest)?;
        schema.validate("DatasetExecutionIndex", &self.execution_index)
    }
}

#[derive(Clone, Debug, Default)]
pub struct DatasetCatalog {
    releases: BTreeMap<String, DatasetRelease>,
    packages: BTreeMap<(String, String), String>,
    samples: BTreeMap<(String, String), Value>,
}
impl DatasetCatalog {
    pub fn insert(&mut self, release: DatasetRelease, schema: &ContractSchema) -> Result<()> {
        release.validate_schema(schema)?;
        let reference = &release.manifest["execution_index"];
        if reference["digest"] != digest(&release.execution_index)?
            || reference["size_bytes"] != canonical_bytes(&release.execution_index)?.len() as u64
        {
            return Err(ControlError::new("DATASET_INDEX_DIGEST_MISMATCH"));
        }
        let used_images: std::collections::BTreeSet<_> = release.execution_index["samples"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|entry| entry["runtime"]["image"].as_str())
            .collect();
        let mut images = std::collections::BTreeSet::new();
        for image in release.manifest["images"].as_array().into_iter().flatten() {
            if !images.insert(string(image, "image")?)
                || !used_images.contains(string(image, "image")?)
            {
                return Err(ControlError::new("INVALID_DATASET_IMAGE_ASSOCIATION"));
            }
            if string(image, "image")?.rsplit_once('@').map(|x| x.1)
                != string(image, "registry_image")?
                    .rsplit_once('@')
                    .map(|x| x.1)
            {
                return Err(ControlError::new("DATASET_IMAGE_DIGEST_MISMATCH"));
            }
        }
        let key = digest(&release.manifest["dataset"])?;
        let package = &release.manifest["dataset_package"];
        let package_key = (
            string(package, "id")?.to_owned(),
            string(package, "version")?.to_owned(),
        );
        let package_digest = string(package, "digest")?;
        if self
            .packages
            .get(&package_key)
            .is_some_and(|old| old != package_digest)
        {
            return Err(ControlError::new("IMMUTABLE_PACKAGE_CONFLICT"));
        }
        if let Some(old) = self.releases.get(&key) {
            return if old.manifest == release.manifest {
                Ok(())
            } else {
                Err(ControlError::new("IMMUTABLE_DATASET_CONFLICT"))
            };
        }
        let mut samples = BTreeMap::new();
        for entry in release.execution_index["samples"].as_array().unwrap() {
            let id = string(entry, "sample_id")?.to_owned();
            if samples.insert((key.clone(), id), entry.clone()).is_some() {
                return Err(ControlError::new("DUPLICATE_SAMPLE_ID"));
            }
        }
        self.samples.extend(samples);
        self.packages.insert(package_key, package_digest.to_owned());
        self.releases.insert(key, release);
        Ok(())
    }
    pub fn releases(&self) -> impl Iterator<Item = &DatasetRelease> {
        self.releases.values()
    }
    pub fn identities(&self) -> Result<Vec<Value>> {
        self.releases().map(DatasetRelease::identity).collect()
    }
    pub fn validate_sample(
        &self,
        sample: &Value,
        package: &Value,
        runtime: Option<&Value>,
        scoring: bool,
    ) -> Result<Value> {
        let key = digest(&sample["task"]["dataset"])?;
        let release = self
            .releases
            .get(&key)
            .ok_or_else(|| ControlError::new("DATASET_RELEASE_NOT_INSTALLED"))?;
        if release.manifest["dataset_package"] != *package {
            return Err(ControlError::new("DATASET_PACKAGE_MISMATCH"));
        }
        let entry = self
            .samples
            .get(&(key, string(&sample["task"], "sample_id")?.to_owned()))
            .ok_or_else(|| ControlError::new("DATASET_SAMPLE_NOT_FOUND"))?;
        let actual = sample_entry(sample)?;
        if (scoring
            && entry.get("private_digest").is_some()
            && sample.get("private_data").is_none())
            || actual["task_digest"] != entry["task_digest"]
            || (sample.get("private_data").is_some()
                && actual["private_digest"] != entry["private_digest"])
        {
            return Err(ControlError::new("DATASET_SAMPLE_MISMATCH"));
        }
        if runtime.is_some_and(|r| Some(r) != entry.get("runtime")) {
            return Err(ControlError::new("DATASET_RUNTIME_MISMATCH"));
        }
        release.identity()
    }
}
