//! Test doubles; never enabled by production dependencies.
use crate::contracts::digest_bytes;
use crate::ports::FileStore;
use crate::{ControlError, Result};
use serde_json::Value;
use std::collections::BTreeMap;

/// In-memory implementation for reference validation, not persistent storage.
#[derive(Default)]
pub struct MemoryFileStore {
    objects: BTreeMap<String, Vec<u8>>,
}

impl FileStore for MemoryFileStore {
    fn put_bytes(&mut self, content: &[u8], media_type: &str) -> Result<Value> {
        let content_digest = digest_bytes(content);
        let uri = format!("memory://{content_digest}");
        self.objects.insert(uri.clone(), content.to_vec());
        Ok(serde_json::json!({
            "uri": uri,
            "digest": content_digest,
            "size_bytes": content.len(),
            "media_type": media_type
        }))
    }

    fn read(&self, reference: &Value) -> Result<Vec<u8>> {
        let uri = reference
            .get("uri")
            .and_then(Value::as_str)
            .ok_or_else(|| ControlError::new("INVALID_ARTIFACT_REFERENCE"))?;
        let content = self
            .objects
            .get(uri)
            .cloned()
            .ok_or_else(|| ControlError::new("ARTIFACT_NOT_FOUND"))?;
        if reference.get("digest").and_then(Value::as_str) != Some(digest_bytes(&content).as_str())
            || reference.get("size_bytes").and_then(Value::as_u64) != Some(content.len() as u64)
        {
            return Err(ControlError::new("ARTIFACT_INTEGRITY_MISMATCH"));
        }
        Ok(content)
    }
}
