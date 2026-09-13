//! Process-lifetime storage access. Maintenance excludes every managed service.
use super::io_error;
use super::write_immutable;
use crate::ControlError;
use crate::Result;
use std::fs;
use std::fs::File;
use std::fs::OpenOptions;
use std::path::Path;
use std::path::PathBuf;

#[derive(Clone)]
pub struct StorageAccess {
    _file: std::sync::Arc<File>,
    root: PathBuf,
    maintenance: bool,
}
impl StorageAccess {
    fn open(root: &Path, maintenance: bool) -> Result<Self> {
        fs::create_dir_all(root).map_err(io_error)?;
        let root = root.canonicalize().map_err(io_error)?;
        let mut options = OpenOptions::new();
        options.read(true).write(true).create(true).truncate(false);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let file = options
            .open(root.join(".service-access.lock"))
            .map_err(io_error)?;
        let result = if maintenance {
            file.try_lock()
        } else {
            file.try_lock_shared()
        };
        result.map_err(|_| ControlError::new("FILE_STORE_IN_USE"))?;
        Ok(Self {
            _file: std::sync::Arc::new(file),
            root,
            maintenance,
        })
    }
    pub fn service(root: &Path) -> Result<Self> {
        Self::open(root, false)
    }
    pub fn maintenance(root: &Path) -> Result<Self> {
        Self::open(root, true)
    }
    pub fn bind_server(&self, identity: &str) -> Result<()> {
        let path = self.root.join(".server-identity");
        if self.maintenance {
            if fs::read(&path).map_err(io_error)? != identity.as_bytes() {
                return Err(ControlError::new("FILE_STORE_SERVER_MISMATCH"));
            }
            Ok(())
        } else {
            write_immutable(&path, identity.as_bytes())
        }
    }
    pub fn file_store(&self) -> super::LocalFileStore {
        super::LocalFileStore {
            root: self.root.clone(),
            access: self.clone(),
        }
    }

    pub fn remove_object(&self, reference: &serde_json::Value) -> Result<bool> {
        use crate::ports::FileStore;
        if !self.maintenance {
            return Err(ControlError::new("MAINTENANCE_LOCK_REQUIRED"));
        }
        let store = self.file_store();
        let path = store.object_path(crate::contracts::string(reference, "digest")?)?;
        match fs::symlink_metadata(&path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
            Err(e) => return Err(io_error(e)),
            Ok(metadata) if !metadata.is_file() => {
                return Err(ControlError::new("INVALID_STORAGE_OBJECT"));
            }
            _ => (),
        }
        if path.canonicalize().map_err(io_error)? != path {
            return Err(ControlError::new("INVALID_STORAGE_OBJECT"));
        }
        // Verify before deleting a file named by the accepted content reference.
        drop(store.open_reader(reference)?);
        fs::remove_file(&path).map_err(io_error)?;
        super::sync_directory(path.parent().unwrap())?;
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn maintenance_requires_all_services_closed_and_correct_server() {
        let temp = tempfile::tempdir().unwrap();
        let a = StorageAccess::service(temp.path()).unwrap();
        let b = StorageAccess::service(temp.path()).unwrap();
        a.bind_server("first").unwrap();
        assert!(b.bind_server("second").is_err());
        assert!(StorageAccess::maintenance(temp.path()).is_err());
        drop(a);
        assert!(StorageAccess::maintenance(temp.path()).is_err());
        drop(b);
        let maintenance = StorageAccess::maintenance(temp.path()).unwrap();
        maintenance.bind_server("first").unwrap();
        assert!(maintenance.bind_server("second").is_err());
        assert!(StorageAccess::service(temp.path()).is_err());
    }
}
