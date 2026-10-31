//! Publication and shared reads. No dataset branches or Python execution.
use crate::HubError;
use crate::Result;
use crate::SqliteStore;
use crate::domain::registry::canonical;
use crate::domain::registry::contract;
use crate::domain::registry::digest;
use crate::domain::registry::invalid;
use crate::infrastructure::files::BlobStore;
use crate::infrastructure::registry_repository as repository;
use serde_json::Value;
use serde_json::json;
use sqlx::SqlitePool;
use std::collections::{BTreeMap, BTreeSet};
use std::io::BufRead;
use std::io::Read;
use std::io::Seek;
use std::io::SeekFrom;
use std::path::Path;
use std::path::PathBuf;
use std::sync::{Arc, Weak};
use tokio::sync::{Mutex, Semaphore};
use uenv_contracts::ContractSchema;

#[derive(Clone)]
pub struct Registry {
    pool: SqlitePool,
    pub files: BlobStore,
    _storage_access: uenv_common::storage::StorageAccess,
    image_imports: Arc<Mutex<BTreeMap<String, Weak<Mutex<()>>>>>,
    image_import_slots: Arc<Semaphore>,
}
impl Registry {
    pub async fn archive_package(&self, request: &Value) -> Result<Value> {
        contract("HubPackageArchive", request)?;
        repository::archive_package(&self.pool, request).await?;
        Ok(request.clone())
    }
    pub async fn package_catalog(&self, query: &Value) -> Result<Value> {
        contract("HubPackageListQuery", query)?;
        let mut rows = repository::package_catalog(&self.pool, query).await?;
        let limit = query["limit"].as_u64().unwrap() as usize;
        let more = rows.len() > limit;
        rows.truncate(limit);
        let mut page = json!({"packages": rows});
        if more {
            page["next_offset"] = json!(
                query["offset"]
                    .as_i64()
                    .unwrap()
                    .checked_add(limit as i64)
                    .ok_or_else(|| invalid("INVALID_PAGE_OFFSET"))?
            );
        }
        if let Some(scope) = query.get("scope") {
            page["scope_digest"] = json!(digest(scope)?);
        }
        contract("HubPackageCatalogPage", &page)?;
        Ok(page)
    }

    pub async fn archive_publication(&self, request: &Value) -> Result<Value> {
        contract("HubDataArchive", request)?;
        repository::archive_publication(&self.pool, request).await?;
        Ok(request.clone())
    }

    pub async fn declare_publication(&self, declaration: &Value) -> Result<Value> {
        contract("HubDataPublication", declaration)?;
        self.dataset_package(&declaration["dataset_package"])
            .await?;
        repository::declare_publication(&self.pool, declaration).await?;
        Ok(declaration.clone())
    }
    pub async fn dataset_directory(&self, query: &Value, versions: bool) -> Result<Value> {
        contract("HubDatasetQuery", query)?;
        let mut rows = if versions {
            repository::versions(&self.pool, query).await?
        } else {
            repository::catalog(&self.pool, query).await?
        };
        let limit = query["limit"].as_u64().unwrap() as usize;
        let more = rows.len() > limit;
        rows.truncate(limit);
        let mut page = if versions {
            json!({"versions":rows})
        } else {
            json!({"datasets":rows})
        };
        if more {
            page["next_offset"] = json!(
                query["offset"]
                    .as_i64()
                    .unwrap()
                    .checked_add(limit as i64)
                    .ok_or_else(|| invalid("INVALID_PAGE_OFFSET"))?
            );
        }
        if let Some(scope) = query.get("scope") {
            page["scope_digest"] = json!(digest(scope)?);
        }
        contract(
            if versions {
                "HubDatasetVersionPage"
            } else {
                "HubDatasetCatalogPage"
            },
            &page,
        )?;
        Ok(page)
    }

    pub async fn list_packages(&self, query: &Value) -> Result<Value> {
        contract("HubPackageListQuery", query)?;
        let mut rows = repository::list_packages(&self.pool, query).await?;
        let limit = query["limit"].as_i64().unwrap();
        let more = rows.len() > limit as usize;
        rows.truncate(limit as usize);
        let mut page = json!({"releases": rows});
        if more {
            page["next_offset"] = json!(
                query["offset"]
                    .as_i64()
                    .unwrap()
                    .checked_add(limit)
                    .ok_or_else(|| invalid("INVALID_PAGE_OFFSET"))?
            );
        }
        if let Some(scope) = query.get("scope") {
            page["scope_digest"] = json!(digest(scope)?);
        }
        contract("HubReleasePage", &page)?;
        Ok(page)
    }
    pub async fn list_datasets(&self, query: &Value) -> Result<Value> {
        contract("HubDatasetQuery", query)?;
        let mut rows = repository::list_datasets(&self.pool, query).await?;
        let limit = query["limit"].as_u64().unwrap() as usize;
        let more = rows.len() > limit;
        rows.truncate(limit);
        let mut page = json!({"datasets": rows});
        if more {
            page["next_offset"] = json!(
                query["offset"]
                    .as_i64()
                    .unwrap()
                    .checked_add(limit as i64)
                    .ok_or_else(|| invalid("INVALID_PAGE_OFFSET"))?
            );
        }
        if let Some(scope) = query.get("scope") {
            page["scope_digest"] = json!(digest(scope)?);
        }
        Ok(page)
    }
    pub async fn list_releases(&self, query: &Value) -> Result<Value> {
        contract("HubReleaseQuery", query)?;
        let id = query["id"].as_str().unwrap();

        let offset = query["offset"].as_i64().unwrap();
        let limit = query["limit"].as_i64().unwrap();
        let mut releases = repository::list(
            &self.pool,
            query["kind"].as_str().unwrap(),
            id,
            offset,
            limit + 1,
            query.get("scope"),
        )
        .await?;
        let more = releases.len() > limit as usize;
        releases.truncate(limit as usize);
        let mut response = json!({"releases": releases});
        if more {
            response["next_offset"] = json!(
                offset
                    .checked_add(limit)
                    .ok_or_else(|| invalid("INVALID_PAGE_OFFSET"))?
            );
        }
        if let Some(scope) = query.get("scope") {
            response["scope_digest"] = json!(digest(scope)?);
        }
        Ok(response)
    }
    pub async fn open(store: &SqliteStore, root: &Path) -> Result<Self> {
        let access = uenv_common::storage::StorageAccess::service(root)
            .map_err(|e| invalid(e.to_string()))?;
        crate::infrastructure::image_storage::bind(store.pool(), &access).await?;
        Ok(Self {
            _storage_access: access,
            pool: store.pool().clone(),
            files: BlobStore::open(root)?,
            image_imports: Arc::new(Mutex::new(BTreeMap::new())),
            image_import_slots: Arc::new(Semaphore::new(16)),
        })
    }
    /// Read-only DatasetImage lookup. Accepts pinned `repo@sha256:…` or floating
    /// `repo:tag`. Floating refs prefer: exact pin after inspect when possible is
    /// done by `ensure_image`; resolve uses exact key, else unique same-repo row.
    pub async fn resolve_image(&self, request: &Value) -> Result<Value> {
        let image = request
            .get("image")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| invalid("IMAGE_REQUIRED"))?;
        let platform = request
            .get("platform")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("linux/amd64");
        if let Some(hit) = self.match_stored_image(image, platform).await? {
            return Ok(hit);
        }
        Err(HubError::NotFound {
            kind: "image",
            id: format!("{image}@{platform}"),
        })
    }

    /// Highest-confidence Hub hit for a pinned or floating image ref.
    async fn match_stored_image(&self, image_ref: &str, platform: &str) -> Result<Option<Value>> {
        if crate::infrastructure::images::is_pinned(image_ref) {
            return repository::image(&self.pool, image_ref, platform).await;
        }
        let repository = crate::infrastructure::images::repository_name(image_ref)?;
        let rows = repository::images_for_repository(&self.pool, repository, platform).await?;
        match rows.len() {
            0 => Ok(None),
            1 => Ok(rows.into_iter().next()),
            _ => {
                // Multiple digests for one repo: only exact pin is safe on resolve.
                Ok(None)
            }
        }
    }

    /// Pin floating tags if needed, reuse Hub inventory when possible, else import.
    pub async fn ensure_image(
        &self,
        request: &Value,
        config: &crate::config::ImagesConfig,
    ) -> Result<Value> {
        contract("HubImageEnsure", request)?;
        crate::infrastructure::images::validate_config(config)?;
        let image_ref = request["ref"].as_str().unwrap().trim();
        let platform = request
            .get("platform")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or(config.platform.as_str());
        if platform != config.platform {
            return Err(invalid("IMAGE_PLATFORM_MISMATCH"));
        }
        // Prefer already-stored unique same-repo mapping before network pin.
        if let Some(hit) = self.match_stored_image(image_ref, platform).await? {
            return Ok(hit);
        }
        let pinned = crate::infrastructure::images::pin_reference(config, image_ref).await?;
        if let Some(hit) = repository::image(&self.pool, &pinned, platform).await? {
            return Ok(hit);
        }
        let mut import = json!({"image": pinned});
        if let Some(storage) = request.get("storage") {
            import
                .as_object_mut()
                .unwrap()
                .insert("storage".to_owned(), storage.clone());
        }
        self.import_image(&import, config).await
    }

    pub async fn import_image(
        &self,
        request: &Value,
        config: &crate::config::ImagesConfig,
    ) -> Result<Value> {
        contract("HubImageImport", request)?;
        crate::infrastructure::images::validate_config(config)?;
        let image = request["image"].as_str().unwrap();
        let target = crate::infrastructure::images::reference(config, image)?;
        let image_lock = {
            let mut imports = self.image_imports.lock().await;
            // Weak entries prevent an ever-growing lock catalog. Registry clones
            // share this map and the transfer limit, not a global transfer lock.
            imports.retain(|_, lock| lock.strong_count() > 0);
            if let Some(lock) = imports.get(&target).and_then(Weak::upgrade) {
                lock
            } else {
                let lock = Arc::new(Mutex::new(()));
                imports.insert(target, Arc::downgrade(&lock));
                lock
            }
        };
        // Duplicate imports wait outside the transfer slots so they cannot
        // starve unrelated images. Every path still verifies Registry content.
        let _image_guard = image_lock.lock().await;
        let _slot = self
            .image_import_slots
            .acquire()
            .await
            .map_err(|_| invalid("IMAGE_IMPORT_CLOSED"))?;
        if let Some(policy) = request.get("storage") {
            let saved = repository::image(&self.pool, image, &config.platform).await?;
            let inspect = saved
                .as_ref()
                .and_then(|v| v["registry_image"].as_str())
                .unwrap_or(image);
            let size = match crate::infrastructure::images::content_bytes(inspect).await {
                Ok(size) => size,
                // Reuse mirror's recovery path when an operator/Registry has
                // removed content but the original receipt still exists.
                Err(_) if inspect != image => {
                    crate::infrastructure::images::content_bytes(image).await?
                }
                Err(error) => return Err(error),
            };
            crate::infrastructure::image_storage::reserve(
                &self.pool,
                policy,
                image,
                &config.platform,
                &crate::infrastructure::images::reference(config, image)?,
                size,
                crate::domain::models::now() as u64 * 1000,
            )
            .await?;
        }
        let result = crate::infrastructure::images::mirror(config, image).await?;
        contract("DatasetImage", &result)?;
        let result = repository::store_image(
            &self.pool,
            image,
            &config.platform,
            &result,
            request.get("storage").is_some(),
        )
        .await?;
        if let Some(policy) = request.get("storage") {
            sqlx::query("UPDATE image_storage SET state='ready' WHERE workspace_id=? AND image=? AND platform=?").bind(policy["workspace_id"].as_str().unwrap()).bind(image).bind(&config.platform).execute(&self.pool).await?;
        }
        Ok(result)
    }

    pub async fn image_storage(&self, query: &Value) -> Result<Value> {
        crate::infrastructure::image_storage::snapshot(
            &self.pool,
            query,
            crate::domain::models::now() as u64 * 1000,
        )
        .await
    }

    pub async fn record_upload(&self, hash: &str, size: u64) -> Result<()> {
        sqlx::query("INSERT INTO unified_uploads VALUES(?,?) ON CONFLICT DO NOTHING")
            .bind(hash)
            .bind(size as i64)
            .execute(&self.pool)
            .await?;
        Ok(())
    }
    async fn verify_uploads(&self, refs: &[Value]) -> Result<()> {
        for r in refs {
            contract("ArtifactRef", r)?;
            let size: Option<i64> =
                sqlx::query_scalar("SELECT size FROM unified_uploads WHERE digest=?")
                    .bind(r["digest"].as_str().unwrap())
                    .fetch_optional(&self.pool)
                    .await?;
            if size != r["size_bytes"].as_i64() {
                return Err(invalid("UPLOAD_NOT_RECORDED"));
            }
            self.files.verify(
                r["digest"].as_str().unwrap(),
                r["size_bytes"].as_u64().unwrap(),
            )?;
        }
        Ok(())
    }
    fn schemas(&self, refs: &[Value]) -> Result<ContractSchema> {
        let mut registry = ContractSchema::bundled();
        for r in refs {
            if r["size_bytes"].as_u64().unwrap() > 2 * 1024 * 1024 {
                return Err(invalid("SCHEMA_TOO_LARGE"));
            }
            let path = self.files.verify(
                r["digest"].as_str().unwrap(),
                r["size_bytes"].as_u64().unwrap(),
            )?;
            registry
                .register_extension(serde_json::from_slice(
                    &std::fs::read(path).map_err(|e| invalid(e.to_string()))?,
                )?)
                .map_err(|e| invalid(e.code))?;
        }
        Ok(registry)
    }
    pub async fn publish_package(&self, manifest: Value) -> Result<Value> {
        contract("PackageManifest", &manifest)?;
        let id = manifest["id"].as_str().unwrap();
        semver::Version::parse(manifest["version"].as_str().unwrap())
            .map_err(|_| invalid("PACKAGE_VERSION_MUST_BE_EXACT"))?;

        let mut tool_ids = BTreeSet::new();
        for tool in manifest["provided_tools"].as_array().unwrap() {
            let name = tool["entrypoint"]
                .as_str()
                .unwrap()
                .split(':')
                .next_back()
                .unwrap();
            if tool["implementation"]["id"] != format!("{id}/tools/{name}")
                || tool["implementation"]["version"] != manifest["version"]
                || !tool_ids.insert(name)
                || (tool["native"] == true && manifest["entrypoints"].get("agent").is_none())
            {
                return Err(invalid("INVALID_PUBLISHED_TOOL_IDENTITY"));
            }
        }
        let refs = package_refs(&manifest)?;
        self.verify_uploads(&refs).await?;
        let schemas = self.schemas(manifest["schemas"].as_array().unwrap())?;
        for id in manifest
            .get("task_schema")
            .into_iter()
            .chain(manifest.get("private_schema"))
            .chain(manifest["config_schemas"].as_object().unwrap().values())
            .chain(
                manifest["provided_tools"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|t| &t["config_schema"]),
            )
        {
            if !schemas.has_extension(id.as_str().unwrap()) {
                return Err(invalid("UNREGISTERED_PACKAGE_SCHEMA"));
            }
        }
        let wheels = manifest["artifacts"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|r| r["media_type"] == "application/vnd.python.wheel")
            .count();
        if wheels != 1 {
            return Err(invalid("EXACTLY_ONE_CODE_WHEEL_REQUIRED"));
        }
        repository::publish(
            &self.pool,
            "package",
            id,
            manifest["version"].as_str().unwrap(),
            &manifest,
            &[],
        )
        .await?;
        Ok(json!({"id":id,"version":manifest["version"],"digest":digest(&manifest)?}))
    }
    pub async fn package(&self, query: &Value) -> Result<Value> {
        contract("HubPackageQuery", query)?;
        let key = &query["implementation"];

        repository::get(
            &self.pool,
            "package",
            key["id"].as_str().unwrap(),
            key["version"].as_str().unwrap(),
        )
        .await
    }
    async fn dataset_package(&self, reference: &Value) -> Result<Value> {
        let package = self
            .package(&serde_json::json!({"implementation":reference}))
            .await?;
        if package["id"] != reference["id"]
            || package["version"] != reference["version"]
            || digest(&package)? != reference["digest"]
        {
            return Err(invalid("DATASET_PACKAGE_MISMATCH"));
        }
        if package["entrypoints"].get("environment").is_none() {
            return Err(invalid("DATASET_PACKAGE_ROLE_MISMATCH"));
        }
        Ok(package)
    }
    pub async fn publish_data(&self, manifest: Value) -> Result<Value> {
        contract("HubDataManifest", &manifest)?;
        for image in manifest["images"].as_array().into_iter().flatten() {
            let registered = repository::image(
                &self.pool,
                image["image"].as_str().unwrap(),
                image["platform"].as_str().unwrap(),
            )
            .await?;
            if registered.as_ref() != Some(image) {
                return Err(invalid("DATASET_IMAGE_NOT_MIRRORED"));
            }
        }

        let dataset = &manifest["dataset"];
        if dataset["revision"].as_str().unwrap().trim().is_empty() {
            return Err(invalid("FIXED_DATA_REVISION_REQUIRED"));
        }

        let package = self.dataset_package(&manifest["dataset_package"]).await?;
        let refs = data_refs(&manifest);
        self.verify_uploads(&refs).await?;
        let schema = self.schemas(manifest["schemas"].as_array().unwrap())?;
        let declared: BTreeSet<String> = manifest
            .get("artifacts")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .map(canonical)
            .collect::<Result<_>>()?;
        let task_validator = schema.validator("TaskSpec").map_err(|e| invalid(e.code))?;
        let private_validator = schema
            .validator("TypedConfig")
            .map_err(|e| invalid(e.code))?;
        let index_bytes = std::fs::read(
            self.files
                .path(manifest["execution_index"]["digest"].as_str().unwrap())?,
        )
        .map_err(|e| invalid(e.to_string()))?;
        let execution_index: Value = serde_json::from_slice(&index_bytes)?;
        let release = uenv_common::dataset_catalog::DatasetRelease {
            manifest: manifest.clone(),
            execution_index: execution_index.clone(),
        };
        let required: BTreeSet<_> = execution_index["samples"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|e| e["runtime"]["image"].as_str())
            .collect();
        let declared_images: BTreeSet<_> = manifest["images"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|e| e["image"].as_str())
            .collect();
        if required != declared_images {
            return Err(invalid("DATASET_IMAGE_COVERAGE_MISMATCH"));
        }
        let mut catalog = uenv_common::dataset_catalog::DatasetCatalog::default();
        catalog
            .insert(release, &schema)
            .map_err(|e| invalid(e.code))?;
        let mut expected_index = Vec::new();
        let mut samples = Vec::new();
        let mut names = BTreeSet::new();
        for file in manifest["files"].as_array().unwrap() {
            if file["media_type"] != "application/x-ndjson" {
                return Err(invalid("DATA_REQUIRES_JSONL"));
            }
            let path = self.files.path(file["digest"].as_str().unwrap())?;
            let mut reader = std::io::BufReader::new(
                std::fs::File::open(path).map_err(|e| invalid(e.to_string()))?,
            );
            let mut offset = 0i64;
            loop {
                let mut bytes = Vec::new();
                let n = Read::by_ref(&mut reader)
                    .take(8 * 1024 * 1024 + 1)
                    .read_until(b'\n', &mut bytes)
                    .map_err(|e| invalid(e.to_string()))?;
                if n == 0 {
                    break;
                }
                if n > 8 * 1024 * 1024 {
                    return Err(invalid("SAMPLE_TOO_LARGE"));
                }
                let row: Value = serde_json::from_slice(&bytes)?;
                validate_sample(&task_validator, &private_validator, &row, dataset)?;
                if row["task"]["input"]["schema_ref"] != package["task_schema"]
                    || row
                        .get("private_data")
                        .is_some_and(|p| p["schema_ref"] != package["private_schema"])
                {
                    return Err(invalid("DATASET_SCHEMA_MISMATCH"));
                }
                if row["task"].get("runtime").is_none() && package.get("runtime").is_some() {
                    return Err(invalid("DATASET_RUNTIME_NOT_MATERIALIZED"));
                }
                expected_index.push(
                    uenv_common::dataset_catalog::sample_entry(&row)
                        .map_err(|e| invalid(e.code))?,
                );
                for reference in sample_artifacts(&row) {
                    contract("ArtifactRef", reference)?;
                    if !declared.contains(&canonical(reference)?) {
                        return Err(invalid("UNDECLARED_SAMPLE_ARTIFACT"));
                    }
                }
                let sample_id = row["task"]["sample_id"].as_str().unwrap().to_owned();
                if !names.insert(sample_id.clone()) {
                    return Err(invalid("DUPLICATE_SAMPLE_ID"));
                }
                samples.push(repository::SampleIndex {
                    sample_id,
                    position: samples.len() as i64,
                    blob: file["digest"].as_str().unwrap().into(),
                    offset,
                    length: n as i64,
                });
                offset += n as i64;
            }
        }
        if execution_index != serde_json::json!({"samples":expected_index}) {
            return Err(invalid("DATASET_INDEX_MISMATCH"));
        }
        if samples.is_empty() {
            return Err(invalid("EMPTY_DATA_REVISION"));
        }
        repository::publish(
            &self.pool,
            "data",
            dataset["id"].as_str().unwrap(),
            &digest(dataset)?,
            &manifest,
            &samples,
        )
        .await?;
        Ok(manifest)
    }
    pub async fn data(&self, dataset: &Value) -> Result<Value> {
        contract("DatasetRef", dataset)?;
        repository::require_complete(&self.pool, dataset).await?;
        if dataset["revision"].as_str().unwrap().trim().is_empty() {
            return Err(invalid("FIXED_DATA_REVISION_REQUIRED"));
        }

        repository::get(
            &self.pool,
            "data",
            dataset["id"].as_str().unwrap(),
            &digest(dataset)?,
        )
        .await
    }
    pub async fn samples(&self, query: &Value) -> Result<Value> {
        contract("HubSampleQuery", query)?;
        let dataset = &query["dataset"];
        let manifest = self.data(dataset).await?;
        let schema = self.schemas(manifest["schemas"].as_array().unwrap())?;
        let task_validator = schema.validator("TaskSpec").map_err(|e| invalid(e.code))?;
        let private_validator = schema
            .validator("TypedConfig")
            .map_err(|e| invalid(e.code))?;
        let rows = repository::select(
            &self.pool,
            dataset["id"].as_str().unwrap(),
            &digest(dataset)?,
            query,
        )
        .await?;
        let mut output = Vec::new();
        let mut verified = BTreeSet::new();
        let mut total = 0;
        for row in rows {
            total += row.length;
            if total > 32 * 1024 * 1024 {
                return Err(invalid("SAMPLE_RESPONSE_TOO_LARGE"));
            }
            let r = manifest["files"]
                .as_array()
                .unwrap()
                .iter()
                .find(|r| r["digest"] == row.blob)
                .ok_or_else(|| invalid("INDEX_FILE_MISSING"))?;
            if verified.insert(row.blob.clone()) {
                self.files
                    .verify(&row.blob, r["size_bytes"].as_u64().unwrap())?;
            }
            let mut file = std::fs::File::open(self.files.path(&row.blob)?)
                .map_err(|e| invalid(e.to_string()))?;
            file.seek(SeekFrom::Start(row.offset as u64))
                .map_err(|e| invalid(e.to_string()))?;
            let mut bytes = vec![0; row.length as usize];
            file.read_exact(&mut bytes)
                .map_err(|e| invalid(e.to_string()))?;
            let value: Value = serde_json::from_slice(&bytes)?;
            validate_sample(&task_validator, &private_validator, &value, dataset)?;
            if value["task"]["sample_id"] != row.sample_id {
                return Err(invalid("SAMPLE_INDEX_MISMATCH"));
            }
            output.push(value);
        }
        Ok(Value::Array(output))
    }
    pub async fn file(&self, query: &Value) -> Result<PathBuf> {
        contract("HubFileQuery", query)?;
        let refs = if let Some(package) = query.get("package") {
            let manifest = self
                .package(
                    &json!({"implementation":{"id":package["id"],"version":package["version"]}}),
                )
                .await?;
            if digest(&manifest)? != package["digest"] {
                return Err(invalid("PACKAGE_DIGEST_MISMATCH"));
            }
            package_refs(&manifest)?
        } else {
            data_refs(&self.data(&query["dataset"]).await?)
        };
        let requested = &query["artifact"];
        if !refs.iter().any(|r| r == requested) {
            return Err(HubError::Forbidden("FILE_NOT_IN_RELEASE".into()));
        }
        self.files.verify(
            requested["digest"].as_str().unwrap(),
            requested["size_bytes"].as_u64().unwrap(),
        )
    }
}
fn data_refs(m: &Value) -> Vec<Value> {
    m["files"]
        .as_array()
        .unwrap()
        .iter()
        .chain(m["schemas"].as_array().unwrap())
        .chain(m.get("execution_index"))
        .chain(
            m.get("artifacts")
                .and_then(Value::as_array)
                .into_iter()
                .flatten(),
        )
        .cloned()
        .collect()
}
fn package_refs(m: &Value) -> Result<Vec<Value>> {
    let mut refs: Vec<Value> = m["artifacts"]
        .as_array()
        .unwrap()
        .iter()
        .chain(m["schemas"].as_array().unwrap())
        .chain(m.get("execution_index"))
        .cloned()
        .collect();
    for tool in m["provided_tools"].as_array().unwrap() {
        refs.push(tool["input_schema"].clone());
        if let Some(r) = tool.get("output_schema") {
            refs.push(r.clone())
        }
    }
    let mut paths = std::collections::BTreeMap::new();
    for r in &refs {
        let path = r["uri"].as_str().unwrap();
        if path.is_empty()
            || path.chars().any(char::is_control)
            || path.contains('\\')
            || path
                .split('/')
                .any(|s| s.is_empty() || s == "." || s == "..")
            || path == "manifest.json"
        {
            return Err(invalid("INVALID_PACKAGE_RELATIVE_PATH"));
        }
        if let Some(old) = paths.insert(path, r)
            && old != r
        {
            return Err(invalid("CONFLICTING_PACKAGE_FILE"));
        }
    }
    let names: Vec<_> = paths.keys().collect();
    for pair in names.windows(2) {
        if pair[1].starts_with(&format!("{}/", pair[0])) {
            return Err(invalid("PACKAGE_FILE_DIRECTORY_CONFLICT"));
        }
    }
    Ok(refs)
}
fn validate_sample(
    task_validator: &jsonschema_new::Validator,
    private_validator: &jsonschema_new::Validator,
    row: &Value,
    dataset: &Value,
) -> Result<()> {
    let object = row.as_object().ok_or_else(|| invalid("INVALID_SAMPLE"))?;
    if !object.contains_key("task") || object.keys().any(|k| k != "task" && k != "private_data") {
        return Err(invalid("INVALID_SAMPLE_FIELDS"));
    }
    task_validator
        .validate(&row["task"])
        .map_err(|_| invalid("INVALID_TASK"))?;
    if canonical(&row["task"]["dataset"])? != canonical(dataset)?
        || row["task"]["input_digest"] != digest(&row["task"]["input"])?
    {
        return Err(invalid("SAMPLE_IDENTITY_MISMATCH"));
    }
    if let Some(private) = row.get("private_data") {
        private_validator
            .validate(private)
            .map_err(|_| invalid("INVALID_PRIVATE_DATA"))?;
    }
    Ok(())
}

fn sample_artifacts(value: &Value) -> Vec<&Value> {
    let mut found = Vec::new();
    match value {
        Value::Object(map)
            if ["uri", "digest", "size_bytes", "media_type"]
                .iter()
                .all(|k| map.contains_key(*k)) =>
        {
            found.push(value)
        }
        Value::Object(map) => {
            for child in map.values() {
                found.extend(sample_artifacts(child));
            }
        }
        Value::Array(values) => {
            for child in values {
                found.extend(sample_artifacts(child));
            }
        }
        _ => (),
    }
    found
}
