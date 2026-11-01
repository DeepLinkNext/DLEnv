use serde_json::Value;
use serde_json::json;
use uenv_common::ports::FileStore;
use uenv_common::storage::LocalFileStore;
use uenv_common::trajectory;
use uenv_contracts::ContractSchema;
fn identity() -> Value {
    json!({"run_id":"run","episode_id":"episode","attempt_id":1,"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""}})
}
fn event(sequence: u64) -> Value {
    let mut e = identity();
    e.as_object_mut().unwrap().extend(json!({"schema_version":"vnext.3","event_id":"event-0","sequence":sequence,"occurred_at_ms":1,"kind":"terminal","payload":{"execution_status":"completed","usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}}}).as_object().unwrap().clone());
    e
}
fn publish(files: &mut LocalFileStore, events: &[Value], status: &str, count: usize) -> Value {
    let bytes = events.iter().map(|e| format!("{e}\n")).collect::<String>();
    let segment = files
        .put_bytes(bytes.as_bytes(), "application/x-ndjson")
        .unwrap();
    let mut manifest = identity();
    manifest.as_object_mut().unwrap().extend(json!({"schema_version":"vnext.3","event_segments":[segment],"event_count":count,"trajectory_status":status,"created_at_ms":2}).as_object().unwrap().clone());
    files
        .put_bytes(manifest.to_string().as_bytes(), "application/json")
        .unwrap()
}
#[test]
fn trajectory_reader_preserves_partial_sequences_and_checks_integrity() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let good = publish(&mut files, &[event(0)], "final_complete", 1);
    assert_eq!(
        trajectory::load(&good, &identity(), &files, &schema)
            .unwrap()
            .1,
        vec![event(0)]
    );
    let partial = publish(&mut files, &[event(3)], "final_partial", 1);
    assert_eq!(
        trajectory::load(&partial, &identity(), &files, &schema)
            .unwrap()
            .1[0]["sequence"],
        3
    );
    let mut wrong = good.clone();
    wrong["size_bytes"] = json!(0);
    assert_eq!(
        trajectory::load(&wrong, &identity(), &files, &schema)
            .unwrap_err()
            .code,
        "ARTIFACT_INTEGRITY_MISMATCH"
    );
}
#[test]
fn trajectory_reader_rejects_mismatched_identity_gaps_duplicates_and_missing_terminal() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let mut duplicate = event(1);
    duplicate["kind"] = json!("state");
    duplicate["payload"] = json!({"phase":"running"});
    let mut wrong = event(0);
    wrong["episode_id"] = json!("other");
    let mut kind = event(0);
    kind["kind"] = json!("observation");
    for (events, status, count) in [
        (vec![event(2)], "final_complete", 1),
        (vec![event(0), duplicate], "final_complete", 2),
        (vec![event(0)], "final_complete", 2),
        (vec![wrong], "final_complete", 1),
        (vec![kind], "final_complete", 1),
        (vec![], "final_complete", 0),
        (vec![event(0)], "scoring_checkpoint", 1),
    ] {
        let reference = publish(&mut files, &events, status, count);
        assert!(trajectory::load(&reference, &identity(), &files, &schema).is_err());
    }
}

fn observation(sequence: u64) -> Value {
    let mut value = event(sequence);
    value["event_id"] = json!(format!("event-{sequence}"));
    value["kind"] = json!("observation");
    value["payload"] = json!({"content":[],"terminated":false,"episode_truncated":false});
    value
}

#[test]
fn trajectory_validates_every_event_and_preserves_error_codes() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let mut terminal = event(2);
    terminal["event_id"] = json!("terminal");
    let good = vec![observation(0), observation(1), terminal];
    let reference = publish(&mut files, &good, "final_complete", 3);
    assert_eq!(
        trajectory::load(&reference, &identity(), &files, &schema)
            .unwrap()
            .1,
        good
    );
    let mut cases = Vec::new();
    let mut missing = good.clone();
    missing[1].as_object_mut().unwrap().remove("kind");
    cases.push((missing, 3, "INVALID_CONTRACT:TrajectoryEvent"));
    let mut wrong_type = good.clone();
    wrong_type[1]["sequence"] = json!("1");
    cases.push((wrong_type, 3, "INVALID_CONTRACT:TrajectoryEvent"));
    let mut wrong_identity = good.clone();
    wrong_identity[1]["sample_id"] = json!("another");
    cases.push((wrong_identity, 3, "TRAJECTORY_IDENTITY_MISMATCH"));
    for field in ["id", "revision", "split", "subset"] {
        let mut wrong_dataset = good.clone();
        wrong_dataset[1]["dataset"][field] = json!("other");
        cases.push((wrong_dataset, 3, "TRAJECTORY_IDENTITY_MISMATCH"));
    }
    let mut duplicate = good.clone();
    duplicate[1]["event_id"] = good[0]["event_id"].clone();
    cases.push((duplicate, 3, "TRAJECTORY_SEQUENCE_INVALID"));
    let mut duplicate_sequence = good.clone();
    duplicate_sequence[1]["sequence"] = json!(0);
    cases.push((duplicate_sequence, 3, "TRAJECTORY_SEQUENCE_INVALID"));
    cases.push((
        vec![observation(0), observation(2)],
        2,
        "TRAJECTORY_SEQUENCE_INVALID",
    ));
    cases.push((good.clone(), 4, "TRAJECTORY_EVENT_COUNT_MISMATCH"));
    cases.push((vec![observation(0)], 1, "TRAJECTORY_TERMINAL_INVALID"));
    for (events, count, code) in cases {
        let reference = publish(&mut files, &events, "final_complete", count);
        assert_eq!(
            trajectory::load(&reference, &identity(), &files, &schema)
                .unwrap_err()
                .code,
            code
        );
    }
    let gap = vec![observation(0), observation(3)];
    let reference = publish(&mut files, &gap, "final_partial", 2);
    assert_eq!(
        trajectory::load(&reference, &identity(), &files, &schema)
            .unwrap()
            .1,
        gap
    );
    for status in ["final_partial", "scoring_checkpoint"] {
        let reference = publish(&mut files, &[], status, 0);
        assert!(
            trajectory::load(&reference, &identity(), &files, &schema)
                .unwrap()
                .1
                .is_empty()
        );
    }
    let mut manifest: Value = serde_json::from_slice(&files.read(&reference).unwrap()).unwrap();
    manifest["event_segments"] =
        json!([files.put_bytes(b"{broken", "application/x-ndjson").unwrap()]);
    let broken = files
        .put_bytes(manifest.to_string().as_bytes(), "application/json")
        .unwrap();
    assert_eq!(
        trajectory::load(&broken, &identity(), &files, &schema)
            .unwrap_err()
            .code,
        "INVALID_TRAJECTORY_JSON"
    );
}

#[test]
fn trajectory_validators_do_not_cross_schema_registries_or_recovery_calls() {
    use uenv_runtime::event_spool::EventSpool;
    use uenv_runtime::runtime::TrajectoryWriter;
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
    let mut integer_schema = ContractSchema::bundled();
    let mut text_schema = ContractSchema::bundled();
    let id = "urn:test:trajectory-extension";
    for (schema, kind) in [
        (&mut integer_schema, "integer"),
        (&mut text_schema, "string"),
    ] {
        schema.register_extension(json!({"$id":id,"type":"object","properties":{"value":{"type":kind}},"required":["value"]})).unwrap();
    }
    let mut value = observation(0);
    value["payload"]["content"] =
        json!([{"kind":"structured","structured":{"schema_ref":id,"data":{"value":1}}}]);
    let reference = publish(
        &mut files,
        &[value.clone(), observation(1)],
        "final_partial",
        2,
    );
    let plan = json!({"run_id":"run","episode_id":"episode","attempt_id":1,"task":{"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""}},"plan_digest":"test"});
    let spool_root = temp.path().join("spool");
    let mut spool = EventSpool::open(&spool_root, &plan).unwrap();
    spool.reserve(0).unwrap();
    spool.append(&value).unwrap();
    spool.reserve(2).unwrap();
    spool.append(&observation(2)).unwrap();
    assert!(trajectory::load(&reference, &identity(), &files, &integer_schema).is_ok());
    assert_eq!(
        trajectory::load(&reference, &identity(), &files, &text_schema)
            .unwrap_err()
            .code,
        "INVALID_CONTRACT:TrajectoryEvent"
    );
    assert!(trajectory::load(&reference, &identity(), &files, &integer_schema).is_ok());
    for _ in 0..2 {
        let mut writer =
            TrajectoryWriter::recover_partial(&plan, &integer_schema, &spool_root).unwrap();
        let root = writer.seal(5, &mut files).unwrap();
        let (manifest, events) =
            trajectory::load(&root, &identity(), &files, &integer_schema).unwrap();
        assert_eq!(manifest["trajectory_status"], "final_partial");
        assert_eq!(events, vec![value.clone(), observation(2)]);
        let error = TrajectoryWriter::recover_partial(&plan, &text_schema, &spool_root)
            .err()
            .unwrap();
        assert_eq!(error.code, "INVALID_CONTRACT:TrajectoryEvent");
    }
    // Unresolved references are schema construction errors, not data errors.
    let mut invalid = ContractSchema::bundled();
    invalid
        .register_extension(json!({"$id":"urn:test:broken","$ref":"urn:test:missing"}))
        .unwrap();
    let empty = temp.path().join("empty");
    assert!(TrajectoryWriter::recover_partial(&plan, &invalid, &empty).is_ok());
    let error = TrajectoryWriter::recover_partial(&plan, &invalid, &spool_root)
        .err()
        .unwrap();
    assert_eq!(error.code, "UNKNOWN_SCHEMA_REFERENCE");
}

#[test]
#[ignore = "repeatable I/O-inclusive microbenchmark; run explicitly with --ignored --nocapture"]
fn trajectory_read_recover_benchmark() {
    use std::time::Instant;
    use uenv_runtime::event_spool::EventSpool;
    use uenv_runtime::runtime::TrajectoryWriter;
    let sizes = std::env::var("UENV_BENCH_SIZES").unwrap_or_else(|_| "100,1000".into());
    let repeats: usize = std::env::var("UENV_BENCH_REPEATS")
        .unwrap_or_else(|_| "5".into())
        .parse()
        .unwrap();
    for count in sizes.split(',').map(|s| s.parse::<usize>().unwrap()) {
        let temp = tempfile::tempdir().unwrap();
        let mut files = LocalFileStore::open(&temp.path().join("files")).unwrap();
        let schema = ContractSchema::bundled();
        let events: Vec<_> = (0..count).map(|i| observation(i as u64)).collect();
        let reference = publish(&mut files, &events, "scoring_checkpoint", count);
        let plan = json!({"run_id":"run","episode_id":"episode","attempt_id":1,"task":{"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""}},"plan_digest":"test"});
        let spool_root = temp.path().join("spool");
        let mut spool = EventSpool::open(&spool_root, &plan).unwrap();
        for event in &events {
            spool.reserve(event["sequence"].as_u64().unwrap()).unwrap();
            spool.append(event).unwrap();
        }
        let mut loads = Vec::new();
        let mut recoveries = Vec::new();
        for _ in 0..repeats {
            let started = Instant::now();
            let loaded = trajectory::load(&reference, &identity(), &files, &schema).unwrap();
            loads.push(started.elapsed().as_secs_f64() * 1000.0);
            assert_eq!(loaded.1, events);
            let started = Instant::now();
            let writer = TrajectoryWriter::recover_partial(&plan, &schema, &spool_root).unwrap();
            recoveries.push(started.elapsed().as_secs_f64() * 1000.0);
            std::hint::black_box(writer);
        }
        loads.sort_by(f64::total_cmp);
        recoveries.sort_by(f64::total_cmp);
        println!(
            "BENCH {}",
            json!({"events":count,"repeats":repeats,"load_median_ms":loads[repeats/2],"recover_median_ms":recoveries[repeats/2],"io_included":true})
        );
    }
}

#[test]
fn failed_trajectory_transfers_declared_diagnostics_once() {
    let temp = tempfile::tempdir().unwrap();
    let mut files = LocalFileStore::open(temp.path()).unwrap();
    let schema = ContractSchema::bundled();
    let diagnostic = files.put_bytes(b"repository preparation failed", "text/plain").unwrap();
    let failure = json!({"code":"REPOSITORY_PREPARATION_FAILED","phase":"environment","message":"repository preparation failed","retryable":false,"diagnostic_ref":diagnostic});
    for terminal_only in [false, true] {
        let mut terminal = event(if terminal_only { 0 } else { 1 });
        terminal["event_id"] = json!("terminal");
        terminal["payload"]["execution_status"] = json!("failed");
        terminal["payload"]["error"] = failure.clone();
        let mut events = Vec::new();
        if !terminal_only {
            let mut error = event(0);
            error["kind"] = json!("error");
            error["payload"] = failure.clone();
            events.push(error);
        }
        events.push(terminal);
        let root = publish(&mut files, &events, "final_complete", events.len());
        let mut result = identity();
        result["trajectory_ref"] = root.clone();
        let references = trajectory::result_references(&result, &files, &schema).unwrap();
        assert_eq!(references.iter().filter(|r| **r == diagnostic).count(), 1);
        assert!(references.contains(&root));
        assert_eq!(references.len(), 3); // Manifest, event segment, diagnostic.
    }
    // Untrusted evidence fields do not become artifact declarations.
    assert!(trajectory::event_references("error", &json!({"message":diagnostic})).is_empty());
    assert!(trajectory::event_references("tool_call", &json!({"arguments":{"diagnostic_ref":diagnostic}})).is_empty());
    assert!(trajectory::event_references("terminal", &json!({"error":{"details":diagnostic}})).is_empty());
}
