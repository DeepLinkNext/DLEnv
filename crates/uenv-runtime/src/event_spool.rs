//! Worker-owned durable attempt journal and recovery reservations.
use serde_json::Value;
use serde_json::json;
use std::fs;
use std::fs::OpenOptions;
use std::path::Path;
use std::path::PathBuf;
use uenv_common::storage::sync_directory;
use uenv_common::storage::write_immutable;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;
use uenv_contracts::digest_bytes;
use uenv_contracts::u64_field;
fn io_error(_: std::io::Error) -> ControlError {
    ControlError::new("STORAGE_IO_FAILED")
}
/// One durable journal per attempt. Failed reservations are not re-used;
/// payloads are immutable and recovery preserves the original sequence gaps.
pub struct EventSpool {
    root: PathBuf,
    identity: Value,
}
impl EventSpool {
    /// Called only for a durable Worker ACK; authoritative objects are separate.
    pub fn clear_acknowledged(root: &Path, plan: &Value) -> Result<()> {
        let identity = canonical_bytes(&json!([
            plan["run_id"],
            plan["episode_id"],
            plan["attempt_id"]
        ]))?;
        if !root.try_exists().map_err(io_error)? {
            return Ok(());
        }
        let name = digest_bytes(&identity).replace(':', "-");
        let expected_plan = canonical_bytes(&json!({
            "plan_digest":plan["plan_digest"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"]
        }))?;
        let mut journals = Vec::new();
        for entry in fs::read_dir(root).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            let entry_name = entry.file_name();
            let entry_name = entry_name.to_string_lossy();
            if entry_name == name || is_resume_archive(&entry_name, &name) {
                // Validate every selected directory before deleting anything.
                // The canonical journal may already be absent after a crash
                // during cleanup; plan-owned archives must remain reclaimable.
                let paths = Self::acknowledged_paths(&entry.path(), &identity, &expected_plan)?;
                journals.push((entry.path(), paths));
            }
        }
        for (directory, paths) in journals {
            for path in paths {
                if matches!(
                    path.file_name().and_then(|n| n.to_str()),
                    Some("plan.json" | "identity.json")
                ) {
                    // Keep ownership evidence durable until all preceding
                    // payload removals have reached the directory.
                    sync_directory(&directory)?;
                }
                fs::remove_file(path).map_err(io_error)?;
            }
            fs::remove_dir(&directory).map_err(io_error)?;
        }
        sync_directory(root)
    }

    fn acknowledged_paths(
        directory: &Path,
        identity: &[u8],
        expected_plan: &[u8],
    ) -> Result<Vec<PathBuf>> {
        if directory.canonicalize().map_err(io_error)? != directory || !directory.is_dir() {
            return Err(ControlError::new("INVALID_SPOOL_CLEANUP_PATH"));
        }
        let mut paths = Vec::new();
        for entry in fs::read_dir(directory).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            if !entry.file_type().map_err(io_error)?.is_file() {
                return Err(ControlError::new("UNEXPECTED_SPOOL_ENTRY"));
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            let numbered = is_numbered_record(&name);
            let pending = name.strip_prefix(".pending-").is_some_and(|s| {
                s.split_once('-').is_some_and(|(a, b)| {
                    !a.is_empty()
                        && !b.is_empty()
                        && a.bytes().chain(b.bytes()).all(|c| c.is_ascii_digit())
                })
            });
            if !numbered
                && !pending
                && !matches!(
                    name.as_str(),
                    "identity.json" | "plan.json" | "completion.json"
                )
            {
                return Err(ControlError::new("UNEXPECTED_SPOOL_ENTRY"));
            }
            paths.push(entry.path());
        }
        // An empty directory can remain if a crash occurred just before rmdir.
        if !paths.is_empty() {
            if fs::read(directory.join("identity.json")).map_err(io_error)? != identity {
                return Err(ControlError::new("SPOOL_IDENTITY_MISMATCH"));
            }
            let record = directory.join("plan.json");
            if record.exists() {
                if fs::read(record).map_err(io_error)? != expected_plan {
                    return Err(ControlError::new("SPOOL_PLAN_MISMATCH"));
                }
            } else if paths.len() != 1 {
                return Err(ControlError::new("SPOOL_PLAN_MISSING"));
            }
        }
        paths.sort_by_key(|p| match p.file_name().and_then(|n| n.to_str()) {
            Some("identity.json") => 2,
            Some("plan.json") => 1,
            _ => 0,
        });
        Ok(paths)
    }

    /// Rotate a crashed attempt's journal out of its canonical directory
    /// before a fenced checkpoint resume starts a fresh trajectory under
    /// the same attempt identity. The archived journal stays on disk as
    /// evidence and recovery of the latest usage watermark until ACK. Even
    /// an unfilled event reservation occupies its sequence and must rotate.
    pub fn archive_existing(root: &Path, plan: &Value) -> Result<()> {
        let identity = canonical_bytes(&json!([
            plan["run_id"],
            plan["episode_id"],
            plan["attempt_id"]
        ]))?;
        let directory = root.join(digest_bytes(&identity).replace(':', "-"));
        if !directory.try_exists().map_err(io_error)? {
            return Ok(());
        }
        let mut occupied = false;
        for entry in fs::read_dir(&directory).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            if is_numbered_record(&entry.file_name().to_string_lossy()) {
                occupied = true;
                break;
            }
        }
        if !occupied {
            return Ok(());
        }
        let name = directory
            .file_name()
            .ok_or_else(|| ControlError::new("INVALID_SPOOL_CLEANUP_PATH"))?
            .to_string_lossy()
            .into_owned();
        let mut target = root.join(format!("{name}.pre-resume"));
        let mut counter = 2;
        while target.try_exists().map_err(io_error)? {
            target = root.join(format!("{name}.pre-resume-{counter}"));
            counter += 1;
        }
        fs::rename(&directory, &target).map_err(io_error)?;
        sync_directory(root)
    }

    pub fn open(root: &Path, plan: &Value) -> Result<Self> {
        let identity = canonical_bytes(&json!([
            plan["run_id"],
            plan["episode_id"],
            plan["attempt_id"]
        ]))?;
        let directory = root.join(digest_bytes(&identity).replace(':', "-"));
        fs::create_dir_all(&directory).map_err(io_error)?;
        write_immutable(&directory.join("identity.json"), &identity)?;
        write_immutable(
            &directory.join("plan.json"),
            &canonical_bytes(
                &json!({"plan_digest":plan["plan_digest"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"]}),
            )?,
        )?;
        Ok(Self {
            root: directory,
            identity: json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"dataset":plan["task"]["dataset"],"sample_id":plan["task"]["sample_id"]}),
        })
    }
    pub fn reserve(&mut self, sequence: u64) -> Result<()> {
        let path = self.root.join(format!("{sequence:020}.reserved"));
        let f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .map_err(io_error)?;
        f.sync_all().map_err(io_error)?;
        sync_directory(&self.root)
    }
    pub fn append(&mut self, event: &Value) -> Result<()> {
        self.validate_event(event, u64_field(event, "sequence")?)?;
        write_immutable(
            &self
                .root
                .join(format!("{:020}.json", u64_field(event, "sequence")?)),
            &canonical_bytes(event)?,
        )
    }
    fn validate_event(&self, event: &Value, sequence: u64) -> Result<()> {
        if u64_field(event, "sequence")? != sequence
            || ["run_id", "episode_id", "attempt_id", "dataset", "sample_id"]
                .iter()
                .any(|k| event[*k] != self.identity[*k])
            || !self.root.join(format!("{sequence:020}.reserved")).is_file()
        {
            return Err(ControlError::new("INVALID_SPOOL_EVENT"));
        }
        Ok(())
    }
    /// Transaction preparation record: same result fields, before its trajectory reference exists.
    pub fn prepare_result(&self, result: &Value, complete: bool) -> Result<()> {
        write_immutable(
            &self.root.join("completion.json"),
            &canonical_bytes(&json!({
                "result":result,"trajectory_status":if complete {"final_complete"} else {"final_partial"}
            }))?,
        )
    }
    pub fn prepared_result(&self) -> Result<Option<Value>> {
        let path = self.root.join("completion.json");
        if !path.exists() {
            return Ok(None);
        }
        Ok(Some(
            serde_json::from_slice(&fs::read(path).map_err(io_error)?)
                .map_err(|_| ControlError::new("INVALID_PREPARED_RESULT"))?,
        ))
    }

    pub fn recover(&self) -> Result<(Vec<Value>, u64)> {
        let mut events = Vec::new();
        let mut next = 0;
        for entry in fs::read_dir(&self.root).map_err(io_error)? {
            let path = entry.map_err(io_error)?.path();
            if let Some(stem) = path
                .file_stem()
                .and_then(|s| s.to_str())
                .and_then(|s| s.parse::<u64>().ok())
            {
                next = next.max(
                    stem.checked_add(1)
                        .ok_or_else(|| ControlError::new("SEQUENCE_OVERFLOW"))?,
                );
                if path.extension().is_some_and(|e| e == "json") {
                    let event = serde_json::from_slice::<Value>(&fs::read(path).map_err(io_error)?)
                        .map_err(|_| ControlError::new("INVALID_SPOOL_EVENT"))?;
                    self.validate_event(&event, stem)?;
                    events.push(event);
                }
            }
        }
        events.sort_by_key(|v| v["sequence"].as_u64());
        Ok((events, next))
    }

    /// Internal reservation record, not a second public trajectory format.
    /// If an operation has no completion record after restart, retain its
    /// conservative reservation instead of resetting the episode's budget.
    pub fn reserve_usage(&self, usage: &Value) -> Result<()> {
        let index = fs::read_dir(&self.root)
            .map_err(io_error)?
            .filter_map(|e| e.ok())
            .filter(|e| e.path().extension().is_some_and(|s| s == "usage"))
            .count();
        write_immutable(
            &self.root.join(format!("{index:020}.usage")),
            &canonical_bytes(usage)?,
        )
    }
    pub fn recovered_usage(&self, initial: &Value) -> Result<Value> {
        let mut usage = recovered_directory_usage(&self.root, initial)?;
        let parent = self
            .root
            .parent()
            .ok_or_else(|| ControlError::new("INVALID_SPOOL_USAGE"))?;
        let name = self
            .root
            .file_name()
            .and_then(|s| s.to_str())
            .ok_or_else(|| ControlError::new("INVALID_SPOOL_USAGE"))?;
        let identity = fs::read(self.root.join("identity.json")).map_err(io_error)?;
        let plan = fs::read(self.root.join("plan.json")).map_err(io_error)?;
        // Rotation can crash before the fresh journal records its carry-in.
        // Verify only this attempt's archives and use each journal's *last*
        // usage record: an earlier token reservation may already be settled.
        for entry in fs::read_dir(parent).map_err(io_error)? {
            let entry = entry.map_err(io_error)?;
            let entry_name = entry.file_name();
            let entry_name = entry_name.to_string_lossy();
            if !is_resume_archive(&entry_name, name) {
                continue;
            }
            if !entry.file_type().map_err(io_error)?.is_dir() {
                return Err(ControlError::new("INVALID_SPOOL_USAGE"));
            }
            let directory = entry.path();
            if fs::read(directory.join("identity.json")).map_err(io_error)? != identity
                || fs::read(directory.join("plan.json")).map_err(io_error)? != plan
            {
                return Err(ControlError::new("SPOOL_PLAN_MISMATCH"));
            }
            usage = recovered_directory_usage(&directory, &usage)?;
        }
        Ok(usage)
    }
}

fn is_numbered_record(name: &str) -> bool {
    name.split_once('.').is_some_and(|(stem, ext)| {
        stem.len() == 20
            && stem.bytes().all(|b| b.is_ascii_digit())
            && matches!(ext, "json" | "reserved" | "usage")
    })
}

fn is_resume_archive(name: &str, canonical_name: &str) -> bool {
    let prefix = format!("{canonical_name}.pre-resume");
    name == prefix
        || name
            .strip_prefix(&format!("{prefix}-"))
            .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
}

fn recovered_directory_usage(directory: &Path, initial: &Value) -> Result<Value> {
    let mut usage = initial.clone();
    let mut records = fs::read_dir(directory)
        .map_err(io_error)?
        .map(|e| e.map(|e| e.path()).map_err(io_error))
        .collect::<Result<Vec<_>>>()?;
    records.sort();
    if let Some(path) = records
        .iter()
        .rev()
        .find(|p| p.extension().is_some_and(|s| s == "usage"))
    {
        let value: Value = serde_json::from_slice(&fs::read(path).map_err(io_error)?)
            .map_err(|_| ControlError::new("INVALID_SPOOL_USAGE"))?;
        for key in ["generation_count", "tool_call_count", "output_token_count"] {
            usage[key] = json!(u64_field(&usage, key)?.max(u64_field(&value, key)?));
        }
    }
    Ok(usage)
}

#[cfg(test)]
mod spool_cleanup_tests {
    use super::*;
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    #[test]
    fn resume_usage_survives_rotation_gap_and_uses_latest_settled_record() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap().join("spool");
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,"plan_digest":"p",
            "task":{"sample_id":"t","dataset":{"id":"d","revision":"v","split":"test","subset":""}}});
        let usage = |generations, tokens| json!({"generation_count":generations,"tool_call_count":0,"output_token_count":tokens});
        let mut spool = EventSpool::open(&root, &plan).unwrap();
        spool.reserve(0).unwrap();
        spool.append(&json!({"run_id":"r","episode_id":"e","attempt_id":1,"sample_id":"t","dataset":plan["task"]["dataset"],"sequence":0})).unwrap();
        spool.reserve_usage(&usage(1, 1024)).unwrap();
        spool.reserve_usage(&usage(1, 3)).unwrap(); // Confirmed call settled its reservation.
        EventSpool::archive_existing(&root, &plan).unwrap();
        // Simulate another process death immediately after rotation, before
        // any new trajectory/usage record can be written.
        let fresh = EventSpool::open(&root, &plan).unwrap();
        assert_eq!(fresh.recovered_usage(&usage(0, 0)).unwrap(), usage(1, 3));
        fresh.reserve_usage(&usage(2, 1027)).unwrap(); // Next call has no response.
        assert_eq!(fresh.recovered_usage(&usage(1, 3)).unwrap(), usage(2, 1027));
        drop(fresh);
        let reopened = EventSpool::open(&root, &plan).unwrap();
        assert_eq!(
            reopened.recovered_usage(&usage(0, 0)).unwrap(),
            usage(2, 1027)
        );
    }

    #[test]
    fn acknowledged_spool_cleanup_verifies_owner_and_keeps_objects() {
        let temp = tempfile::tempdir().unwrap();
        let mut files = LocalFileStore::open(temp.path()).unwrap();
        let answer = files.put_bytes(b"answer", "text/plain").unwrap();
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,
            "plan_digest":"sealed","task":{"sample_id":"t","dataset":{"id":"example","revision":"v1","split":"test","subset":""}}});
        let root = temp.path().canonicalize().unwrap().join("spool");
        let mut spool = EventSpool::open(&root, &plan).unwrap();
        spool.reserve(0).unwrap();
        spool
            .append(
                &json!({"run_id":"r","episode_id":"e","attempt_id":1,"sample_id":"t","dataset":{"id":"example","revision":"v1","split":"test","subset":""},"sequence":0}),
            )
            .unwrap();
        let mut wrong = plan.clone();
        wrong["plan_digest"] = json!("other");
        assert_eq!(
            EventSpool::clear_acknowledged(&root, &wrong)
                .unwrap_err()
                .code,
            "SPOOL_PLAN_MISMATCH"
        );
        let unexpected = spool.root.join("unrelated.txt");
        fs::write(&unexpected, b"preserve").unwrap();
        assert_eq!(
            EventSpool::clear_acknowledged(&root, &plan)
                .unwrap_err()
                .code,
            "UNEXPECTED_SPOOL_ENTRY"
        );
        assert!(spool.root.join("00000000000000000000.json").exists());
        fs::remove_file(unexpected).unwrap();
        EventSpool::clear_acknowledged(&root, &plan).unwrap();
        EventSpool::clear_acknowledged(&root, &plan).unwrap();
        assert!(!spool.root.exists());
        assert_eq!(files.read(&answer).unwrap(), b"answer");
    }

    #[test]
    fn acknowledged_cleanup_reclaims_verified_archives_after_partial_cleanup() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().canonicalize().unwrap().join("spool");
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,
            "plan_digest":"sealed","task":{"sample_id":"t","dataset":{"id":"d","revision":"v1","split":"test","subset":""}}});
        let mut spool = EventSpool::open(&root, &plan).unwrap();
        let name = spool
            .root
            .file_name()
            .unwrap()
            .to_string_lossy()
            .into_owned();
        spool.reserve(0).unwrap();
        EventSpool::archive_existing(&root, &plan).unwrap();
        let mut fresh = EventSpool::open(&root, &plan).unwrap();
        fresh.reserve(0).unwrap();
        EventSpool::archive_existing(&root, &plan).unwrap();
        let first = root.join(format!("{name}.pre-resume"));
        let second = root.join(format!("{name}.pre-resume-2"));
        assert!(!spool.root.exists());
        let mut other_plan = plan.clone();
        other_plan["attempt_id"] = json!(2);
        let other = EventSpool::open(&root, &other_plan).unwrap();
        let unrelated = root.join(format!("{name}.pre-resume-not-a-number"));
        fs::create_dir(&unrelated).unwrap();
        fs::write(unrelated.join("unrelated.txt"), b"preserve").unwrap();

        fs::write(second.join("plan.json"), b"wrong-plan").unwrap();
        assert_eq!(
            EventSpool::clear_acknowledged(&root, &plan)
                .unwrap_err()
                .code,
            "SPOOL_PLAN_MISMATCH"
        );
        assert!(first.join("00000000000000000000.reserved").exists());
        fs::copy(first.join("plan.json"), second.join("plan.json")).unwrap();
        // Reproduce crashes after deleting plan and after deleting identity.
        fs::remove_file(first.join("00000000000000000000.reserved")).unwrap();
        fs::remove_file(first.join("plan.json")).unwrap();
        for entry in fs::read_dir(&second).unwrap() {
            fs::remove_file(entry.unwrap().path()).unwrap();
        }
        EventSpool::clear_acknowledged(&root, &plan).unwrap();
        EventSpool::clear_acknowledged(&root, &plan).unwrap();
        assert!(!first.exists() && !second.exists());
        assert!(other.root.join("plan.json").exists());
        assert!(unrelated.join("unrelated.txt").exists());
    }

    #[test]
    fn archive_existing_rotates_a_journal_with_events() {
        let temp = tempfile::tempdir().unwrap();
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,
            "plan_digest":"sealed","task":{"sample_id":"t","dataset":{"id":"example","revision":"v1","split":"test","subset":""}}});
        let root = temp.path().canonicalize().unwrap().join("spool");
        // No journal yet: no-op.
        EventSpool::archive_existing(&root, &plan).unwrap();
        let mut spool = EventSpool::open(&root, &plan).unwrap();
        let canonical = spool.root.clone();
        // Identity/plan records alone do not rotate.
        EventSpool::archive_existing(&root, &plan).unwrap();
        assert!(canonical.exists());
        spool.reserve(0).unwrap();
        spool
            .append(
                &json!({"run_id":"r","episode_id":"e","attempt_id":1,"sample_id":"t","dataset":{"id":"example","revision":"v1","split":"test","subset":""},"sequence":0}),
            )
            .unwrap();
        EventSpool::archive_existing(&root, &plan).unwrap();
        assert!(!canonical.exists());
        let archived = root.join(format!(
            "{}.pre-resume",
            canonical.file_name().unwrap().to_string_lossy()
        ));
        assert!(archived.join("00000000000000000000.json").exists());
        // A fresh journal can open at the canonical directory afterwards.
        let _fresh = EventSpool::open(&root, &plan).unwrap();
        assert!(canonical.exists());
    }

    #[test]
    fn archive_existing_rotates_reserved_only_and_usage_only_journals() {
        let temp = tempfile::tempdir().unwrap();
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,
            "plan_digest":"sealed","task":{"sample_id":"t","dataset":{"id":"d","revision":"v1","split":"test","subset":""}}});
        for kind in ["reserved", "usage"] {
            let root = temp.path().canonicalize().unwrap().join(kind);
            let mut spool = EventSpool::open(&root, &plan).unwrap();
            if kind == "reserved" {
                spool.reserve(0).unwrap();
            } else {
                spool.reserve_usage(&json!({"generation_count":1,"tool_call_count":0,"output_token_count":1024})).unwrap();
            }
            assert_eq!(spool.recover().unwrap().1, 1);
            EventSpool::archive_existing(&root, &plan).unwrap();
            let fresh = EventSpool::open(&root, &plan).unwrap();
            assert_eq!(fresh.recover().unwrap(), (vec![], 0));
            EventSpool::clear_acknowledged(&root, &plan).unwrap();
            assert_eq!(fs::read_dir(&root).unwrap().count(), 0);
        }
    }
}
