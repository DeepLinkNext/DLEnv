//! Trajectory event validation, persistence, recovery and artifact publication.
use crate::runtime::Usage;
use serde_json::{Value, json};
use uenv_common::ports::FileStore;
use uenv_contracts::{ContractSchema, ControlError, Result, canonical_bytes, string, u64_field};

// Storage policy, not a dataset or RunSpec option. Large payloads must be
// externalized as ArtifactRef before they reach the trajectory writer.
const TRAJECTORY_SEGMENT_MAX_BYTES: usize = 4 * 1024 * 1024;

pub struct TrajectoryWriter {
    schema: ContractSchema,
    run_id: String,
    episode_id: String,
    attempt_id: u64,
    dataset: Value,
    sample_id: String,
    events: Vec<Value>,
    next_sequence: u64,
    sealed: bool,
    complete: bool,
    spool: Option<crate::event_spool::EventSpool>,
}

impl TrajectoryWriter {
    pub(crate) fn begin_operation(&mut self) -> bool {
        let previous = self.complete;
        self.complete = false;
        previous
    }

    pub(crate) fn finish_operation(&mut self, previous_complete: bool) {
        self.complete = previous_complete;
    }

    pub fn from_plan(plan: &Value, schema: &ContractSchema) -> Result<Self> {
        Ok(Self {
            schema: schema.clone(),
            run_id: string(plan, "run_id")?.to_owned(),
            episode_id: string(plan, "episode_id")?.to_owned(),
            attempt_id: u64_field(plan, "attempt_id")?,
            dataset: plan["task"]["dataset"].clone(),
            sample_id: plan
                .pointer("/task/sample_id")
                .and_then(Value::as_str)
                .ok_or_else(|| ControlError::new("INVALID_SAMPLE_ID"))?
                .to_owned(),
            events: Vec::new(),
            next_sequence: 0,
            sealed: false,
            complete: true,
            spool: None,
        })
    }

    pub fn with_spool(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
    ) -> Result<Self> {
        let mut writer = Self::from_plan(plan, schema)?;
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let (events, next) = spool.recover()?;
        if next != 0 {
            return Err(ControlError::new("ATTEMPT_ALREADY_STARTED"));
        }
        writer.events = events;
        writer.spool = Some(spool);
        Ok(writer)
    }

    pub fn record(&mut self, kind: &str, payload: Value, now_ms: u64) -> Result<String> {
        let result = self.try_record(kind, payload, now_ms);
        if result.is_err() {
            self.complete = false;
        }
        result
    }

    pub fn prepare_result(&self, result: &Value) -> Result<()> {
        if let Some(spool) = &self.spool {
            spool.prepare_result(result, self.complete)?;
        }
        Ok(())
    }

    /// Finish a prepared completion transaction without rerunning any component.
    pub fn recover_completed(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
        files: &mut dyn FileStore,
    ) -> Result<Option<Value>> {
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let Some(prepared) = spool.prepared_result()? else {
            return Ok(None);
        };
        let mut result = prepared["result"].clone();
        for field in ["run_id", "episode_id", "attempt_id"] {
            if result[field] != plan[field] {
                return Err(ControlError::new("PREPARED_RESULT_IDENTITY_MISMATCH"));
            }
        }
        let finished = u64_field(&result, "finished_at_ms")?;
        let mut writer = Self::recover_partial(plan, schema, root)?;
        let mut terminal = serde_json::json!({"execution_status":result["execution_status"],"usage":result["usage"]});
        if let Some(error) = result.get("error") {
            terminal["error"] = error.clone();
        }
        let terminals: Vec<_> = writer
            .events
            .iter()
            .filter(|e| e["kind"] == "terminal")
            .collect();
        if terminals.is_empty() {
            writer.record("terminal", terminal, finished)?;
        } else if terminals.len() != 1
            || writer.events.last().unwrap()["kind"] != "terminal"
            || !uenv_contracts::same_json(&terminals[0]["payload"], &terminal)?
        {
            return Err(ControlError::new("PREPARED_TERMINAL_MISMATCH"));
        }
        writer.complete = prepared["trajectory_status"] == "final_complete"
            && writer
                .events
                .iter()
                .enumerate()
                .all(|(i, e)| e["sequence"].as_u64() == Some(i as u64));
        result["trajectory_ref"] = writer.seal(finished, files)?;
        schema.validate("EpisodeResult", &result)?;
        uenv_common::validation::validate_result_for_plan(&result, plan, schema)?;
        Ok(Some(result))
    }

    pub fn persist_usage(&self, usage: &Usage) -> Result<()> {
        if let Some(spool) = &self.spool {
            spool.reserve_usage(&usage.to_value())?;
        }
        Ok(())
    }

    /// Recover evidence only. The same attempt is never restarted or scored
    /// after a process crash because in-flight effects may be unknown.
    pub fn recover_partial(
        plan: &Value,
        schema: &ContractSchema,
        root: &std::path::Path,
    ) -> Result<Self> {
        let mut writer = Self::from_plan(plan, schema)?;
        let spool = crate::event_spool::EventSpool::open(root, plan)?;
        let (events, next) = spool.recover()?;
        let mut event_validator = None;
        for event in &events {
            if event_validator.is_none() {
                event_validator = Some(schema.validator("TrajectoryEvent")?);
            }
            event_validator
                .as_ref()
                .unwrap()
                .validate(event)
                .map_err(|_| ControlError::new("INVALID_CONTRACT:TrajectoryEvent"))?;
        }
        writer.events = events;
        writer.next_sequence = next;
        writer.complete = false;
        writer.spool = Some(spool);
        Ok(writer)
    }

    fn try_record(&mut self, kind: &str, payload: Value, now_ms: u64) -> Result<String> {
        if self.sealed {
            return Err(ControlError::new("TRAJECTORY_ALREADY_SEALED"));
        }
        let sequence = self.next_sequence;
        self.next_sequence = self
            .next_sequence
            .checked_add(1)
            .ok_or_else(|| ControlError::new("TRAJECTORY_SEQUENCE_OVERFLOW"))?;
        if let Some(spool) = &mut self.spool {
            spool.reserve(sequence)?;
        }
        let payload_type = match kind {
            "state" => "StateEvent",
            "observation" => "Observation",
            "generation" => "GenerationEvent",
            "tool_call" => "ToolCall",
            "tool_result" => "ToolResult",
            "score" => "ScoreResult",
            "error" => "ErrorRecord",
            "terminal" => "TerminalEvent",
            _ => return Err(ControlError::new("UNKNOWN_TRAJECTORY_EVENT_KIND")),
        };
        self.schema.validate_shape(payload_type, &payload)?;
        let event_id = format!("{}:{}:{}", self.episode_id, self.attempt_id, sequence);
        let event = json!({
            "schema_version": "vnext.3",
            "event_id": event_id,
            "run_id": self.run_id,
            "episode_id": self.episode_id,
            "attempt_id": self.attempt_id,
            "dataset": self.dataset,
            "sample_id": self.sample_id,
            "sequence": sequence,
            "occurred_at_ms": now_ms,
            "kind": kind,
            "payload": payload,
        });
        self.schema.validate_shape("TrajectoryEvent", &event)?;
        if contains_field(&event["payload"], "private_data") {
            return Err(ControlError::new("PRIVATE_DATA_IN_TRAJECTORY"));
        }
        if canonical_bytes(&event)?.len() + 1 > TRAJECTORY_SEGMENT_MAX_BYTES {
            return Err(ControlError::new("TRAJECTORY_EVENT_TOO_LARGE"));
        }
        if let Some(spool) = &mut self.spool {
            spool.append(&event)?;
        }
        self.events.push(event);
        Ok(event_id)
    }

    fn write_segments(&self, artifacts: &mut dyn FileStore) -> Result<Vec<Value>> {
        encode_jsonl_segments(&self.events, TRAJECTORY_SEGMENT_MAX_BYTES)?
            .iter()
            .map(|segment| artifacts.put_bytes(segment, "application/x-ndjson"))
            .collect()
    }

    fn write_manifest(
        &self,
        trajectory_status: &str,
        now_ms: u64,
        artifacts: &mut dyn FileStore,
    ) -> Result<Value> {
        let segments = self.write_segments(artifacts)?;
        let manifest = json!({
            "schema_version": "vnext.3",
            "run_id": self.run_id,
            "episode_id": self.episode_id,
            "attempt_id": self.attempt_id,
            "dataset": self.dataset,
            "sample_id": self.sample_id,
            "event_segments": segments,
            "event_count": self.events.len(),
            "trajectory_status": trajectory_status,
            "created_at_ms": now_ms,
        });
        self.schema
            .validate_shape("TrajectoryManifest", &manifest)?;
        artifacts.put_json(&manifest)
    }

    pub fn checkpoint(&mut self, now_ms: u64, artifacts: &mut dyn FileStore) -> Result<Value> {
        let result = self.write_manifest("scoring_checkpoint", now_ms, artifacts);
        if result.is_err() {
            self.complete = false;
        }
        result
    }

    pub fn seal(&mut self, now_ms: u64, artifacts: &mut dyn FileStore) -> Result<Value> {
        let trajectory_status = if self.complete {
            "final_complete"
        } else {
            "final_partial"
        };
        let manifest = self.write_manifest(trajectory_status, now_ms, artifacts)?;
        self.sealed = true;
        Ok(manifest)
    }

    pub fn events(&self) -> &[Value] {
        &self.events
    }
}

fn encode_jsonl_segments(events: &[Value], max_bytes: usize) -> Result<Vec<Vec<u8>>> {
    if max_bytes == 0 {
        return Err(ControlError::new("INVALID_TRAJECTORY_SEGMENT_SIZE"));
    }

    let mut segments = Vec::new();
    let mut current = Vec::new();
    for event in events {
        let mut line = canonical_bytes(event)?;
        line.push(b'\n');
        if line.len() > max_bytes {
            return Err(ControlError::new("TRAJECTORY_EVENT_TOO_LARGE"));
        }
        if !current.is_empty() && current.len() + line.len() > max_bytes {
            segments.push(std::mem::take(&mut current));
        }
        current.extend(line);
    }
    if !current.is_empty() || segments.is_empty() {
        segments.push(current);
    }
    Ok(segments)
}

fn contains_field(value: &Value, field: &str) -> bool {
    match value {
        Value::Object(object) => {
            object.contains_key(field) || object.values().any(|value| contains_field(value, field))
        }
        Value::Array(values) => values.iter().any(|value| contains_field(value, field)),
        _ => false,
    }
}

#[cfg(test)]
mod trajectory_segment_tests {
    use super::*;

    #[test]
    fn splits_jsonl_only_between_complete_events() {
        let events = vec![json!({"i": 0}), json!({"i": 1}), json!({"i": 2})];
        let one_line_bytes = canonical_bytes(&events[0]).unwrap().len() + 1;
        let segments = encode_jsonl_segments(&events, one_line_bytes * 2).unwrap();

        assert_eq!(segments.len(), 2);
        let decoded: Vec<Value> = segments
            .iter()
            .flat_map(|segment| segment.split(|byte| *byte == b'\n'))
            .filter(|line| !line.is_empty())
            .map(|line| serde_json::from_slice(line).unwrap())
            .collect();
        assert_eq!(decoded, events);
    }

    #[test]
    fn rejects_an_event_larger_than_the_segment_limit() {
        let error = encode_jsonl_segments(&[json!({"payload": "too-large"})], 4).unwrap_err();
        assert_eq!(error.code, "TRAJECTORY_EVENT_TOO_LARGE");
    }

    #[test]
    fn any_record_failure_makes_the_final_manifest_partial() {
        let schema = ContractSchema::bundled();
        let plan = json!({
            "run_id": "run-1",
            "episode_id": "episode-1",
            "attempt_id": 1,
            "task": {"sample_id":"task-1","dataset":{"id":"example","revision":"v1","split":"test","subset":""}}
        });
        let mut writer = TrajectoryWriter::from_plan(&plan, &schema).unwrap();
        assert_eq!(
            writer.record("unknown", json!({}), 1).unwrap_err().code,
            "UNKNOWN_TRAJECTORY_EVENT_KIND"
        );
        let mut artifacts = uenv_common::test_support::MemoryFileStore::default();
        let reference = writer.seal(2, &mut artifacts).unwrap();
        let manifest: Value = serde_json::from_slice(&artifacts.read(&reference).unwrap()).unwrap();
        assert_eq!(manifest["trajectory_status"], "final_partial");
    }
}
