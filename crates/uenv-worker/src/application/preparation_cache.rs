//! Ownership and leases for content prepared by this Worker, in its existing DB.
use super::managed_executor::RuntimeSettings;
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
};
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::{ControlError, Result};

fn db_error(_: rusqlite::Error) -> ControlError {
    ControlError::new("PREPARATION_CACHE_DATABASE_FAILED")
}
fn filesystem_error(_: std::io::Error) -> ControlError {
    ControlError::new("PREPARATION_CACHE_FILESYSTEM_FAILED")
}

pub struct PreparationCache {
    db: Mutex<Connection>,
    pins: Mutex<BTreeMap<String, usize>>,
    has_ledger: bool,
    reservations: Mutex<BTreeMap<u64, u64>>,
}
pub struct CacheLease {
    cache: Arc<PreparationCache>,
    key: String,
}
impl Drop for CacheLease {
    fn drop(&mut self) {
        let mut pins = self.cache.pins.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(count) = pins.get_mut(&self.key) {
            *count -= 1;
            if *count == 0 {
                pins.remove(&self.key);
            }
        }
    }
}
impl CacheLease {
    pub fn mark_owned(&self) -> Result<()> {
        self.cache
            .db
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .execute(
                "UPDATE preparation_cache SET owned=1 WHERE key=?",
                [&self.key],
            )
            .map_err(db_error)?;
        Ok(())
    }
}
/// A bounded preparation owns headroom until its subprocesses have stopped.
/// This is admission plus a live free-space guard, not a filesystem quota.
pub struct SpaceReservation {
    cache: Arc<PreparationCache>,
    path: PathBuf,
    pub device: u64,
    bytes: u64,
    floor: u64,
}
impl SpaceReservation {
    pub fn check(&self) -> Result<()> {
        let (_, available) = uenv_runtime::backends::storage_capacity(&self.path)?;
        let reservations = self
            .cache
            .reservations
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        if available
            < self
                .floor
                .saturating_add(*reservations.get(&self.device).unwrap_or(&0))
        {
            return Err(ControlError::new("PREPARATION_DISK_FULL"));
        }
        Ok(())
    }
}
impl Drop for SpaceReservation {
    fn drop(&mut self) {
        let mut reservations = self
            .cache
            .reservations
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        if let Some(value) = reservations.get_mut(&self.device) {
            *value = value.saturating_sub(self.bytes);
            if *value == 0 {
                reservations.remove(&self.device);
            }
        }
    }
}
impl PreparationCache {
    pub fn open(path: &Path) -> Result<Arc<Self>> {
        let db = Connection::open(path).map_err(db_error)?;
        db.busy_timeout(std::time::Duration::from_secs(5))
            .map_err(db_error)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS preparation_cache(key TEXT PRIMARY KEY,resource TEXT NOT NULL,owned INTEGER NOT NULL,bytes INTEGER NOT NULL DEFAULT 0,last_used_ms INTEGER NOT NULL);").map_err(db_error)?;
        let has_executions:bool=db.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions')",[],|r|r.get(0)).map_err(db_error)?;
        Ok(Arc::new(Self {
            db: Mutex::new(db),
            pins: Mutex::new(BTreeMap::new()),
            has_ledger: has_executions,
            reservations: Mutex::new(BTreeMap::new()),
        }))
    }
    pub fn has_space(&self, settings: &RuntimeSettings, path: &Path) -> Result<bool> {
        let (device, available) = uenv_runtime::backends::storage_capacity(path)?;
        let held = *self
            .reservations
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?
            .get(&device)
            .unwrap_or(&0);
        Ok(available
            >= settings
                .preparation
                .min_free_bytes
                .saturating_add(held)
                .saturating_add(settings.preparation.reserve_bytes_per_preparation))
    }
    pub fn reserve(
        self: &Arc<Self>,
        settings: &RuntimeSettings,
        path: &Path,
    ) -> Result<SpaceReservation> {
        self.collect_for_space(settings, Some(path))?;
        let (device, available) = uenv_runtime::backends::storage_capacity(path)?;
        let mut reservations = self
            .reservations
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        let held = reservations.entry(device).or_default();
        let bytes = settings.preparation.reserve_bytes_per_preparation;
        if available
            < settings
                .preparation
                .min_free_bytes
                .saturating_add(*held)
                .saturating_add(bytes)
        {
            return Err(ControlError::new("PREPARATION_DISK_FULL"));
        }
        *held = held.saturating_add(bytes);
        Ok(SpaceReservation {
            cache: self.clone(),
            path: path.to_owned(),
            device,
            bytes,
            floor: settings.preparation.min_free_bytes,
        })
    }
    fn pin(self: &Arc<Self>, resource: Value, owned: bool) -> Result<CacheLease> {
        let key = uenv_contracts::digest(&resource)?;
        // Lock order is always pins, then database. GC cannot cross admission.
        let mut pins = self
            .pins
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        self.db.lock().map_err(|_|ControlError::new("PREPARATION_LOCK_POISONED"))?
            .execute("INSERT INTO preparation_cache(key,resource,owned,last_used_ms) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET last_used_ms=excluded.last_used_ms",
                params![key,resource.to_string(),owned,SystemClock.unix_time_ms()]).map_err(db_error)?;
        *pins.entry(key.clone()).or_default() += 1;
        Ok(CacheLease {
            cache: self.clone(),
            key,
        })
    }
    pub fn publications(
        self: &Arc<Self>,
        settings: &RuntimeSettings,
        selection: &Value,
    ) -> Result<Vec<CacheLease>> {
        let mut leases = Vec::new();
        for component in [selection.get("dataset_package"), selection.get("agent")]
            .into_iter()
            .flatten()
            .chain(selection["tools"].as_array().into_iter().flatten())
        {
            let resource = json!({"kind":"package","digest":component["digest"]});
            let path = cache_path(&settings.platform_rootfs, &resource)?;
            leases.push(self.pin(resource, !path.exists())?);
        }
        if let Some(dataset) = selection.get("dataset") {
            let resource = json!({"kind":"dataset","dataset":dataset["dataset"]});
            let path = cache_path(&settings.platform_rootfs, &resource)?;
            leases.push(self.pin(resource, !path.exists())?);
        }
        Ok(leases)
    }
    pub fn image(
        self: &Arc<Self>,
        engine: &uenv_runtime::backends::Engine,
        target: &uenv_runtime::images::PreparedImage,
    ) -> Result<CacheLease> {
        self.pin(json!({"kind":"image","engine":uenv_runtime::images::store_identity(engine)?,"backend_id":target.backend_id,"image":target.image,"registry_image":target.registry_image}),false)
    }
    pub fn collect(&self, settings: &RuntimeSettings) -> Result<()> {
        self.collect_for_space(settings, Some(&settings.platform_rootfs))
    }
    fn collect_for_space(&self, settings: &RuntimeSettings, storage: Option<&Path>) -> Result<()> {
        let pins = self
            .pins
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        let db = self
            .db
            .lock()
            .map_err(|_| ControlError::new("PREPARATION_LOCK_POISONED"))?;
        // After a crash, original attempts may still own companion images. Keep
        // prior content until their existing cleanup protocol confirms release.
        if self.has_ledger {
            // Recovery and deferred cleanup outlive an in-memory snapshot lease.
            // The existing cleanup ledger is the authority for their release.
            let active:bool=db.query_row("SELECT EXISTS(SELECT 1 FROM executions e LEFT JOIN resource_cleanup c ON c.episode_id=e.episode_id AND c.attempt_id=e.attempt_id WHERE e.result IS NULL OR (json_extract(e.result,'$.cleanup_status')<>'completed' AND COALESCE(c.completed,0)=0))",[],|r|r.get(0)).map_err(db_error)?;
            if active {
                return Ok(());
            }
        }
        let rows:Vec<(String,String,bool,u64)>=db.prepare("SELECT key,resource,owned,last_used_ms FROM preparation_cache ORDER BY last_used_ms,key").map_err(db_error)?
            .query_map([],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
        let mut objects = Vec::new();
        let mut bytes = 0u64;
        let mut images = 0usize;
        for (key, raw, owned, last) in rows {
            if !owned {
                continue;
            }
            let resource: Value = serde_json::from_str(&raw)
                .map_err(|_| ControlError::new("PREPARATION_CACHE_CORRUPT"))?;
            let size = if resource["kind"] == "image" {
                images += 1;
                0
            } else {
                directory_size(&cache_path(&settings.platform_rootfs, &resource)?)?
            };
            bytes = bytes.saturating_add(size);
            db.execute(
                "UPDATE preparation_cache SET bytes=? WHERE key=?",
                params![size, key],
            )
            .map_err(db_error)?;
            objects.push((key, resource, last, size));
        }
        let now = SystemClock.unix_time_ms();
        for (key, resource, last, size) in objects {
            if pins.contains_key(&key) {
                continue;
            }
            let is_image = resource["kind"] == "image";
            let expired = now.saturating_sub(last) >= settings.preparation.cache_retention_ms;
            let pressure = storage
                .map(|path| self.has_space(settings, path))
                .transpose()?
                .is_some_and(|space| !space);
            if !expired
                && !pressure
                && (if is_image {
                    images <= settings.preparation.max_cached_images
                } else {
                    bytes <= settings.preparation.max_package_bytes
                })
            {
                continue;
            }
            if is_image {
                let engine = super::runtime_resources::engine(
                    settings,
                    &json!({"backend":{"implementation":{"id":resource["backend_id"]}}}),
                )?;
                if resource["engine"] != uenv_runtime::images::store_identity(&engine)? {
                    continue;
                }
                // Runtime owns engine commands; no global prune or forced removal.
                if uenv_runtime::images::remove(
                    &engine,
                    uenv_contracts::string(&resource, "image")?,
                    resource["registry_image"].as_str(),
                    10000,
                )
                .is_err()
                {
                    continue;
                }
                images = images.saturating_sub(1);
            } else {
                let path = cache_path(&settings.platform_rootfs, &resource)?;
                if path.exists() {
                    std::fs::remove_dir_all(&path).map_err(filesystem_error)?;
                }
                bytes = bytes.saturating_sub(size);
            }
            db.execute("DELETE FROM preparation_cache WHERE key=?", [key])
                .map_err(db_error)?;
        }
        if bytes > settings.preparation.max_package_bytes
            || images > settings.preparation.max_cached_images
        {
            return Err(ControlError::new("PREPARATION_CACHE_FULL"));
        }
        Ok(())
    }
}

fn cache_path(root: &Path, resource: &Value) -> Result<PathBuf> {
    let (kind, hash) = if resource["kind"] == "package" {
        (
            "packages",
            uenv_contracts::string(resource, "digest")?
                .trim_start_matches("sha256:")
                .to_owned(),
        )
    } else if resource["kind"] == "dataset" {
        (
            "datasets",
            uenv_contracts::digest(&resource["dataset"])?[7..].to_owned(),
        )
    } else {
        return Err(ControlError::new("INVALID_CACHE_OBJECT"));
    };
    if hash.len() != 64
        || !hash
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(ControlError::new("INVALID_CACHE_OBJECT"));
    }
    let directory = root.join(kind);
    let path = directory.join(hash);
    if directory.is_symlink() || path.is_symlink() {
        return Err(ControlError::new("CACHE_PATH_ESCAPE"));
    }
    Ok(path)
}
fn directory_size(path: &Path) -> Result<u64> {
    if !path.exists() {
        return Ok(0);
    }
    let mut size = 0u64;
    for entry in std::fs::read_dir(path).map_err(filesystem_error)? {
        let entry = entry.map_err(filesystem_error)?;
        let kind = entry.file_type().map_err(filesystem_error)?;
        if kind.is_symlink() {
            return Err(ControlError::new("CACHE_PATH_ESCAPE"));
        }
        size = size.saturating_add(if kind.is_dir() {
            directory_size(&entry.path())?
        } else {
            entry.metadata().map_err(filesystem_error)?.len()
        });
    }
    Ok(size)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn settings(root: &Path) -> RuntimeSettings {
        let mut value:RuntimeSettings=serde_json::from_value(json!({"python":"python3","role_python":"/opt/uenv/python","platform_rootfs":root,"session_directory":root.join("sessions"),"process_profiles":{}})).unwrap();
        value.preparation.max_package_bytes = 8;
        value.preparation.cache_retention_ms = 1;
        value
    }
    #[test]
    fn storage_admission_is_shared_and_released_on_drop() {
        let root = tempfile::tempdir().unwrap();
        let cache = PreparationCache::open(&root.path().join("cache.db")).unwrap();
        let mut settings = settings(root.path());
        settings.preparation.min_free_bytes = 0;
        let (_, free) = uenv_runtime::backends::storage_capacity(root.path()).unwrap();
        assert!(free > 1024);
        // Leave headroom for ordinary free-space changes between live probes.
        // Two reservations still exceed capacity by a substantial margin.
        settings.preparation.reserve_bytes_per_preparation = free / 4 * 3;
        let first = cache.reserve(&settings, root.path()).unwrap();
        assert!(cache.reserve(&settings, root.path()).is_err());
        drop(first);
        assert!(cache.reserve(&settings, root.path()).is_ok());
        settings.preparation.min_free_bytes = u64::MAX;
        assert!(cache.reserve(&settings, root.path()).is_err());
    }
    fn package() -> Value {
        json!({"kind":"package","digest":format!("sha256:{}","a".repeat(64))})
    }
    fn materialize(root: &Path) -> PathBuf {
        let path = cache_path(root, &package()).unwrap();
        std::fs::create_dir_all(&path).unwrap();
        std::fs::write(path.join("payload"), [0u8; 16]).unwrap();
        path
    }
    #[test]
    fn leases_protect_owned_objects_and_foreign_objects_are_never_reclaimed() {
        let root = tempfile::tempdir().unwrap();
        let settings = settings(root.path());
        let cache = PreparationCache::open(&root.path().join("worker.db")).unwrap();
        let lease = cache.pin(package(), true).unwrap();
        let path = materialize(root.path());
        assert_eq!(
            cache.collect(&settings).unwrap_err().code,
            "PREPARATION_CACHE_FULL"
        );
        assert!(path.exists());
        drop(lease);
        cache.collect(&settings).unwrap();
        assert!(!path.exists());
        let path = materialize(root.path());
        let lease = cache.pin(package(), false).unwrap();
        drop(lease);
        cache.collect(&settings).unwrap();
        assert!(path.exists());
    }
    #[test]
    fn persisted_cleanup_authority_protects_objects_across_restart() {
        let root = tempfile::tempdir().unwrap();
        let database = root.path().join("worker.db");
        let db = Connection::open(&database).unwrap();
        db.execute_batch(r#"CREATE TABLE executions(episode_id TEXT,attempt_id INTEGER,result TEXT);CREATE TABLE resource_cleanup(episode_id TEXT,attempt_id INTEGER,completed INTEGER);INSERT INTO executions VALUES('old',1,'{"cleanup_status":"failed"}');"#).unwrap();
        let cache = PreparationCache::open(&database).unwrap();
        let lease = cache.pin(package(), true).unwrap();
        let path = materialize(root.path());
        drop(lease);
        cache.collect(&settings(root.path())).unwrap();
        assert!(path.exists());
        db.execute("INSERT INTO resource_cleanup VALUES('old',1,1)", [])
            .unwrap();
        cache.collect(&settings(root.path())).unwrap();
        assert!(!path.exists());
    }
}
