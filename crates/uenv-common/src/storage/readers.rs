//! Sequential bounded RPC reads. The caller supplies the role's authorization.
use crate::ControlError;
use crate::Result;
use crate::contracts::canonical_bytes;
use crate::contracts::u64_field;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::io::Read;

type Reader = (Box<dyn Read>, u64);
#[derive(Default)]
pub struct ArtifactReaders {
    readers: BTreeMap<Vec<u8>, Reader>,
}
impl ArtifactReaders {
    pub fn read_chunk(
        &mut self,
        params: &Value,
        open: impl FnOnce(&Value) -> Result<Box<dyn Read>>,
    ) -> Result<Value> {
        if params.as_object().is_none_or(|v| {
            v.len() != 2 || !v.contains_key("artifact_ref") || !v.contains_key("offset")
        }) {
            return Err(ControlError::new("INVALID_FILE_READ_REQUEST"));
        }
        let reference = &params["artifact_ref"];
        let key = canonical_bytes(reference)?;
        let offset = u64_field(params, "offset")?;
        let size = u64_field(reference, "size_bytes")?;
        if offset > size {
            return Err(ControlError::new("INVALID_FILE_READ_OFFSET"));
        }
        if offset == 0 {
            if self.readers.len() >= 16 && !self.readers.contains_key(&key) {
                return Err(ControlError::new("FILE_READER_LIMIT"));
            }
            self.readers.insert(key.clone(), (open(reference)?, 0));
        }
        let (reader, position) = self
            .readers
            .get_mut(&key)
            .ok_or_else(|| ControlError::new("FILE_READER_NOT_OPEN"))?;
        if *position != offset {
            return Err(ControlError::new("INVALID_FILE_READ_OFFSET"));
        }
        let length = (size - offset).min(256 * 1024) as usize;
        let mut bytes = vec![0u8; length];
        reader
            .read_exact(&mut bytes)
            .map_err(|_| ControlError::new("ARTIFACT_READ_FAILED"))?;
        *position += length as u64;
        if *position == size {
            self.readers.remove(&key);
        }
        Ok(json!(bytes))
    }
}
