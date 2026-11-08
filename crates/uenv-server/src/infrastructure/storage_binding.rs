//! Bind file maintenance to the owning Server database while holding its lock.
use uenv_common::storage::{StorageAccess, write_immutable};
use uenv_contracts::{ControlError, Result};

pub fn bind_server(access: &StorageAccess, identity: &str) -> Result<()> {
    if access.directory().join(".worker-identity").exists() {
        return Err(ControlError::new("FILE_STORE_OWNER_MISMATCH"));
    }
    let path = access.directory().join(".server-identity");
    if access.is_maintenance() {
        let stored = std::fs::read(path).map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?;
        if stored != identity.as_bytes() {
            return Err(ControlError::new("FILE_STORE_SERVER_MISMATCH"));
        }
        Ok(())
    } else {
        write_immutable(&path, identity.as_bytes())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn storage_binding_prevents_cross_database_maintenance() {
        let root = tempfile::tempdir().unwrap();
        let service = StorageAccess::service(root.path()).unwrap();
        bind_server(&service, "first").unwrap();
        assert!(bind_server(&service, "second").is_err());
        assert!(StorageAccess::maintenance(root.path()).is_err());
        drop(service);
        let maintenance = StorageAccess::maintenance(root.path()).unwrap();
        bind_server(&maintenance, "first").unwrap();
        assert_eq!(
            bind_server(&maintenance, "second").unwrap_err().code,
            "FILE_STORE_SERVER_MISMATCH"
        );
    }
}
