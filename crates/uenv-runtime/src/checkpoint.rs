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
use std::collections::BTreeSet;
use std::io::Read;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::Component;
use std::path::Path;
use std::path::PathBuf;

pub const CHECKPOINT_STATE_VERSION: u64 = 2;
pub const CHECKPOINT_LOG_MAX_BYTES: usize = 16 * 1024 * 1024;
pub const CHECKPOINT_MAX_OPERATIONS: u64 = 16_384;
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
    if state_bytes.len() > CHECKPOINT_STATE_MAX_BYTES {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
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
    if manifest.get("workspace_snapshot_ref")
        != state.get("workspace_snapshot_ref").filter(|v| !v.is_null())
    {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    if !state.get("operation_log_ref").is_some_and(Value::is_object)
        || !state.get("replay_artifacts").is_some_and(Value::is_array)
    {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    Ok(state.clone())
}

/// A portable checkpoint contains every completed operation, in sequence.
/// The prefix is checked before importing it or granting artifact access.
pub fn validate_operations(state: &Value) -> Result<&Vec<Value>> {
    let episode = uenv_contracts::string(state, "episode_id")?;
    let count = state_next_operation_seq(state)?;
    let operations = state
        .get("operations")
        .and_then(Value::as_array)
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
    if operations.len() as u64 != count || count > CHECKPOINT_MAX_OPERATIONS {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    for (seq, op) in operations.iter().enumerate() {
        if op.get("operation_id").and_then(Value::as_str)
            != Some(format!("{episode}:op:{seq}").as_str())
            || !matches!(
                op.get("kind").and_then(Value::as_str),
                Some("model" | "tool")
            )
            || op
                .get("request_digest")
                .and_then(Value::as_str)
                .is_none_or(str::is_empty)
            || !op.get("result").is_some_and(Value::is_object)
        {
            return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
        }
    }
    Ok(operations)
}

pub fn replay_artifact_references(state: &Value) -> Result<Vec<Value>> {
    state
        .get("replay_artifacts")
        .and_then(Value::as_array)
        .cloned()
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))
}

/// Build the compact dependency list from the validated operation log. File
/// delivery can then authorize every dependency without embedding the log in
/// DispatchRequest or trusting an unrelated trajectory's retention period.
pub fn operation_artifact_references(state: &Value) -> Result<Vec<Value>> {
    let mut references = BTreeSet::new();
    for operation in validate_operations(state)? {
        references.extend(uenv_common::trajectory::event_references(
            if operation["kind"] == "model" {
                "generation"
            } else {
                "tool_result"
            },
            &operation["result"],
        ));
    }
    references
        .into_iter()
        .map(|bytes| {
            serde_json::from_slice(&bytes).map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))
        })
        .collect()
}

pub fn read_operation_log(
    state: &Value,
    files: &dyn uenv_common::ports::FileStore,
) -> Result<Value> {
    let reference = state
        .get("operation_log_ref")
        .ok_or_else(|| ControlError::new(CHECKPOINT_STATE_INVALID))?;
    if uenv_contracts::u64_field(reference, "size_bytes")? > CHECKPOINT_LOG_MAX_BYTES as u64 {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    let operations: Value = serde_json::from_slice(&files.read(reference)?)
        .map_err(|_| ControlError::new(CHECKPOINT_STATE_INVALID))?;
    let mut expanded = state.clone();
    expanded["operations"] = operations;
    validate_operations(&expanded)?;
    if operation_artifact_references(&expanded)? != replay_artifact_references(state)? {
        return Err(ControlError::new(CHECKPOINT_STATE_INVALID));
    }
    Ok(expanded)
}

/// Workspace snapshots use a bounded manifest plus fixed-size content blocks.
/// Small files share blocks; multi-GiB workspaces never become a daemon-sized
/// Vec or a single object exceeding the ordinary artifact limit.
pub const SNAPSHOT_CHUNK_BYTES: usize = 4 * 1024 * 1024;
const SNAPSHOT_MANIFEST_BYTES: usize = 16 * 1024 * 1024;
const SNAPSHOT_MAX_ENTRIES: usize = 100_000;
const SNAPSHOT_MAX_CHUNKS: usize = 4_096;
/// Leaves room for the locked Plan inside the Worker 2 MiB RPC envelope.
pub use uenv_common::validation::CHECKPOINT_STATE_MAX_BYTES;

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotEntry {
    path: String,
    kind: String,
    mode: u32,
    uid: u32,
    gid: u32,
    size: u64,
    link: Option<String>,
    mtime: i64,
    mtime_nsec: i64,
    atime: i64,
    atime_nsec: i64,
}
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct WorkspaceSnapshot {
    version: u64,
    root: SnapshotEntry,
    entries: Vec<SnapshotEntry>,
    chunks: Vec<Value>,
}
fn snapshot_error() -> ControlError {
    ControlError::new("WORKSPACE_SNAPSHOT_FAILED")
}
fn restore_error() -> ControlError {
    ControlError::new("WORKSPACE_RESTORE_FAILED")
}
fn snapshot_limit() -> ControlError {
    ControlError::new("WORKSPACE_SNAPSHOT_UNSUPPORTED")
}
fn check_snapshot_time(deadline: std::time::Instant) -> Result<()> {
    if std::time::Instant::now() >= deadline {
        Err(ControlError::new("WORKSPACE_SNAPSHOT_TIMEOUT"))
    } else {
        Ok(())
    }
}
fn encode_path(path: &Path) -> String {
    use base64::Engine;
    base64::engine::general_purpose::STANDARD.encode(path.as_os_str().as_bytes())
}
fn decode_path(value: &str) -> Result<PathBuf> {
    use base64::Engine;
    let bytes = base64::engine::general_purpose::STANDARD
        .decode(value)
        .map_err(|_| restore_error())?;
    if bytes.contains(&0) {
        return Err(restore_error());
    }
    Ok(PathBuf::from(std::ffi::OsString::from_vec(bytes)))
}
fn safe_name(path: &Path) -> Result<()> {
    if path.as_os_str().is_empty()
        || path
            .components()
            .any(|p| !matches!(p, Component::Normal(_)))
    {
        return Err(restore_error());
    }
    Ok(())
}
// ../assets/file is useful and can be checked lexically. a/link/../file
// depends on live symlink resolution and is deliberately unsupported.
fn safe_link(name: &Path, target: &Path) -> Result<()> {
    if target.as_os_str().is_empty() {
        return Err(snapshot_limit());
    }
    let mut depth = name.parent().map(|p| p.components().count()).unwrap_or(0);
    let mut normal = false;
    for part in target.components() {
        match part {
            Component::ParentDir if !normal && depth > 0 => depth -= 1,
            Component::CurDir => {}
            Component::Normal(_) => {
                normal = true;
                depth += 1;
            }
            _ => return Err(snapshot_limit()),
        }
    }
    Ok(())
}

fn require_supported_metadata(path: &Path) -> Result<()> {
    #[cfg(target_os = "linux")]
    {
        let name =
            std::ffi::CString::new(path.as_os_str().as_bytes()).map_err(|_| snapshot_limit())?;
        // ACLs are also xattrs. Refuse rather than silently removing them.
        if unsafe { libc::llistxattr(name.as_ptr(), std::ptr::null_mut(), 0) } != 0 {
            return Err(snapshot_limit());
        }
    }
    #[cfg(not(target_os = "linux"))]
    let _ = path;
    Ok(())
}

pub fn snapshot_directory(
    root: &Path,
    files: &mut dyn uenv_common::ports::FileStore,
    deadline: std::time::Instant,
) -> Result<Value> {
    require_supported_metadata(root)?;
    let root_metadata = std::fs::symlink_metadata(root).map_err(|_| snapshot_error())?;
    if !root_metadata.is_dir() {
        return Err(snapshot_limit());
    }
    let mut paths = Vec::new();
    let mut path_bytes = 0usize;
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        for entry in std::fs::read_dir(dir).map_err(|_| snapshot_error())? {
            check_snapshot_time(deadline)?;
            let path = entry.map_err(|_| snapshot_error())?.path();
            path_bytes = path_bytes
                .checked_add(path.as_os_str().as_bytes().len())
                .ok_or_else(snapshot_limit)?;
            if path_bytes > SNAPSHOT_MANIFEST_BYTES / 2 {
                return Err(snapshot_limit());
            }
            let metadata = std::fs::symlink_metadata(&path).map_err(|_| snapshot_error())?;
            if metadata.is_dir() {
                stack.push(path.clone());
            }
            paths.push(path);
            if paths.len() > SNAPSHOT_MAX_ENTRIES {
                return Err(snapshot_limit());
            }
        }
    }
    paths.sort();
    let mut snapshot = WorkspaceSnapshot {
        version: 1,
        root: SnapshotEntry {
            path: String::new(),
            kind: "directory".into(),
            mode: root_metadata.mode() & 0o7777,
            uid: root_metadata.uid(),
            gid: root_metadata.gid(),
            size: 0,
            link: None,
            mtime: root_metadata.mtime(),
            mtime_nsec: root_metadata.mtime_nsec(),
            atime: root_metadata.atime(),
            atime_nsec: root_metadata.atime_nsec(),
        },
        entries: Vec::new(),
        chunks: Vec::new(),
    };
    let mut metadata_size = 0usize;
    let mut block = Vec::with_capacity(SNAPSHOT_CHUNK_BYTES);
    let mut buffer = [0u8; 256 * 1024];
    for path in paths {
        check_snapshot_time(deadline)?;
        let metadata = std::fs::symlink_metadata(&path).map_err(|_| snapshot_error())?;
        if metadata.is_file() && metadata.nlink() > 1 {
            return Err(snapshot_limit());
        }
        require_supported_metadata(&path)?;
        let name = path.strip_prefix(root).map_err(|_| snapshot_error())?;
        let (kind, size, link) = if metadata.file_type().is_symlink() {
            let target = std::fs::read_link(&path).map_err(|_| snapshot_error())?;
            safe_link(name, &target)?;
            ("symlink", 0, Some(encode_path(&target)))
        } else if metadata.is_dir() {
            ("directory", 0, None)
        } else if metadata.is_file() {
            ("file", metadata.len(), None)
        } else {
            return Err(snapshot_limit());
        };
        let entry = SnapshotEntry {
            path: encode_path(name),
            kind: kind.into(),
            mode: metadata.permissions().mode() & 0o7777,
            uid: metadata.uid(),
            gid: metadata.gid(),
            size,
            link,
            mtime: metadata.mtime(),
            mtime_nsec: metadata.mtime_nsec(),
            atime: metadata.atime(),
            atime_nsec: metadata.atime_nsec(),
        };
        metadata_size = metadata_size
            .checked_add(
                serde_json::to_vec(&entry)
                    .map_err(|_| snapshot_error())?
                    .len(),
            )
            .ok_or_else(snapshot_limit)?;
        if metadata_size > SNAPSHOT_MANIFEST_BYTES / 2 {
            return Err(snapshot_limit());
        }
        if kind == "file" {
            let mut file = std::fs::File::open(&path).map_err(|_| snapshot_error())?;
            let mut remaining = size;
            while remaining > 0 {
                check_snapshot_time(deadline)?;
                let n = (remaining as usize)
                    .min(buffer.len())
                    .min(SNAPSHOT_CHUNK_BYTES - block.len());
                file.read_exact(&mut buffer[..n])
                    .map_err(|_| snapshot_error())?;
                block.extend_from_slice(&buffer[..n]);
                remaining -= n as u64;
                if block.len() == SNAPSHOT_CHUNK_BYTES {
                    if snapshot.chunks.len() >= SNAPSHOT_MAX_CHUNKS {
                        return Err(snapshot_limit());
                    }
                    snapshot
                        .chunks
                        .push(files.put_bytes(&block, "application/octet-stream")?);
                    block.clear();
                }
            }
            // The backend freezes all task writers. A changed size is an
            // invariant violation, never a silently truncated snapshot.
            if file.read(&mut buffer[..1]).map_err(|_| snapshot_error())? != 0 {
                return Err(snapshot_error());
            }
        }
        snapshot.entries.push(entry);
    }
    if !block.is_empty() {
        if snapshot.chunks.len() >= SNAPSHOT_MAX_CHUNKS {
            return Err(snapshot_limit());
        }
        snapshot
            .chunks
            .push(files.put_bytes(&block, "application/octet-stream")?);
    }
    let bytes = serde_json::to_vec(&snapshot).map_err(|_| snapshot_error())?;
    if bytes.len() > SNAPSHOT_MANIFEST_BYTES {
        return Err(snapshot_limit());
    }
    check_snapshot_time(deadline)?;
    let reference = files.put_bytes(&bytes, "application/vnd.uenv.workspace-snapshot+json")?;
    Ok(json!({"manifest_ref":reference,"chunks":snapshot.chunks}))
}

pub fn restore_directory(
    snapshot: &Value,
    files: &dyn uenv_common::ports::FileStore,
    root: &Path,
    deadline: std::time::Instant,
    mut write: impl FnMut(std::fs::File, &[u8]) -> Result<()>,
) -> Result<()> {
    let reference = snapshot.get("manifest_ref").ok_or_else(restore_error)?;
    if uenv_contracts::u64_field(reference, "size_bytes")? > SNAPSHOT_MANIFEST_BYTES as u64 {
        return Err(restore_error());
    }
    let stored: WorkspaceSnapshot =
        serde_json::from_slice(&files.read(reference)?).map_err(|_| restore_error())?;
    if stored.version != 1
        || stored.entries.len() > SNAPSHOT_MAX_ENTRIES
        || stored.chunks.len() > SNAPSHOT_MAX_CHUNKS
        || snapshot.get("chunks") != Some(&json!(stored.chunks))
    {
        return Err(restore_error());
    }
    if stored.root.kind != "directory"
        || !stored.root.path.is_empty()
        || stored.root.mode > 0o7777
        || stored.root.size != 0
        || stored.root.link.is_some()
        || !(0..1_000_000_000).contains(&stored.root.mtime_nsec)
        || !(0..1_000_000_000).contains(&stored.root.atime_nsec)
    {
        return Err(restore_error());
    }
    let mut names = BTreeSet::new();
    let mut links = BTreeSet::new();
    let mut directories = BTreeSet::new();
    let mut total = 0u64;
    let mut entries = Vec::new();
    for entry in stored.entries {
        check_snapshot_time(deadline)?;
        let path = decode_path(&entry.path)?;
        safe_name(&path)?;
        if !names.insert(path.clone())
            || entry.mode > 0o7777
            || !(0..1_000_000_000).contains(&entry.mtime_nsec)
            || !(0..1_000_000_000).contains(&entry.atime_nsec)
        {
            return Err(restore_error());
        }
        let link = match entry.kind.as_str() {
            "file" if entry.link.is_none() => {
                total = total.checked_add(entry.size).ok_or_else(restore_error)?;
                None
            }
            "directory" if entry.size == 0 && entry.link.is_none() => {
                directories.insert(path.clone());
                None
            }
            "symlink" if entry.size == 0 => {
                let target = decode_path(entry.link.as_deref().ok_or_else(restore_error)?)?;
                safe_link(&path, &target)?;
                links.insert(path.clone());
                Some(target)
            }
            _ => return Err(restore_error()),
        };
        entries.push((path, entry, link));
    }
    for (path, _, _) in &entries {
        if path
            .ancestors()
            .skip(1)
            .any(|p| links.contains(p) || (!p.as_os_str().is_empty() && !directories.contains(p)))
        {
            return Err(restore_error());
        }
    }
    let mut chunk_total = 0u64;
    for (index, reference) in stored.chunks.iter().enumerate() {
        check_snapshot_time(deadline)?;
        let size = uenv_contracts::u64_field(reference, "size_bytes")?;
        if size == 0
            || size > SNAPSHOT_CHUNK_BYTES as u64
            || (index + 1 < stored.chunks.len() && size != SNAPSHOT_CHUNK_BYTES as u64)
        {
            return Err(restore_error());
        }
        chunk_total = chunk_total.checked_add(size).ok_or_else(restore_error)?;
        // Verify every immutable block before changing the reset workspace.
        files.open_reader(reference)?;
    }
    if chunk_total != total {
        return Err(restore_error());
    }
    if std::fs::symlink_metadata(root).is_ok_and(|m| m.file_type().is_symlink()) {
        return Err(restore_error());
    }
    std::fs::create_dir_all(root).map_err(|_| restore_error())?;
    for entry in std::fs::read_dir(root).map_err(|_| restore_error())? {
        check_snapshot_time(deadline)?;
        let path = entry.map_err(|_| restore_error())?.path();
        if std::fs::symlink_metadata(&path)
            .map_err(|_| restore_error())?
            .is_dir()
        {
            std::fs::remove_dir_all(path)
        } else {
            std::fs::remove_file(path)
        }
        .map_err(|_| restore_error())?;
    }
    let mut chunk_index = 0;
    let mut block = Vec::new();
    let mut offset = 0;
    for (path, entry, _) in &entries {
        check_snapshot_time(deadline)?;
        let target = root.join(path);
        if let Some(parent) = target.parent() {
            std::fs::create_dir_all(parent).map_err(|_| restore_error())?;
        }
        if entry.kind == "directory" {
            std::fs::create_dir_all(&target).map_err(|_| restore_error())?;
        }
        if entry.kind == "file" {
            let file = std::fs::File::create(&target).map_err(|_| restore_error())?;
            let mut remaining = entry.size;
            while remaining > 0 {
                check_snapshot_time(deadline)?;
                if offset == block.len() {
                    block = files.read(&stored.chunks[chunk_index])?;
                    chunk_index += 1;
                    offset = 0;
                }
                let n = (remaining as usize).min(block.len() - offset);
                write(
                    file.try_clone().map_err(|_| restore_error())?,
                    &block[offset..offset + n],
                )?;
                offset += n;
                remaining -= n as u64;
            }
        }
    }
    for (path, _, link) in &entries {
        if let Some(link) = link {
            std::os::unix::fs::symlink(link, root.join(path)).map_err(|_| restore_error())?;
        }
    }
    for (path, entry, _) in entries.iter().rev() {
        apply_snapshot_metadata(&root.join(path), entry)?;
    }
    apply_snapshot_metadata(root, &stored.root)?;
    Ok(())
}

fn apply_snapshot_metadata(target: &Path, entry: &SnapshotEntry) -> Result<()> {
    let metadata = std::fs::symlink_metadata(target).map_err(|_| restore_error())?;
    if metadata.uid() != entry.uid || metadata.gid() != entry.gid {
        let name =
            std::ffi::CString::new(target.as_os_str().as_bytes()).map_err(|_| restore_error())?;
        if unsafe { libc::lchown(name.as_ptr(), entry.uid, entry.gid) } != 0 {
            return Err(restore_error());
        }
    }
    if entry.kind != "symlink" {
        std::fs::set_permissions(target, std::fs::Permissions::from_mode(entry.mode))
            .map_err(|_| restore_error())?;
    }
    let name =
        std::ffi::CString::new(target.as_os_str().as_bytes()).map_err(|_| restore_error())?;
    let times = [
        libc::timespec {
            tv_sec: entry.atime as _,
            tv_nsec: entry.atime_nsec as _,
        },
        libc::timespec {
            tv_sec: entry.mtime as _,
            tv_nsec: entry.mtime_nsec as _,
        },
    ];
    if unsafe {
        libc::utimensat(
            libc::AT_FDCWD,
            name.as_ptr(),
            times.as_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        return Err(restore_error());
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
    use uenv_common::ports::FileStore;
    use uenv_common::test_support::MemoryFileStore;
    fn deadline() -> std::time::Instant {
        std::time::Instant::now() + std::time::Duration::from_secs(10)
    }
    fn restore(snapshot: &Value, files: &dyn FileStore, root: &Path) -> Result<()> {
        restore_directory(snapshot, files, root, deadline(), |mut file, bytes| {
            use std::io::Write;
            file.write_all(bytes).map_err(|_| restore_error())
        })
    }

    #[test]
    fn archive_round_trip_and_escape_rejection() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("a/b")).unwrap();
        std::fs::write(dir.path().join("a/b/f.txt"), b"hello").unwrap();
        std::fs::write(dir.path().join("top.bin"), [0u8, 1, 2]).unwrap();
        let mut files = MemoryFileStore::default();
        let snapshot = snapshot_directory(dir.path(), &mut files, deadline()).unwrap();
        let out = tempfile::tempdir().unwrap();
        restore(&snapshot, &files, out.path()).unwrap();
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
    fn snapshot_restores_deletions_long_names_modes_and_safe_links() {
        let source = tempfile::tempdir().unwrap();
        let name = format!("{}/script", "long".repeat(30));
        std::fs::create_dir_all(source.path().join(Path::new(&name).parent().unwrap())).unwrap();
        std::fs::write(source.path().join(&name), b"#!/bin/sh\necho restored\n").unwrap();
        std::fs::set_permissions(
            source.path().join(&name),
            std::fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        std::fs::create_dir(source.path().join("links")).unwrap();
        std::os::unix::fs::symlink(format!("../{name}"), source.path().join("links/run")).unwrap();
        let mut files = MemoryFileStore::default();
        let snapshot = snapshot_directory(source.path(), &mut files, deadline()).unwrap();
        let destination = tempfile::tempdir().unwrap();
        std::fs::write(
            destination.path().join("deleted-by-tool"),
            b"reset restored this",
        )
        .unwrap();
        restore(&snapshot, &files, destination.path()).unwrap();
        assert!(!destination.path().join("deleted-by-tool").exists());
        assert_eq!(
            std::fs::metadata(destination.path().join(&name))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o755
        );
        assert_eq!(
            std::fs::read(destination.path().join("links/run")).unwrap(),
            b"#!/bin/sh\necho restored\n"
        );
        assert_eq!(
            std::fs::metadata(source.path().join(&name)).unwrap().uid(),
            std::fs::metadata(destination.path().join(&name))
                .unwrap()
                .uid()
        );
    }

    #[test]
    fn snapshots_fail_closed_for_external_links_and_corrupt_archives() {
        let source = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink("../outside", source.path().join("escape")).unwrap();
        let mut files = MemoryFileStore::default();
        assert!(snapshot_directory(source.path(), &mut files, deadline()).is_err());
        std::fs::remove_file(source.path().join("escape")).unwrap();
        std::fs::write(source.path().join("file"), b"data").unwrap();
        let mut snapshot = snapshot_directory(source.path(), &mut files, deadline()).unwrap();
        snapshot["manifest_ref"]["digest"] = json!("sha256:bad");
        let destination = tempfile::tempdir().unwrap();
        std::fs::write(destination.path().join("keep"), b"untouched").unwrap();
        assert!(restore(&snapshot, &files, destination.path()).is_err());
        assert_eq!(
            std::fs::read(destination.path().join("keep")).unwrap(),
            b"untouched"
        );
    }

    #[test]
    fn multi_block_snapshot_is_bounded_and_expired_snapshot_refuses() {
        let source = tempfile::tempdir().unwrap();
        let bytes = vec![41u8; SNAPSHOT_CHUNK_BYTES * 2 + 123];
        std::fs::write(source.path().join("large"), &bytes).unwrap();
        let mut files = MemoryFileStore::default();
        let snapshot = snapshot_directory(source.path(), &mut files, deadline()).unwrap();
        let chunks = snapshot["chunks"].as_array().unwrap();
        assert_eq!(chunks.len(), 3);
        assert!(
            chunks
                .iter()
                .all(|r| r["size_bytes"].as_u64().unwrap() <= SNAPSHOT_CHUNK_BYTES as u64)
        );
        let destination = tempfile::tempdir().unwrap();
        restore(&snapshot, &files, destination.path()).unwrap();
        assert_eq!(
            std::fs::read(destination.path().join("large")).unwrap(),
            bytes
        );
        assert_eq!(
            snapshot_directory(source.path(), &mut files, std::time::Instant::now())
                .unwrap_err()
                .code,
            "WORKSPACE_SNAPSHOT_TIMEOUT"
        );
        let mut corrupt: Value =
            serde_json::from_slice(&files.read(&snapshot["manifest_ref"]).unwrap()).unwrap();
        corrupt["entries"][0]["size"] = json!(bytes.len() + 1);
        let invalid =
            json!({"manifest_ref":files.put_json(&corrupt).unwrap(),"chunks":snapshot["chunks"]});
        std::fs::write(destination.path().join("keep"), b"untouched").unwrap();
        assert!(restore(&invalid, &files, destination.path()).is_err());
        assert!(destination.path().join("keep").exists());
    }

    #[test]
    fn snapshot_preserves_root_metadata_and_sticky_mode_but_refuses_hardlinks() {
        let source = tempfile::tempdir().unwrap();
        std::fs::set_permissions(source.path(), std::fs::Permissions::from_mode(0o750)).unwrap();
        std::fs::write(source.path().join("a"), b"content").unwrap();
        let mut files = MemoryFileStore::default();
        let snapshot = snapshot_directory(source.path(), &mut files, deadline()).unwrap();
        let expected = std::fs::metadata(source.path()).unwrap();
        let output = tempfile::tempdir().unwrap();
        restore(&snapshot, &files, output.path()).unwrap();
        let actual = std::fs::metadata(output.path()).unwrap();
        assert_eq!(actual.mode() & 0o777, 0o750);
        assert_eq!(actual.mtime(), expected.mtime());
        assert_eq!(actual.mtime_nsec(), expected.mtime_nsec());
        std::fs::hard_link(source.path().join("a"), source.path().join("b")).unwrap();
        assert_eq!(
            snapshot_directory(source.path(), &mut files, deadline())
                .unwrap_err()
                .code,
            "WORKSPACE_SNAPSHOT_UNSUPPORTED"
        );
        std::fs::remove_file(source.path().join("b")).unwrap();
        std::fs::set_permissions(
            source.path().join("a"),
            std::fs::Permissions::from_mode(0o1755),
        )
        .unwrap();
        let sticky = snapshot_directory(source.path(), &mut files, deadline()).unwrap();
        restore(&sticky, &files, output.path()).unwrap();
        assert_eq!(
            std::fs::metadata(output.path().join("a")).unwrap().mode() & 0o7777,
            0o1755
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
