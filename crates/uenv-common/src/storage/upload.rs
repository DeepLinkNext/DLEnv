//! Bounded streaming publication; incomplete bytes never become an object.
use super::LocalFileStore;
use super::NEXT_FILE;
use super::io_error;
use super::sync_directory;
use crate::ControlError;
use crate::Result;
use crate::contracts::ContractSchema;
use crate::contracts::string;
use crate::contracts::u64_field;
use serde_json::Value;
use sha2::Digest;
use sha2::Sha256;
use std::fs::File;
use std::fs::OpenOptions;
use std::io::Read;
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::Ordering;

pub struct FileUpload {
    _access: super::StorageAccess,
    temporary: PathBuf,
    destination: PathBuf,
    file: Option<File>,
    reference: Value,
    hasher: Sha256,
    written: u64,
}
impl LocalFileStore {
    pub fn begin_upload(&self, reference: &Value) -> Result<FileUpload> {
        ContractSchema::bundled().validate_shape("ArtifactRef", reference)?;
        let digest = string(reference, "digest")?;
        let uri = string(reference, "uri")?;
        if uri != format!("uenv-file://{digest}") && uri != format!("uenv-hub-file://{digest}") {
            return Err(ControlError::new("ARTIFACT_LOCATION_MISMATCH"));
        }
        if u64_field(reference, "size_bytes")? > 1024 * 1024 * 1024 {
            return Err(ControlError::new("INPUT_FILE_TOO_LARGE"));
        }
        let destination = self.object_path(digest)?;
        let parent = destination.parent().unwrap();
        std::fs::create_dir_all(parent).map_err(io_error)?;
        let temporary = parent.join(format!(
            ".upload-{}-{}",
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
        let file = options.open(&temporary).map_err(io_error)?;
        Ok(FileUpload {
            _access: self.access.clone(),
            temporary,
            destination,
            file: Some(file),
            reference: reference.clone(),
            hasher: Sha256::new(),
            written: 0,
        })
    }
}
impl FileUpload {
    pub fn write_chunk(&mut self, bytes: &[u8]) -> Result<()> {
        if bytes.is_empty()
            || bytes.len() > 256 * 1024
            || self.written + bytes.len() as u64 > u64_field(&self.reference, "size_bytes")?
        {
            return Err(ControlError::new("INVALID_INPUT_FILE_CHUNK"));
        }
        self.file
            .as_mut()
            .unwrap()
            .write_all(bytes)
            .map_err(io_error)?;
        self.hasher.update(bytes);
        self.written += bytes.len() as u64;
        Ok(())
    }
    pub fn finish(mut self) -> Result<Value> {
        if self.written != u64_field(&self.reference, "size_bytes")?
            || format!("sha256:{:x}", self.hasher.clone().finalize())
                != string(&self.reference, "digest")?
        {
            return Err(ControlError::new("ARTIFACT_INTEGRITY_MISMATCH"));
        }
        self.file.take().unwrap().sync_all().map_err(io_error)?;
        match std::fs::hard_link(&self.temporary, &self.destination) {
            Ok(()) => (),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                // Content-addressing alone cannot make corrupted bytes trustworthy.
                let mut file = File::open(&self.destination).map_err(io_error)?;
                let mut hasher = Sha256::new();
                let mut size = 0u64;
                let mut buffer = [0u8; 256 * 1024];
                loop {
                    let count = file.read(&mut buffer).map_err(io_error)?;
                    if count == 0 {
                        break;
                    }
                    size += count as u64;
                    if size > self.written {
                        return Err(ControlError::new("IMMUTABLE_CONTENT_CONFLICT"));
                    }
                    hasher.update(&buffer[..count]);
                }
                if size != self.written
                    || format!("sha256:{:x}", hasher.finalize())
                        != string(&self.reference, "digest")?
                {
                    return Err(ControlError::new("IMMUTABLE_CONTENT_CONFLICT"));
                }
            }
            Err(e) => return Err(io_error(e)),
        }
        sync_directory(self.destination.parent().unwrap())?;
        Ok(self.reference.clone())
    }
}
impl Drop for FileUpload {
    fn drop(&mut self) {
        self.file.take();
        let _ = std::fs::remove_file(&self.temporary);
    }
}
