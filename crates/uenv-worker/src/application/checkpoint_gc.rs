//! Offline collection of registered checkpoint objects, never general CAS GC.
use super::*;
use crate::infrastructure::repository::WorkerLedger;
use std::collections::{BTreeMap, BTreeSet};
use uenv_common::storage::StorageAccess;

pub fn prune_checkpoints(database: &Path, root: &Path, apply: bool) -> Result<Value> {
    // Match daemon lock order; neither a live service nor a second maintenance
    // command can race root discovery, upload evidence or deletion.
    let access = StorageAccess::maintenance(root)?;
    let lock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(database.with_extension("lock"))
        .map_err(|_| ControlError::new("DATABASE_FAILED"))?;
    lock.try_lock()
        .map_err(|_| ControlError::new("WORKER_DATABASE_IN_USE"))?;
    let cleanup_lock = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(database.with_extension("cleanup.lock"))
        .map_err(|_| ControlError::new("DATABASE_FAILED"))?;
    cleanup_lock
        .try_lock()
        .map_err(|_| ControlError::new("WORKER_CLEANUP_IN_PROGRESS"))?;
    if !database.is_file() || !database.with_file_name("checkpoints.db").is_file() {
        return Err(ControlError::new("CHECKPOINT_MAINTENANCE_DATABASE_MISSING"));
    }
    let ledger = WorkerLedger::open(database)?;
    crate::infrastructure::storage_binding::bind_worker(&access, &ledger.storage_identity()?)?;
    let store = CheckpointStore::open(&database.with_file_name("checkpoints.db"), root)?;
    let db = store.lock()?;
    let (rows, accepted) = ledger.checkpoint_retention()?;
    let files = access.file_store();
    let schema = uenv_contracts::ContractSchema::bundled();
    let mut roots = BTreeSet::new();
    for row in rows {
        uenv_common::references::collect_references(&row, &mut roots);
        for reference in
            uenv_common::trajectory::result_references(&row["result"], &files, &schema)?
        {
            roots.insert(canonical_bytes(&reference)?);
        }
        if let Some(manifest) = row.pointer("/dispatch/plan/checkpoint_resume/manifest") {
            for reference in uenv_common::trajectory::result_references(
                &json!({"checkpoint":manifest}),
                &files,
                &schema,
            )? {
                roots.insert(canonical_bytes(&reference)?);
            }
        }
    }
    for table in ["checkpoints", "episode_operations"] {
        let column = if table == "checkpoints" {
            "manifest"
        } else {
            "result"
        };
        let mut q = db
            .prepare(&format!(
                "SELECT {column} FROM {table} WHERE {column} IS NOT NULL"
            ))
            .map_err(db_error)?;
        for raw in q
            .query_map([], |r| r.get::<_, String>(0))
            .map_err(db_error)?
        {
            let value = decode(raw.map_err(db_error)?)?;
            uenv_common::references::collect_references(&value, &mut roots);
            if table == "checkpoints" {
                for reference in uenv_common::trajectory::result_references(
                    &json!({"checkpoint":value}),
                    &files,
                    &schema,
                )? {
                    roots.insert(canonical_bytes(&reference)?);
                }
            }
            if roots.len() > 1_000_000 {
                return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
            }
        }
    }
    // A surviving resume claim must still have a checkpoint root. Missing
    // bookkeeping is not evidence that its materials are dispensable.
    let broken_claim:bool=db.query_row("SELECT EXISTS(SELECT 1 FROM resume_claims r WHERE NOT EXISTS(SELECT 1 FROM checkpoints c WHERE c.episode_id=r.episode_id AND c.epoch=r.epoch AND c.generation=r.generation))",[],|r|r.get(0)).map_err(db_error)?;
    if broken_claim {
        return Err(ControlError::new("CHECKPOINT_MAINTENANCE_INCONSISTENT"));
    }
    let mut protected = BTreeSet::new();
    for raw in roots {
        let reference: Value = serde_json::from_slice(&raw)
            .map_err(|_| ControlError::new("INVALID_ARTIFACT_REFERENCE"))?;
        files.open_reader(&reference)?; // Missing/corrupt roots abort before unlink.
        protected.insert(string(&reference, "digest")?.to_owned());
    }
    let mut registered = BTreeSet::new();
    let mut candidates = BTreeMap::new();
    let mut retained_unknown = 0usize;
    let mut missing = 0usize;
    let mut corrupt = 0usize;
    let mut q = db
        .prepare("SELECT digest,reference,kind FROM checkpoint_objects")
        .map_err(db_error)?;
    for row in q
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })
        .map_err(db_error)?
    {
        let (digest, reference, kind) = row.map_err(db_error)?;
        registered.insert(digest.clone());
        if registered.len() > 1_000_000 {
            return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
        }
        if protected.contains(&digest) {
            continue;
        }
        if !matches!(kind.as_str(), "state" | "log" | "workspace" | "chunk") {
            return Err(ControlError::new("CHECKPOINT_MAINTENANCE_UNKNOWN_KIND"));
        }
        let mut uses = db
            .prepare("SELECT episode_id,attempt_id FROM checkpoint_object_uses WHERE digest=?")
            .map_err(db_error)?;
        let users = uses
            .query_map([&digest], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?))
            })
            .map_err(db_error)?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(db_error)?;
        if users.is_empty() || users.iter().any(|user| !accepted.contains(user)) {
            retained_unknown += 1;
            continue;
        }
        let reference = decode(reference)?;
        if string(&reference, "digest")? != digest {
            return Err(ControlError::new("CHECKPOINT_MAINTENANCE_INCONSISTENT"));
        }
        if !files.object_exists(&reference)? {
            missing += 1;
            continue;
        }
        if files.open_reader(&reference).is_err() {
            corrupt += 1;
            continue;
        }
        candidates.insert(digest, (reference, kind));
    }
    // Report unregistered crash orphans without granting deletion authority.
    let mut unknown = 0usize;
    let directory = root.join("objects");
    if directory.is_dir() {
        for prefix in
            std::fs::read_dir(directory).map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?
        {
            let prefix = prefix.map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?;
            if !prefix
                .file_type()
                .map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?
                .is_dir()
            {
                return Err(ControlError::new("INVALID_STORAGE_OBJECT"));
            }
            for object in std::fs::read_dir(prefix.path())
                .map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?
            {
                let object = object.map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?;
                if !object
                    .file_type()
                    .map_err(|_| ControlError::new("STORAGE_IO_FAILED"))?
                    .is_file()
                {
                    return Err(ControlError::new("INVALID_STORAGE_OBJECT"));
                }
                if !registered.contains(&format!("sha256:{}", object.file_name().to_string_lossy()))
                {
                    unknown += 1;
                }
                if unknown + registered.len() > 1_000_000 {
                    return Err(ControlError::new("MAINTENANCE_REFERENCE_LIMIT"));
                }
            }
        }
    }
    let bytes = candidates
        .values()
        .try_fold(0u64, |n, (r, _)| {
            n.checked_add(r["size_bytes"].as_u64().unwrap_or(0))
        })
        .ok_or_else(|| ControlError::new("MAINTENANCE_SIZE_OVERFLOW"))?;
    let mut removed = 0usize;
    let mut removed_bytes = 0u64;
    if apply {
        if corrupt > 0 {
            return Err(ControlError::new("CHECKPOINT_MAINTENANCE_CORRUPT_OBJECT"));
        }
        for chunks in [false, true] {
            for (digest, (reference, kind)) in &candidates {
                if (kind == "chunk") == chunks {
                    if access.remove_object(reference)? {
                        removed += 1;
                        removed_bytes += reference["size_bytes"].as_u64().unwrap_or(0);
                    }
                    db.execute(
                        "UPDATE checkpoint_objects SET reclaimed_at_ms=? WHERE digest=?",
                        params![uenv_common::ports::SystemClock.unix_time_ms(), digest],
                    )
                    .map_err(db_error)?;
                }
            }
        }
    }
    Ok(
        json!({"applied":apply,"protected_files":protected.len(),"candidate_files":candidates.len(),"candidate_bytes":bytes,
        "unknown_objects":unknown,"unknown_delivery_files":retained_unknown,"missing_files":missing,"corrupt_files":corrupt,
        "removed_files":removed,"removed_bytes":removed_bytes}),
    )
}
