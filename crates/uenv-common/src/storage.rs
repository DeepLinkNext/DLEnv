//! Durable internal storage. File association and lease checks remain at Server/Hub/Worker ports.
mod access;
pub use access::StorageAccess;
mod readers;
mod upload;
use crate::ControlError;
use crate::Result;
use crate::contracts::digest_bytes;
use crate::contracts::string;
use crate::contracts::u64_field;
use crate::ports::FileStore;
pub use readers::ArtifactReaders;
use serde_json::Value;
use serde_json::json;
use std::fs;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;
use std::sync::atomic::AtomicU64;
use std::sync::atomic::Ordering;
pub use upload::FileUpload;

static NEXT_FILE: AtomicU64 = AtomicU64::new(0);
fn io_error(_: std::io::Error) -> ControlError {
    ControlError::new("STORAGE_IO_FAILED")
}

pub fn sync_directory(path: &Path) -> Result<()> {
    #[cfg(unix)]
    fs::File::open(path)
        .and_then(|f| f.sync_all())
        .map_err(io_error)?;
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

/// Install a complete immutable object; a conflicting existing object is an
/// error. Temporary files never become a reader-visible partial result.
pub fn write_immutable(path: &Path, bytes: &[u8]) -> Result<()> {
    if path.exists() {
        return if fs::read(path).map_err(io_error)? == bytes {
            Ok(())
        } else {
            Err(ControlError::new("IMMUTABLE_CONTENT_CONFLICT"))
        };
    }
    let parent = path
        .parent()
        .ok_or_else(|| ControlError::new("INVALID_STORAGE_PATH"))?;
    fs::create_dir_all(parent).map_err(io_error)?;
    let temporary = parent.join(format!(
        ".pending-{}-{}",
        std::process::id(),
        NEXT_FILE.fetch_add(1, Ordering::Relaxed)
    ));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&temporary).map_err(io_error)?;
    let result = (|| {
        file.write_all(bytes).map_err(io_error)?;
        file.sync_all().map_err(io_error)?;
        // hard_link is an atomic no-replace publish on both supported platforms.
        match fs::hard_link(&temporary, path) {
            Ok(()) => (),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                if fs::read(path).map_err(io_error)? != bytes {
                    return Err(ControlError::new("IMMUTABLE_CONTENT_CONFLICT"));
                }
            }
            Err(e) => return Err(io_error(e)),
        }
        sync_directory(parent)
    })();
    drop(file);
    let cleanup = fs::remove_file(&temporary).map_err(io_error);
    result.and(cleanup)
}

pub struct LocalFileStore {
    root: PathBuf,
    access: StorageAccess,
}
impl LocalFileStore {
    pub fn open(root: &Path) -> Result<Self> {
        Ok(StorageAccess::service(root)?.file_store())
    }

    pub fn object_exists(&self, reference: &Value) -> Result<bool> {
        self.object_path(string(reference, "digest")?)?
            .try_exists()
            .map_err(io_error)
    }

    fn object_path(&self, digest: &str) -> Result<PathBuf> {
        let hex = digest
            .strip_prefix("sha256:")
            .filter(|v| {
                v.len() == 64
                    && v.bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            })
            .ok_or_else(|| ControlError::new("INVALID_ARTIFACT_DIGEST"))?;
        Ok(self.root.join("objects").join(&hex[..2]).join(hex))
    }
}

impl FileStore for LocalFileStore {
    fn put_bytes(&mut self, content: &[u8], media_type: &str) -> Result<Value> {
        let digest = digest_bytes(content);
        write_immutable(&self.object_path(&digest)?, content)?;
        Ok(
            json!({"uri":format!("uenv-file://{digest}"),"digest":digest,
                  "size_bytes":content.len(),"media_type":media_type}),
        )
    }
    fn open_reader(&self, reference: &Value) -> Result<Box<dyn std::io::Read>> {
        use sha2::Digest;
        use sha2::Sha256;
        use std::io::Read;
        use std::io::Seek;
        use std::io::SeekFrom;
        let digest = string(reference, "digest")?;
        let uri = string(reference, "uri")?;
        if uri != format!("uenv-file://{digest}") && uri != format!("uenv-hub-file://{digest}") {
            return Err(ControlError::new("ARTIFACT_LOCATION_MISMATCH"));
        }
        let mut file = fs::File::open(self.object_path(digest)?).map_err(io_error)?;
        let expected = u64_field(reference, "size_bytes")?;
        if file.metadata().map_err(io_error)?.len() != expected {
            return Err(ControlError::new("ARTIFACT_INTEGRITY_MISMATCH"));
        }
        let mut hash = Sha256::new();
        let mut buffer = [0u8; 256 * 1024];
        let mut size = 0u64;
        loop {
            let count = file.read(&mut buffer).map_err(io_error)?;
            if count == 0 {
                break;
            }
            size += count as u64;
            if size > expected {
                return Err(ControlError::new("ARTIFACT_INTEGRITY_MISMATCH"));
            }
            hash.update(&buffer[..count]);
        }
        if size != expected || format!("sha256:{:x}", hash.finalize()) != digest {
            return Err(ControlError::new("ARTIFACT_INTEGRITY_MISMATCH"));
        }
        file.seek(SeekFrom::Start(0)).map_err(io_error)?;
        Ok(Box::new(file))
    }
    fn read(&self, reference: &Value) -> Result<Vec<u8>> {
        let mut bytes = Vec::new();
        self.open_reader(reference)?
            .read_to_end(&mut bytes)
            .map_err(io_error)?;
        Ok(bytes)
    }
}
