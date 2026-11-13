//! Bind the dedicated Worker CAS to the ledger before any file maintenance.
use uenv_common::storage::{StorageAccess, write_immutable};
use uenv_contracts::{ControlError, Result};
pub fn bind_worker(access: &StorageAccess, identity: &str) -> Result<()> {
    if access.directory().join(".server-identity").exists() {
        return Err(ControlError::new("FILE_STORE_OWNER_MISMATCH"));
    }
    let path = access.directory().join(".worker-identity");
    if access.is_maintenance() {
        let stored = std::fs::read(path)
            .map_err(|_| ControlError::new("FILE_STORE_WORKER_BINDING_MISSING"))?;
        if stored != identity.as_bytes() {
            return Err(ControlError::new("FILE_STORE_WORKER_MISMATCH"));
        }
        Ok(())
    } else {
        write_immutable(&path, identity.as_bytes())
    }
}
