//! One verified reader for final and scoring-checkpoint trajectory files.
use crate::ports::FileStore;
use serde_json::Value;
use std::collections::BTreeSet;
use uenv_contracts::ContractSchema;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::u64_field;

pub fn read_manifest(
    reference: &Value,
    identity: &Value,
    files: &dyn FileStore,
    schema: &ContractSchema,
) -> Result<Value> {
    schema.validate("ArtifactRef", reference)?;
    let manifest: Value = serde_json::from_slice(&files.read(reference)?)
        .map_err(|_| ControlError::new("INVALID_TRAJECTORY_JSON"))?;
    schema.validate("TrajectoryManifest", &manifest)?;
    for key in ["run_id", "episode_id", "attempt_id", "dataset", "sample_id"] {
        if identity.get(key).is_some_and(|v| v != &manifest[key]) {
            return Err(ControlError::new("TRAJECTORY_IDENTITY_MISMATCH"));
        }
    }
    Ok(manifest)
}

pub fn load(
    reference: &Value,
    identity: &Value,
    files: &dyn FileStore,
    schema: &ContractSchema,
) -> Result<(Value, Vec<Value>)> {
    let manifest = read_manifest(reference, identity, files, schema)?;
    let mut events = Vec::new();
    let mut ids = BTreeSet::new();
    let mut previous = None;
    let complete = manifest["trajectory_status"] != "final_partial";
    let mut event_validator = None;
    for segment in manifest["event_segments"].as_array().unwrap() {
        let bytes = files.read(segment)?;
        let text = std::str::from_utf8(&bytes)
            .map_err(|_| ControlError::new("INVALID_TRAJECTORY_JSON"))?;
        for line in text.lines() {
            let event: Value = serde_json::from_str(line)
                .map_err(|_| ControlError::new("INVALID_TRAJECTORY_JSON"))?;
            // Preserve JSON/schema error order and avoid compilation for empty streams.
            if event_validator.is_none() {
                event_validator = Some(schema.validator("TrajectoryEvent")?);
            }
            event_validator
                .as_ref()
                .unwrap()
                .validate(&event)
                .map_err(|_| ControlError::new("INVALID_CONTRACT:TrajectoryEvent"))?;
            for key in ["run_id", "episode_id", "attempt_id", "dataset", "sample_id"] {
                if event[key] != manifest[key] {
                    return Err(ControlError::new("TRAJECTORY_IDENTITY_MISMATCH"));
                }
            }
            let sequence = u64_field(&event, "sequence")?;
            if previous.is_some_and(|v| sequence <= v)
                || (complete && sequence != events.len() as u64)
                || !ids.insert(event["event_id"].as_str().unwrap().to_owned())
            {
                return Err(ControlError::new("TRAJECTORY_SEQUENCE_INVALID"));
            }
            previous = Some(sequence);
            events.push(event);
        }
    }
    if events.len() as u64 != u64_field(&manifest, "event_count")? {
        return Err(ControlError::new("TRAJECTORY_EVENT_COUNT_MISMATCH"));
    }
    let terminal: Vec<_> = events
        .iter()
        .enumerate()
        .filter(|(_, e)| e["kind"] == "terminal")
        .collect();
    if terminal.len() > 1
        || terminal
            .first()
            .is_some_and(|(i, _)| *i + 1 != events.len())
        || (manifest["trajectory_status"] == "final_complete" && terminal.len() != 1)
        || (manifest["trajectory_status"] == "scoring_checkpoint" && !terminal.is_empty())
    {
        return Err(ControlError::new("TRAJECTORY_TERMINAL_INVALID"));
    }
    Ok((manifest, events))
}

/// Protocol-defined file dependencies, never an authorization decision. Raw
/// model responses and tool arguments are evidence, not file declarations.
pub fn event_references(kind: &str, payload: &Value) -> BTreeSet<Vec<u8>> {
    use crate::references::collect_references as collect;
    let mut references = BTreeSet::new();
    match kind {
        "observation" => collect(&payload["content"], &mut references),
        "generation" => {
            collect(&payload["response"], &mut references);
            if let Some(messages) = payload["messages"].as_array() {
                for message in messages {
                    collect(&message["content"], &mut references);
                }
            }
        }
        "tool_result" => {
            collect(&payload["observation"]["content"], &mut references);
            collect(&payload["raw_output_ref"], &mut references);
        }
        "score" => collect(&payload["evidence"], &mut references),
        "error" => collect(&payload["diagnostic_ref"], &mut references),
        "terminal" => collect(&payload["error"]["diagnostic_ref"], &mut references),
        _ => (),
    }
    references
}

/// Files needed to retain/read the result. Callers must also verify provenance.
pub fn result_references(
    result: &Value,
    files: &dyn FileStore,
    schema: &ContractSchema,
) -> Result<Vec<Value>> {
    let mut references = BTreeSet::new();
    for value in [
        &result["final_answer"],
        &result["score"]["evidence"],
        &result["trajectory_ref"],
        // Checkpoint objects travel with a paused result so the Server can
        // hand them to whichever Worker runs the resumed attempt.
        &result["checkpoint"]["state_ref"],
        &result["checkpoint"]["workspace_snapshot_ref"],
    ] {
        crate::references::collect_references(value, &mut references);
    }
    if let Some(reference) = result.pointer("/checkpoint/state_ref") {
        let state: Value = serde_json::from_slice(&files.read(reference)?)
            .map_err(|_| crate::ControlError::new("CHECKPOINT_STATE_INVALID"))?;
        // The checkpoint is a portable execution package. Older trajectory
        // segments are not guaranteed to contain every replay dependency.
        crate::references::collect_references(&state, &mut references);
    }
    if let Some(root) = result.get("trajectory_ref") {
        let (manifest, events) = load(root, result, files, schema)?;
        if manifest["trajectory_status"] == "scoring_checkpoint" {
            return Err(ControlError::new("TRAJECTORY_NOT_FINAL"));
        }
        crate::references::collect_references(&manifest["event_segments"], &mut references);
        for event in events {
            references.extend(event_references(
                event["kind"].as_str().unwrap(),
                &event["payload"],
            ));
        }
    }
    references
        .into_iter()
        .map(|bytes| {
            serde_json::from_slice(&bytes)
                .map_err(|_| ControlError::new("INVALID_ARTIFACT_REFERENCE"))
        })
        .collect()
}
