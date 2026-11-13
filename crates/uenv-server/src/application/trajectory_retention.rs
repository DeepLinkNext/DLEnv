//! Offline cleanup: no task, model, tool, or scorer execution.
use crate::domain::ports::EpisodeRepository;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::path::Path;
use uenv_common::storage::StorageAccess;
use uenv_common::trajectory;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::string;

pub fn prune(
    repository: &dyn EpisodeRepository,
    root: &Path,
    now: u64,
    apply: bool,
) -> Result<Value> {
    prune_inner(repository, root, now, apply, false)
}

pub fn prune_results(
    repository: &dyn EpisodeRepository,
    root: &Path,
    now: u64,
    apply: bool,
) -> Result<Value> {
    prune_inner(repository, root, now, apply, true)
}

fn prune_inner(
    repository: &dyn EpisodeRepository,
    root: &Path,
    now: u64,
    apply: bool,
    all_results: bool,
) -> Result<Value> {
    let access = StorageAccess::maintenance(root)?;
    crate::infrastructure::storage_binding::bind_server(&access, &repository.storage_identity()?)?;
    let snapshot = if all_results {
        repository.result_retention_snapshot(now)?
    } else {
        repository.retention_snapshot(now)?
    };
    let files = access.file_store();
    let schema = ContractSchema::bundled();
    let mut protected = snapshot.protected_digests;
    for checkpoint in snapshot.checkpoints {
        for reference in
            trajectory::result_references(&json!({"checkpoint":checkpoint}), &files, &schema)?
        {
            use uenv_common::ports::FileStore;
            files.open_reader(&reference)?;
            protected.insert(string(&reference, "digest")?.to_owned());
            if protected.len() > 1_000_000 {
                return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
            }
        }
    }
    let mut candidates = BTreeMap::new();
    for reference in snapshot.files {
        candidates.insert(string(&reference, "digest")?.to_owned(), reference);
    }
    let mut manifest_digests = BTreeSet::new();
    let mut expired_count = 0;
    for (identity, expired) in snapshot.trajectories {
        let reference = &identity["trajectory_ref"];
        if expired {
            expired_count += 1;
        }
        // Missing expired roots are already collected. Retained roots must exist.
        let manifest = match trajectory::read_manifest(reference, &identity, &files, &schema) {
            Ok(value) => value,
            Err(_error) if expired && !files.object_exists(reference)? => continue,
            Err(error) => return Err(error),
        };
        for file in std::iter::once(reference).chain(manifest["event_segments"].as_array().unwrap())
        {
            let digest = string(file, "digest")?.to_owned();
            if expired {
                candidates.insert(digest, file.clone());
            } else {
                protected.insert(digest);
            }
        }
        if expired {
            manifest_digests.insert(string(reference, "digest")?.to_owned());
        }
        if candidates.len() + protected.len() > 1_000_000 {
            return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
        }
    }
    candidates.retain(|digest, _| !protected.contains(digest));
    let bytes: u64 = candidates
        .values()
        .try_fold(0u64, |sum, r| {
            sum.checked_add(r["size_bytes"].as_u64().unwrap_or(0))
        })
        .ok_or_else(|| ControlError::new("MAINTENANCE_SIZE_OVERFLOW"))?;
    let count = candidates.len();
    let mut removed = 0;
    if apply {
        // Keep manifests until all candidate segments have been removed.
        // An interruption can retry discovery from the remaining manifests.
        for roots in [false, true] {
            for (digest, reference) in &candidates {
                if manifest_digests.contains(digest) == roots {
                    if access.remove_object(reference)? {
                        removed += 1;
                    }
                    // Missing objects are a completed earlier unlink, not a reason
                    // to retain a crashed reservation forever. No refund on error.
                    repository.record_reclaimed_file(reference)?;
                }
            }
        }
    }
    Ok(
        json!({"expired_trajectories":expired_count,"candidate_files":count,
        "candidate_bytes":bytes,"removed_files":removed,"applied":apply}),
    )
}
