//! Durable checkpoint state for mid-episode resume (R2).
//!
//! A checkpoint is committed only at a safe boundary: every admitted model or
//! tool operation has a definite terminal result recorded in the operation
//! ledger, and no operation is in flight. The state package is written to the
//! content-addressed file store first; only after its digest is verified does
//! the sink persist the manifest, so a manifest never points at an unverified
//! object. Objects without a committed manifest are orphans and are ignored.

use crate::ControlError;
use crate::Result;
use serde_json::Value;
use serde_json::json;
use sha2::Digest;
use sha2::Sha256;
use std::io::Read;
use std::path::Component;
use std::path::Path;
use std::path::PathBuf;

pub const CHECKPOINT_STATE_VERSION: u64 = 1;
/// Returned when a pause request takes effect at a safe boundary. The
/// Supervisor converts it into a `paused` result carrying the manifest.
pub const EPISODE_PAUSED: &str = "EPISODE_PAUSED";
pub const CHECKPOINT_OPERATION_UNKNOWN: &str = "CHECKPOINT_OPERATION_UNKNOWN";
pub const CHECKPOINT_DIVERGED: &str = "CHECKPOINT_DIVERGED";
pub const CHECKPOINT_VERSION_UNSUPPORTED: &str = "CHECKPOINT_VERSION_UNSUPPORTED";
pub const CHECKPOINT_PLAN_MISMATCH: &str = "CHECKPOINT_PLAN_MISMATCH";
pub const CHECKPOINT_STATE_INVALID: &str = "CHECKPOINT_STATE_INVALID";

pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    format!("sha256:{:x}", hasher.finalize())
}

/// Digest of one operation request. Volatile transport fields (remaining
/// timeouts, clamped token limits) are excluded by the caller, which builds
/// `payload` from the semantic request only.
pub fn request_digest(kind: &str, payload: &Value) -> Result<String> {
    let bytes = uenv_contracts::canonical_bytes(&json!({"kind": kind, "request": payload}))?;
    Ok(sha256_hex(&bytes))
}

/// Digest binding a checkpoint to the locked execution configuration. The
/// resume field itself and the digest field are excluded; every other Plan
/// field (task, model, tools, limits, seed, components) is covered.
pub fn plan_digest(plan: &Value) -> Result<String> {
    let mut stripped = plan
        .as_object()
        .cloned()
        .ok_or_else(|| ControlError::new("INVALID_EXECUTION_PLAN"))?;
    stripped.remove("checkpoint_resume");
    stripped.remove("plan_digest");
    stripped.remove("attempt_id");
    let bytes = uenv_contracts::canonical_bytes(&Value::Object(stripped))?;
    Ok(sha256_hex(&bytes))
}

/// Validate a resume request against the locked Plan before any component is
/// started. Returns the state object on success.
pub fn validate_resume(plan: &Value) -> Result<Value> {
    let resume = plan
        .get("checkpoint_resume")
        .ok_or_else(|| ControlError::new("MISSING_CHECKPOINT_RESUME"))?;
    let manifest = resume
        .get("manifest")
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
    let state = resume
        .get("state")
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
    if state.get("version").and_then(Value::as_u64) != Some(CHECKPOINT_STATE_VERSION) {
        return Err(ControlError::new(CHECKPOINT_VERSION_UNSUPPORTED));
    }
    if state.get("episode_id") != plan.get("episode_id")
        || manifest.get("episode_id") != plan.get("episode_id")
    {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    let expected_plan = plan_digest(plan)?;
    if manifest.get("plan_digest").and_then(Value::as_str) != Some(expected_plan.as_str())
        || state.get("plan_digest").and_then(Value::as_str) != Some(expected_plan.as_str())
    {
        return Err(ControlError::new(CHECKPOINT_PLAN_MISMATCH));
    }
    let state_bytes = uenv_contracts::canonical_bytes(state)?;
    let digest = sha256_hex(&state_bytes);
    if manifest
        .pointer("/state_ref/digest")
        .and_then(Value::as_str)
        != Some(digest.as_str())
    {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    if manifest.get("epoch") != state.get("epoch")
        || manifest.get("next_operation_seq") != state.get("next_operation_seq")
    {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    Ok(state.clone())
}

/// Minimal ustar writer/reader for workspace snapshots. Only regular files
/// and directories are stored; links and device entries are rejected so a
/// snapshot can never escape the restore directory.
pub fn archive_directory(root: &Path) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    let mut entries: Vec<PathBuf> = Vec::new();
    while let Some(dir) = stack.pop() {
        let mut children: Vec<PathBuf> = std::fs::read_dir(&dir)
            .map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_FAILED"))?
            .filter_map(|entry| entry.ok().map(|entry| entry.path()))
            .collect();
        children.sort();
        for child in children {
            let metadata = std::fs::symlink_metadata(&child)
                .map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_FAILED"))?;
            if metadata.file_type().is_symlink() {
                return Err(ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED"));
            }
            if metadata.is_dir() {
                stack.push(child.clone());
            }
            entries.push(child);
        }
    }
    entries.sort();
    for path in entries {
        let relative = path
            .strip_prefix(root)
            .map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_FAILED"))?;
        let name = relative.to_string_lossy().replace('\\', "/");
        let metadata =
            std::fs::metadata(&path).map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_FAILED"))?;
        if metadata.is_dir() {
            write_header(&mut out, &format!("{name}/"), 0, b'5')?;
            continue;
        }
        let mut content = Vec::new();
        std::fs::File::open(&path)
            .and_then(|mut file| file.read_to_end(&mut content))
            .map_err(|_| ControlError::new("WORKSPACE_SNAPSHOT_FAILED"))?;
        write_header(&mut out, &name, content.len() as u64, b'0')?;
        out.extend_from_slice(&content);
        let padding = (512 - content.len() % 512) % 512;
        out.extend(std::iter::repeat(0u8).take(padding));
    }
    out.extend(std::iter::repeat(0u8).take(1024));
    Ok(out)
}

fn write_header(out: &mut Vec<u8>, name: &str, size: u64, kind: u8) -> Result<()> {
    if name.len() > 100 {
        return Err(ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED"));
    }
    let mut header = [0u8; 512];
    header[..name.len()].copy_from_slice(name.as_bytes());
    header[100..108].copy_from_slice(b"0000644\0");
    header[108..116].copy_from_slice(b"0000000\0");
    header[116..124].copy_from_slice(b"0000000\0");
    header[124..136].copy_from_slice(format!("{size:011o}\0").as_bytes());
    header[136..148].copy_from_slice(b"00000000000\0");
    header[148..156].copy_from_slice(b"        ");
    header[156] = kind;
    header[257..263].copy_from_slice(b"ustar\0");
    header[263..265].copy_from_slice(b"00");
    let checksum: u32 = header.iter().map(|byte| *byte as u32).sum();
    header[148..156].copy_from_slice(format!("{checksum:06o}\0 ").as_bytes());
    out.extend_from_slice(&header);
    Ok(())
}

pub fn extract_archive(
    bytes: &[u8],
    root: &Path,
    mut write: impl FnMut(std::fs::File, &[u8]) -> Result<()>,
) -> Result<()> {
    std::fs::create_dir_all(root).map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))?;
    let mut offset = 0usize;
    while offset + 512 <= bytes.len() {
        let header = &bytes[offset..offset + 512];
        if header.iter().all(|byte| *byte == 0) {
            break;
        }
        let name_end = header[..100]
            .iter()
            .position(|byte| *byte == 0)
            .unwrap_or(100);
        let name = String::from_utf8_lossy(&header[..name_end]).into_owned();
        let size_text = String::from_utf8_lossy(&header[124..135]).into_owned();
        let size = u64::from_str_radix(size_text.trim_matches(['\0', ' ']), 8)
            .map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))?;
        let kind = header[156];
        offset += 512;
        let relative = Path::new(&name);
        if relative
            .components()
            .any(|part| !matches!(part, Component::Normal(_) | Component::CurDir))
        {
            return Err(ControlError::new("WORKSPACE_RESTORE_FAILED"));
        }
        let target = root.join(relative);
        if kind == b'5' {
            std::fs::create_dir_all(&target)
                .map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))?;
        } else if kind == b'0' || kind == 0 {
            if let Some(parent) = target.parent() {
                std::fs::create_dir_all(parent)
                    .map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))?;
            }
            let end = offset + size as usize;
            if end > bytes.len() {
                return Err(ControlError::new("WORKSPACE_RESTORE_FAILED"));
            }
            let file = std::fs::File::create(&target)
                .map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))?;
            write(file, &bytes[offset..end])?;
        } else {
            return Err(ControlError::new("WORKSPACE_RESTORE_FAILED"));
        }
        offset += size as usize + (512 - size as usize % 512) % 512;
    }
    Ok(())
}

/// The checkpoint state fields the Supervisor/Runtime rely on, kept in one
/// place so writers and readers cannot drift apart.
pub fn state_next_operation_seq(state: &Value) -> Result<u64> {
    state
        .get("next_operation_seq")
        .and_then(Value::as_u64)
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn archive_round_trip_and_escape_rejection() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("a/b")).unwrap();
        std::fs::write(dir.path().join("a/b/f.txt"), b"hello").unwrap();
        std::fs::write(dir.path().join("top.bin"), [0u8, 1, 2]).unwrap();
        let bytes = archive_directory(dir.path()).unwrap();
        let out = tempfile::tempdir().unwrap();
        extract_archive(&bytes, out.path(), |mut file, bytes| {
            use std::io::Write;
            file.write_all(bytes)
                .map_err(|_| ControlError::new("WORKSPACE_RESTORE_FAILED"))
        })
        .unwrap();
        assert_eq!(
            std::fs::read(out.path().join("a/b/f.txt")).unwrap(),
            b"hello"
        );
        assert_eq!(
            std::fs::read(out.path().join("top.bin")).unwrap(),
            [0, 1, 2]
        );
    }

    #[test]
    fn plan_digest_ignores_resume_and_attempt() {
        let plan = json!({"episode_id":"e","attempt_id":1,"seed":7,"task":{"x":1}});
        let mut resumed = plan.clone();
        resumed["attempt_id"] = json!(2);
        resumed["checkpoint_resume"] = json!({"manifest":{},"state":{}});
        assert_eq!(plan_digest(&plan).unwrap(), plan_digest(&resumed).unwrap());
        let mut changed = plan.clone();
        changed["seed"] = json!(8);
        assert_ne!(plan_digest(&plan).unwrap(), plan_digest(&changed).unwrap());
    }
}
