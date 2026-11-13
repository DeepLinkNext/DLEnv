//! Evidence only: attempt state remains in the existing ledger/checkpoint DB.
use super::*;
use std::collections::BTreeMap;
use std::time::Instant;
use uenv_runtime::ports::AttemptObserver;

pub(super) struct Observation {
    dispatch: Value,
    phase: &'static str,
    started: Instant,
    restoring: bool,
    checkpoint: Option<(Value, Instant)>,
    save_start: Option<Instant>,
    cleanup_start: Option<Instant>,
    upload_start: Option<Instant>,
    costs: BTreeMap<&'static str, u64>,
}
pub struct Handle {
    store: Arc<CheckpointStore>,
    key: (String, u64),
}
fn micros(start: Instant) -> u64 {
    u64::try_from(start.elapsed().as_micros())
        .unwrap_or(u64::MAX)
        .max(1)
}
impl AttemptObserver for Handle {
    fn phase(&self, phase: &'static str) {
        let Ok(mut observations) = self.store.observations.lock() else {
            return;
        };
        let Some(row) = observations.get_mut(&self.key) else {
            return;
        };
        if row.restoring && phase == "prepare" {
            return;
        }
        // Replay stays in restore until the first new operation is admitted.
        if row.restoring && phase == "execute" {
            return;
        }
        if row.restoring && matches!(phase, "finalize" | "score") {
            row.costs.insert("restore", micros(row.started));
            row.restoring = false;
        }
        if phase == "cleanup" {
            row.cleanup_start = Some(Instant::now());
        }
        if phase == "finished" {
            if let Some(start) = row.cleanup_start.take() {
                row.costs.insert("cleanup", micros(start));
            }
        }
        row.phase = phase;
    }
}
impl Drop for Handle {
    fn drop(&mut self) {
        self.phase("finished");
    }
}
impl CheckpointStore {
    pub fn observe(self: &Arc<Self>, dispatch: &Value) -> Result<Handle> {
        let key = (
            string(&dispatch["plan"], "episode_id")?.to_owned(),
            u64_field(&dispatch["plan"], "attempt_id")?,
        );
        let restoring = dispatch["plan"].get("checkpoint_resume").is_some();
        self.observations
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))?
            .insert(
                key.clone(),
                Observation {
                    dispatch: dispatch.clone(),
                    phase: if restoring { "restore" } else { "prepare" },
                    started: Instant::now(),
                    restoring,
                    checkpoint: None,
                    save_start: None,
                    cleanup_start: None,
                    upload_start: None,
                    costs: BTreeMap::new(),
                },
            );
        Ok(Handle {
            store: self.clone(),
            key,
        })
    }
    pub(super) fn new_operation(&self, episode: &str) {
        if let Ok(mut rows) = self.observations.lock() {
            for ((id, _), row) in rows.iter_mut().filter(|((id, _), _)| id == episode) {
                let _ = id;
                if row.restoring {
                    row.costs.insert("restore", micros(row.started));
                    row.restoring = false;
                    row.phase = "execute";
                }
            }
        }
    }
    pub(super) fn saving(&self, episode: &str, attempt: u64) {
        if let Ok(mut rows) = self.observations.lock() {
            if let Some(row) = rows.get_mut(&(episode.to_owned(), attempt)) {
                row.phase = "checkpoint";
                row.save_start = Some(Instant::now());
            }
        }
    }
    pub(super) fn invalidated(&self, episode: &str, attempt: u64) {
        if let Ok(mut rows) = self.observations.lock() {
            if let Some(row) = rows.get_mut(&(episode.to_owned(), attempt)) {
                row.checkpoint = None;
                row.save_start = None;
                row.phase = "execute";
            }
        }
    }
    pub(super) fn saved(&self, episode: &str, attempt: u64, manifest: &Value) {
        if let Ok(mut rows) = self.observations.lock() {
            if let Some(row) = rows.get_mut(&(episode.to_owned(), attempt)) {
                if let Some(start) = row.save_start.take() {
                    let duration = micros(start);
                    let prior = row.costs.entry("save").or_default();
                    *prior = (*prior).max(duration);
                }
                row.checkpoint = Some((manifest.clone(), Instant::now()));
                row.phase = "execute";
            }
        }
    }
    pub fn reporting(&self, report: &Value) {
        if let Ok(mut rows) = self.observations.lock() {
            if let Some(row) = rows.get_mut(&(
                report["result"]["episode_id"]
                    .as_str()
                    .unwrap_or_default()
                    .to_owned(),
                report["result"]["attempt_id"].as_u64().unwrap_or(0),
            )) {
                row.upload_start.get_or_insert_with(Instant::now);
            }
        }
    }
    pub fn delivery_observed(&self, report: &Value, accepted: bool) -> Result<()> {
        let key = (
            string(&report["result"], "episode_id")?.to_owned(),
            u64_field(&report["result"], "attempt_id")?,
        );
        let row = self
            .observations
            .lock()
            .map_err(|_| ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))?
            .remove(&key);
        let Some(mut row) = row else {
            return Ok(());
        }; // Cross-restart durations are unknown.
        if !accepted
            || report["result"]["cleanup_status"] != "completed"
            || report["result"]["execution_status"] != "paused"
        {
            return Ok(());
        }
        let Some(start) = row.upload_start else {
            return Ok(());
        };
        row.costs.insert("upload", micros(start));
        let identity = std::fs::read_to_string(self.files_root.join(".worker-identity"))
            .map_err(|_| ControlError::new("FILE_STORE_WORKER_BINDING_MISSING"))?;
        let db = self.lock()?;
        for (phase, duration) in row.costs {
            let sample = json!({"episode_id":key.0,"attempt_id":key.1,"lease":report["lease"],"storage_identity":identity,
                "generation":report["result"]["checkpoint"]["generation"],"phase":phase,"duration_us":duration,"complete":true});
            db.execute("INSERT OR IGNORE INTO checkpoint_costs(episode_id,attempt_id,phase,sample,created_at_ms) VALUES(?,?,?,?,?)",params![key.0,key.1,phase,encode(&sample)?,uenv_common::ports::SystemClock.unix_time_ms()]).map_err(db_error)?;
        }
        db.execute("DELETE FROM checkpoint_costs WHERE rowid NOT IN (SELECT rowid FROM checkpoint_costs ORDER BY created_at_ms DESC,rowid DESC LIMIT 1000)",[]).map_err(db_error)?;
        Ok(())
    }
    pub fn candidates(&self) -> Result<Vec<Value>> {
        let identity = std::fs::read_to_string(self.files_root.join(".worker-identity"))
            .map_err(|_| ControlError::new("FILE_STORE_WORKER_BINDING_MISSING"))?;
        // Copy then release this mutex before querying the operation ledger.
        let rows:Vec<_>=self.observations.lock().map_err(|_|ControlError::new("CHECKPOINT_STORE_LOCK_POISONED"))?.values().take(8192).map(|row| {
            let mut value=json!({"episode_id":row.dispatch["plan"]["episode_id"],"attempt_id":row.dispatch["plan"]["attempt_id"],"lease":row.dispatch["lease"],"storage_identity":identity,
                "phase":row.phase,"eligible":false,"reason":"checkpoint_or_phase_unknown"});
            if let Some((manifest,at))=&row.checkpoint {
                value["generation"]=manifest["generation"].clone();value["checkpoint_age_ms"]=json!(at.elapsed().as_millis().min(u128::from(u64::MAX)) as u64);
                if let Some(duration)=row.costs.get("save") {value["save_us"]=json!(duration);}
                if row.phase=="execute" && at.elapsed().as_secs()<30 && row.costs.contains_key("save") {
                    value["eligible"]=json!(true); value["reason"]=json!("safe_boundary_observed");
                }
            }
            (value,ledger_epoch(&row.dispatch["plan"]))
        }).collect();
        rows.into_iter()
            .map(|(mut row, epoch)| {
                if !self
                    .unknown_operations(string(&row, "episode_id")?, &epoch?)?
                    .is_empty()
                {
                    row["eligible"] = json!(false);
                    row["reason"] = json!("operation_in_flight");
                }
                Ok(row)
            })
            .collect()
    }
    pub fn cost_samples(&self) -> Result<Vec<Value>> {
        let db = self.lock()?;
        let mut q=db.prepare("SELECT sample FROM checkpoint_costs ORDER BY created_at_ms DESC,rowid DESC LIMIT 30").map_err(db_error)?;
        q.query_map([], |r| r.get::<_, String>(0))
            .map_err(db_error)?
            .map(|r| decode(r.map_err(db_error)?))
            .collect()
    }
}
