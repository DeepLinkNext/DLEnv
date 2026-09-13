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
                &json!({"plan_digest":plan["plan_digest"],"task_id":plan["task"]["task_id"]}),
            )?,
        )?;
        Ok(Self {
            root: directory,
            identity: json!({"run_id":plan["run_id"],"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],"task_id":plan["task"]["task_id"]}),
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
            || ["run_id", "episode_id", "attempt_id", "task_id"]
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
        let mut usage = initial.clone();
        let mut records = fs::read_dir(&self.root)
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
}

#[cfg(test)]
mod spool_cleanup_tests {
    use super::*;
    use uenv_common::ports::FileStore;
    use uenv_common::storage::LocalFileStore;
    #[test]
    fn acknowledged_spool_cleanup_verifies_owner_and_keeps_objects() {
        let temp = tempfile::tempdir().unwrap();
        let mut files = LocalFileStore::open(temp.path()).unwrap();
        let answer = files.put_bytes(b"answer", "text/plain").unwrap();
        let plan = json!({"run_id":"r","episode_id":"e","attempt_id":1,
            "plan_digest":"sealed","task":{"task_id":"t"}});
        let root = files.spool_root().unwrap();
        let mut spool = EventSpool::open(&root, &plan).unwrap();
        spool.reserve(0).unwrap();
        spool
            .append(
                &json!({"run_id":"r","episode_id":"e","attempt_id":1,"task_id":"t","sequence":0}),
            )
            .unwrap();
        let mut wrong = plan.clone();
        wrong["plan_digest"] = json!("other");
        assert_eq!(
            files.clear_acknowledged_spool(&wrong).unwrap_err().code,
            "SPOOL_PLAN_MISMATCH"
        );
        let unexpected = spool.root.join("unrelated.txt");
        fs::write(&unexpected, b"preserve").unwrap();
        assert_eq!(
            files.clear_acknowledged_spool(&plan).unwrap_err().code,
            "UNEXPECTED_SPOOL_ENTRY"
        );
        assert!(spool.root.join("00000000000000000000.json").exists());
        fs::remove_file(unexpected).unwrap();
        files.clear_acknowledged_spool(&plan).unwrap();
        files.clear_acknowledged_spool(&plan).unwrap();
        assert!(!spool.root.exists());
        assert_eq!(files.read(&answer).unwrap(), b"answer");
    }
}
