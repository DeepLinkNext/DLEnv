//! Bounded stream storage. Database rows authorize references; a digest alone never authorizes reads.
use crate::Result;
use crate::domain::registry::invalid;

use sha2::Digest;
use sha2::Sha256;
use std::path::Path;
use std::path::PathBuf;
use tokio::io::AsyncRead;
use tokio::io::AsyncReadExt;
use tokio::io::AsyncWriteExt;

#[derive(Clone)]
pub struct BlobStore {
    root: PathBuf,
}
struct Staging(PathBuf);
impl Drop for Staging {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}
impl BlobStore {
    pub fn open(root: &Path) -> Result<Self> {
        std::fs::create_dir_all(root).map_err(|e| invalid(e.to_string()))?;
        Ok(Self {
            root: root.canonicalize().map_err(|e| invalid(e.to_string()))?,
        })
    }
    pub fn path(&self, digest: &str) -> Result<PathBuf> {
        let hex = digest
            .strip_prefix("sha256:")
            .filter(|s| {
                s.len() == 64
                    && s.bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            })
            .ok_or_else(|| invalid("INVALID_BLOB_DIGEST"))?;
        Ok(self.root.join(hex))
    }
    pub async fn put<R: AsyncRead + Unpin>(&self, expected: &str, mut reader: R) -> Result<u64> {
        let destination = self.path(expected)?;
        let temp = Staging(
            self.root
                .join(format!(".upload-{}", rand::random::<u128>())),
        );
        let mut output = tokio::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp.0)
            .await
            .map_err(|e| invalid(e.to_string()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            output
                .set_permissions(std::fs::Permissions::from_mode(0o600))
                .await
                .map_err(|e| invalid(e.to_string()))?;
        }
        let mut hash = Sha256::new();
        let mut size = 0u64;
        let mut buffer = vec![0u8; 1024 * 1024];
        loop {
            let n = reader
                .read(&mut buffer)
                .await
                .map_err(|e| invalid(e.to_string()))?;
            if n == 0 {
                break;
            }
            size += n as u64;
            if size > 512 * 1024 * 1024 {
                return Err(invalid("BLOB_TOO_LARGE"));
            }
            hash.update(&buffer[..n]);
            output
                .write_all(&buffer[..n])
                .await
                .map_err(|e| invalid(e.to_string()))?;
        }
        if format!("sha256:{:x}", hash.finalize()) != expected {
            return Err(invalid("BLOB_DIGEST_MISMATCH"));
        }
        output
            .sync_all()
            .await
            .map_err(|e| invalid(e.to_string()))?;
        drop(output);
        match std::fs::hard_link(&temp.0, &destination) {
            Ok(()) => (),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                self.verify(expected, size)?;
            }
            Err(e) => return Err(invalid(e.to_string())),
        }
        std::fs::File::open(&self.root)
            .and_then(|f| f.sync_all())
            .map_err(|e| invalid(e.to_string()))?;
        Ok(size)
    }
    pub fn verify(&self, digest: &str, size: u64) -> Result<PathBuf> {
        let path = self.path(digest)?;
        let meta = std::fs::symlink_metadata(&path).map_err(|_| invalid("BLOB_NOT_FOUND"))?;
        if !meta.is_file() || meta.len() != size || sha256_hex_file(&path)? != digest {
            return Err(invalid("BLOB_INTEGRITY_FAILED"));
        }
        Ok(path)
    }
}

fn sha256_hex_file(path: &Path) -> Result<String> {
    use crate::HubError;
    use sha2::Digest;
    use std::io::Read;
    let mut input = std::fs::File::open(path)
        .map_err(|e| HubError::not_found("artifact bytes", format!("{}: {e}", path.display())))?;
    let mut hasher = sha2::Sha256::new();
    let mut buf = vec![0u8; 64 * 1024];
    loop {
        let n = input
            .read(&mut buf)
            .map_err(|e| HubError::Internal(format!("read {}: {e}", path.display())))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(format!("sha256:{}", hex::encode(hasher.finalize())))
}
