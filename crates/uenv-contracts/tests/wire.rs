use serde_json::Value;
use serde_json::json;
use uenv_contracts::ContractSchema;
use uenv_contracts::protocol;
use uenv_contracts::wire;

#[test]
fn preserves_optional_presence_and_64_bit_values() {
    let schema = ContractSchema::bundled();
    let value = json!({"worker_id":"worker","timestamp_ms":9007199254740993i64,"preparation_ready":true,"active_leases":[],"available_slots":0,"draining":false});
    let encoded: protocol::Heartbeat = wire::from_json("Heartbeat", &value, &schema).unwrap();
    // Repeated protobuf fields have no presence: new optional lists decode
    // as empty for an older peer. Scalar presence and integer precision remain.
    let mut expected = value.clone();
    expected["checkpoint_candidates"] = json!([]);
    expected["checkpoint_cost_samples"] = json!([]);
    assert_eq!(
        wire::to_json("Heartbeat", &encoded, &schema).unwrap(),
        expected
    );
    assert!(wire::to_json("Heartbeat", &protocol::Heartbeat::default(), &schema).is_err());
    let cursor = json!({"run_id":"run","limit":1});
    let encoded: protocol::CursorRequest =
        wire::from_json("CursorRequest", &cursor, &schema).unwrap();
    let decoded = wire::to_json("CursorRequest", &encoded, &schema).unwrap();
    assert_eq!(decoded, cursor);
    assert_eq!(decoded.get("after_sequence"), None::<&Value>);
}

#[test]
fn rejects_unknown_fields_before_serialization() {
    let schema = ContractSchema::bundled();
    let value = json!({"run_id":"run","limit":1,"env_type":"qa"});
    assert!(wire::from_json::<protocol::CursorRequest>("CursorRequest", &value, &schema).is_err());
}

#[test]
fn unscoped_run_registration_omits_empty_optional_worker_scope() {
    let schema = ContractSchema::bundled();
    let batch: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
    ))
    .unwrap();
    let mut value = json!({
        "run_id": batch["run_spec"]["run_id"],
        "name": "Unscoped",
        "purpose": batch["run_spec"]["purpose"],
        "dataset_package": batch["run_spec"]["dataset_package"],
        "datasets": [batch["episodes"][0]["task"]["dataset"]],
        "planned_episodes": 1
    });
    let encoded: protocol::ManagedRunRegistration =
        wire::from_json("ManagedRunRegistration", &value, &schema).unwrap();
    assert_eq!(
        wire::to_json("ManagedRunRegistration", &encoded, &schema).unwrap(),
        value
    );
    value["model_credential_worker_ids"] = json!(["credential-worker"]);
    let encoded: protocol::ManagedRunRegistration =
        wire::from_json("ManagedRunRegistration", &value, &schema).unwrap();
    assert_eq!(
        wire::to_json("ManagedRunRegistration", &encoded, &schema).unwrap(),
        value
    );
}

#[test]
fn persisted_training_metrics_preserve_small_floating_point_values() {
    let schema = ContractSchema::bundled();
    // Repository JSON is parsed with arbitrary_precision. Deserializing that
    // Value directly exposes serde_json's private number map to prost-reflect.
    let value: Value = serde_json::from_str(
        r#"{"step":1,"loss":-0.000000029802322387695312,"mean_reward":0.000000014901161193847656}"#,
    )
    .unwrap();
    let encoded: protocol::TrainingMetricsSummary =
        wire::from_json("TrainingMetricsSummary", &value, &schema).unwrap();
    let decoded = wire::to_json("TrainingMetricsSummary", &encoded, &schema).unwrap();
    assert_eq!(decoded["step"], value["step"]);
    for field in ["loss", "mean_reward"] {
        assert_eq!(decoded[field].as_f64(), value[field].as_f64());
    }
}

#[test]
fn json_business_integers_are_lossless_above_ieee_double_precision() {
    let mut schema = uenv_contracts::ContractSchema::bundled();
    schema.register_extension(serde_json::json!({"$id":"urn:test:integer","type":"object","properties":{"value":{"type":"integer"}},"required":["value"],"additionalProperties":false})).unwrap();
    let value =
        serde_json::json!({"schema_ref":"urn:test:integer","data":{"value":9007199254740993u64}});
    let encoded: uenv_contracts::protocol::TypedConfig =
        uenv_contracts::wire::from_json("TypedConfig", &value, &schema).unwrap();
    assert_eq!(
        uenv_contracts::wire::to_json("TypedConfig", &encoded, &schema).unwrap(),
        value
    );
}

#[test]
fn execution_plan_digest_survives_protobuf_roundtrip() {
    use std::path::Path;
    use uenv_contracts::ContractSchema;
    use uenv_contracts::digest;
    use uenv_contracts::protocol;
    use uenv_contracts::wire;
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/contracts");
    let mut schema = ContractSchema::bundled();
    for entry in std::fs::read_dir(root.join("packages/gsm8k/schemas")).unwrap() {
        schema
            .register_extension(
                serde_json::from_slice(&std::fs::read(entry.unwrap().path()).unwrap()).unwrap(),
            )
            .unwrap();
    }
    let mut plan: serde_json::Value = serde_json::from_slice(
        &std::fs::read(root.join("episodes/gsm8k/execution_plan.json")).unwrap(),
    )
    .unwrap();
    plan.as_object_mut().unwrap().remove("plan_digest");
    let expected = digest(&plan).unwrap();
    plan["plan_digest"] = serde_json::json!(expected);
    let encoded: protocol::ExecutionPlan =
        wire::from_json("ExecutionPlan", &plan, &schema).unwrap();
    let mut decoded = wire::to_json("ExecutionPlan", &encoded, &schema).unwrap();
    decoded.as_object_mut().unwrap().remove("plan_digest");
    assert_eq!(digest(&decoded).unwrap(), expected);
}

#[test]
fn result_contract_compiles() {
    let result = json!({"run_id":"run","episode_id":"episode","attempt_id":1,"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""},"execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":1,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    ContractSchema::bundled()
        .validate("EpisodeResult", &result)
        .unwrap();
}

#[test]
fn every_core_schema_compiles() {
    let root: Value =
        serde_json::from_str(include_str!("../../../contracts/uenv.schema.json")).unwrap();
    let schema = ContractSchema::bundled();
    for name in root["$defs"].as_object().unwrap().keys() {
        if let Err(error) = schema.validate(name, &json!({})) {
            assert_ne!(error.code, "INVALID_REGISTERED_SCHEMA", "{name}");
        }
    }
}

#[test]
fn optional_lists_preserve_absence_empty_and_values() {
    let schema = ContractSchema::bundled();
    let mut result = json!({"run_id":"run","episode_id":"episode","attempt_id":1,"sample_id":"task","dataset":{"id":"example","revision":"v1","split":"test","subset":""},"execution_status":"cancelled","cleanup_status":"completed","finished_at_ms":1,"usage":{"generation_count":0,"tool_call_count":0,"output_token_count":0}});
    for answer in [
        None,
        Some(json!([])),
        Some(json!([{"kind":"text","text":"answer"}])),
    ] {
        if let Some(answer) = answer {
            result["final_answer"] = answer;
        }
        let encoded: protocol::EpisodeResult =
            wire::from_json("EpisodeResult", &result, &schema).unwrap();
        assert_eq!(
            wire::to_json("EpisodeResult", &encoded, &schema).unwrap(),
            result
        );
    }
    let mut score = json!({"status":"ok","success":true,"metrics":[],"reward":1,"evidence":[],"scorer":{"id":"datasets/test","version":"1.0.0","digest":format!("sha256:{}","0".repeat(64))}});
    for rewards in [
        None,
        Some(json!([])),
        Some(json!([{"generation_id":"g1","reward":1}])),
    ] {
        if let Some(rewards) = rewards {
            score["generation_rewards"] = rewards;
        }
        let encoded: protocol::ScoreResult =
            wire::from_json("ScoreResult", &score, &schema).unwrap();
        assert_eq!(
            wire::to_json("ScoreResult", &encoded, &schema).unwrap(),
            score
        );
    }
}

#[test]
fn preparation_selection_preserves_absent_native_binding_across_rpc() {
    let schema = ContractSchema::bundled();
    let plan: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
    ))
    .unwrap();
    for data in [false, true] {
        let mut selection = json!({"agent":plan["agent"]["implementation"],"backend":plan["backend"]["implementation"],"tools":[]});
        if data {
            selection["dataset"] = plan["resolved_dataset"].clone();
            selection["dataset_package"] = plan["dataset_package"].clone();
            selection["native_binding"] = json!({"profiles":["verified"]});
        }
        let value = json!({"preparation_id":uenv_contracts::digest(&selection).unwrap(),"worker_id":"w","worker_instance":"boot","generation":1,"deadline_at_ms":123,"selection":selection});
        let encoded: protocol::PreparationRequest =
            wire::from_json("PreparationRequest", &value, &schema).unwrap();
        assert_eq!(
            wire::to_json("PreparationRequest", &encoded, &schema).unwrap(),
            value
        );
    }
}

#[test]
fn optional_phase_memory_preserves_legacy_absence_and_stage_values() {
    let schema = ContractSchema::bundled();
    let old = json!({"memory_peak_bytes": 512, "oom_killed": false});
    let mut current = old.clone();
    current["phase_memory"] = json!({"mode":"resume","stages":[{
        "phase":"restore","duration_us":1200,"observed_peak_bytes":500,
        "samples":2,"max_gap_us":1200,"complete":true,"memory_limit_hit":false,"intervals":1
    }]});
    let mut with_peak_gap = current.clone();
    with_peak_gap["phase_memory"]["peak_gap_bytes"] = json!(12);
    with_peak_gap["phase_memory"]["peak_gap_basis_points"] = json!(234);
    with_peak_gap["phase_memory"]["stages"][0]["record_peak_bytes"] = json!(512);
    for value in [old, current, with_peak_gap] {
        let encoded: protocol::ResourceSample =
            wire::from_json("ResourceSample", &value, &schema).unwrap();
        assert_eq!(
            wire::to_json("ResourceSample", &encoded, &schema).unwrap(),
            value
        );
    }
}

#[test]
fn phase_activity_roundtrips_and_old_protobuf_skips_new_field() {
    use prost::Message as _;

    #[derive(Clone, PartialEq, prost::Message)]
    struct LegacyResourceSample {
        #[prost(int64, optional, tag = "2")]
        memory_peak_bytes: Option<i64>,
        #[prost(int64, optional, tag = "4")]
        cpu_usage_usec: Option<i64>,
    }

    let schema = ContractSchema::bundled();
    let full = json!({"windows":2,"measured_us":1200000,"complete":true});
    let missing = json!({"windows":0,"measured_us":0,"complete":false});
    let value = json!({"memory_peak_bytes":512,"cpu_usage_usec":900,"phase_activity":{
        "mode":"fresh","stages":[{"phase":"execute","duration_us":1200000,"intervals":1,"max_gap_us":1000000,
            "cpu":{"coverage":full,"usage_us":900,"rate_window_us":1200000,"throttled":false},
            "io":{"coverage":full,"rate_windows":2,"devices":[{"device":"259:1","read_bytes":4096,
                "write_bytes":0,"read_ops":1,"write_ops":0,"max_read_bytes_per_second":4096}]},
            "io_pressure":{"coverage":missing}
        }]
    }});
    let current: protocol::ResourceSample =
        wire::from_json("ResourceSample", &value, &schema).unwrap();
    assert_eq!(
        wire::to_json("ResourceSample", &current, &schema).unwrap(),
        value
    );
    let legacy = LegacyResourceSample::decode(current.encode_to_vec().as_slice()).unwrap();
    assert_eq!(legacy.memory_peak_bytes, Some(512));
    assert_eq!(legacy.cpu_usage_usec, Some(900));
}
