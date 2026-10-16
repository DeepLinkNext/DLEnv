//! Attempt-authorized file delivery; no database lock spans file or network I/O.
use super::episode_service::EpisodeApplication;
use serde_json::Value;
use std::collections::BTreeSet;
use uenv_common::ports::FileStore;
use uenv_common::storage::{FileUpload, LocalFileStore};
use uenv_contracts::{ControlError, Result, canonical_bytes, u64_field};

impl EpisodeApplication {
    fn file_dispatch(&self, worker: &str, request: &Value) -> Result<Value> {
        self.schema.validate("AttemptFileRequest", request)?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .file_dispatch(worker, request)
    }
    pub fn open_attempt_input(
        &self,
        worker: &str,
        request: &Value,
        now: u64,
    ) -> Result<Box<dyn std::io::Read>> {
        let dispatch = self.file_dispatch(worker, request)?;
        if now >= u64_field(&dispatch["lease"], "expires_at_ms")? {
            return Err(ControlError::new("LEASE_EXPIRED"));
        }
        let mut allowed = BTreeSet::new();
        uenv_common::references::collect_references(&dispatch["plan"], &mut allowed);
        if !allowed.contains(&canonical_bytes(&request["artifact_ref"])?) {
            return Err(ControlError::new("INPUT_FILE_ACCESS_DENIED"));
        }
        LocalFileStore::open(&self.files)?.open_reader(&request["artifact_ref"])
    }
    pub fn begin_attempt_upload(&self, worker: &str, request: &Value) -> Result<FileUpload> {
        self.file_dispatch(worker, request)?;
        self.repository.lock().map_err(|_|ControlError::new("DATABASE_LOCK_POISONED"))?.reserve_attempt_file(worker,request)?;
        LocalFileStore::open(&self.files)?.begin_upload(&request["artifact_ref"])
    }
    pub fn finish_attempt_upload(
        &self,
        worker: &str,
        request: &Value,
        upload: FileUpload,
    ) -> Result<()> {
        self.file_dispatch(worker, request)?;
        // Prove possession of the complete bytes before recording this attempt's
        // output grant. Cached objects and references alone are not grants.
        upload.finish()?;
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .grant_attempt_file(worker, request)?;
        Ok(())
    }

    pub(super) fn result_file_grants(&self, identity: &Value) -> Result<BTreeSet<Vec<u8>>> {
        self.repository
            .lock()
            .map_err(|_| ControlError::new("DATABASE_LOCK_POISONED"))?
            .attempt_file_references(
                uenv_contracts::string(identity, "episode_id")?,
                u64_field(identity, "attempt_id")?,
            )
    }

    pub(super) fn verify_result_files(
        &self,
        result: &Value,
        schema: &uenv_contracts::ContractSchema,
    ) -> Result<()> {
        let allowed = self.result_file_grants(result)?;
        let check = |reference: &Value| -> Result<()> {
            if !allowed.contains(&canonical_bytes(reference)?) {
                return Err(ControlError::new("RESULT_FILE_ACCESS_DENIED"));
            }
            Ok(())
        };
        let files = LocalFileStore::open(&self.files)?;
        // Check roots and segments before parsing any file contents.
        if let Some(root) = result.get("trajectory_ref") {
            check(root)?;
            let manifest = uenv_common::trajectory::read_manifest(root, result, &files, schema)?;
            for segment in manifest["event_segments"].as_array().unwrap() {
                check(segment)?;
            }
        }
        for reference in uenv_common::trajectory::result_references(result, &files, schema)? {
            check(&reference)?;
            drop(files.open_reader(&reference)?);
        }
        Ok(())
    }
}
