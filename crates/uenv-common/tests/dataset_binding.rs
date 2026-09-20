use serde_json::{Value, json};
use uenv_common::dataset_catalog::{DatasetCatalog, DatasetRelease};
use uenv_contracts::{ContractSchema, digest};

fn fixture() -> DatasetRelease {
    serde_json::from_str(include_str!(
        "../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
    ))
    .unwrap()
}
#[test]
fn data_and_package_keys_are_both_unique_and_sample_bytes_are_fixed() {
    let schema = ContractSchema::bundled();
    let release = fixture();
    let mut catalog = DatasetCatalog::default();
    catalog.insert(release.clone(), &schema).unwrap();
    catalog.insert(release.clone(), &schema).unwrap();
    let mut second = release.clone();
    second.manifest["dataset"]["revision"] = json!("second");
    assert_eq!(
        catalog.insert(second, &schema).unwrap_err().code,
        "DATASET_PACKAGE_ALREADY_BOUND"
    );
    let mut changed = release.clone();
    changed.manifest["dataset_package"]["version"] = json!("2.0.0");
    assert_eq!(
        catalog.insert(changed, &schema).unwrap_err().code,
        "IMMUTABLE_DATASET_CONFLICT"
    );
    let plan: Value = serde_json::from_str(include_str!(
        "../../../tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
    ))
    .unwrap();
    let mut sample = json!({"task":plan["task"],"private_data":plan["private_data"]});
    assert_eq!(
        catalog
            .validate_sample(&sample, &plan["dataset_package"], None, true)
            .unwrap(),
        plan["resolved_dataset"]
    );
    sample["task"]["input"]["data"]["instruction"] = json!("different");
    sample["task"]["input_digest"] = json!(digest(&sample["task"]["input"]).unwrap());
    assert_eq!(
        catalog
            .validate_sample(&sample, &plan["dataset_package"], None, true)
            .unwrap_err()
            .code,
        "DATASET_SAMPLE_MISMATCH"
    );
    let mut corrupt = release;
    corrupt.execution_index["samples"][0]["task_digest"] =
        json!(format!("sha256:{}", "0".repeat(64)));
    assert_eq!(
        DatasetCatalog::default()
            .insert(corrupt, &schema)
            .unwrap_err()
            .code,
        "DATASET_INDEX_DIGEST_MISMATCH"
    );
}
