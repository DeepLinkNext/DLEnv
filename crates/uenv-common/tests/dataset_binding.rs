use serde_json::{Value, json};
use std::sync::{Arc, Barrier};
use uenv_common::catalog_loader::{DatasetCatalogCache, InstalledCatalog};
use uenv_common::dataset_catalog::{DatasetCatalog, DatasetRelease};
use uenv_contracts::{ContractSchema, digest};

fn fixture() -> DatasetRelease {
    serde_json::from_str(include_str!(
        "../../../tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
    ))
    .unwrap()
}

fn installation(release: DatasetRelease, role: &str) -> InstalledCatalog {
    let component = serde_json::from_value(json!({
        "component": release.manifest["dataset_package"],
        "roles": [role],
        "role_config_schemas": {},
        "required_capabilities": [],
        "task_schemas": [],
        "private_schemas": [],
        "tool": null,
        "requires_internet_access": false,
        "supports_internet_access": false
    }))
    .unwrap();
    InstalledCatalog {
        components: vec![component],
        datasets: vec![release],
        ..InstalledCatalog::default()
    }
}

#[test]
fn concurrent_preparations_share_the_release_only_while_it_is_held() {
    let cache = DatasetCatalogCache::default();
    let barrier = Barrier::new(4);
    let catalogs = std::thread::scope(|scope| {
        let workers: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| {
                    let installed = installation(fixture(), "environment");
                    let (schema, components) = installed.resolve().unwrap();
                    barrier.wait();
                    cache.get_or_build(&installed, &schema, &components).unwrap()
                })
            })
            .collect();
        workers
            .into_iter()
            .map(|worker| worker.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert!(
        catalogs
            .iter()
            .all(|catalog| Arc::ptr_eq(catalog, &catalogs[0]))
    );
    assert_eq!(
        catalogs[0].identities().unwrap(),
        [fixture().identity().unwrap()]
    );

    let previous = Arc::downgrade(&catalogs[0]);
    drop(catalogs);
    assert!(previous.upgrade().is_none());
    let installed = installation(fixture(), "environment");
    let (schema, components) = installed.resolve().unwrap();
    let rebuilt = cache.get_or_build(&installed, &schema, &components).unwrap();
    assert_eq!(rebuilt.identities().unwrap(), [fixture().identity().unwrap()]);
}

#[test]
fn reuse_requires_the_exact_index_and_an_environment_package() {
    let cache = DatasetCatalogCache::default();
    let release = fixture();
    let installed = installation(release.clone(), "environment");
    let (schema, components) = installed.resolve().unwrap();
    let cached = cache.get_or_build(&installed, &schema, &components).unwrap();

    let mut corrupt = release.clone();
    corrupt.execution_index["samples"][0]["task_digest"] =
        json!(format!("sha256:{}", "0".repeat(64)));
    let tampered = installation(corrupt, "environment");
    assert_eq!(
        cache
            .get_or_build(&tampered, &schema, &components)
            .unwrap_err()
            .code,
        "DATASET_INDEX_DIGEST_MISMATCH"
    );

    let invalid = installation(release.clone(), "scorer");
    let (_, wrong_role) = invalid.resolve().unwrap();
    assert_eq!(
        cache
            .get_or_build(&invalid, &schema, &wrong_role)
            .unwrap_err()
            .code,
        "DATASET_PACKAGE_ROLE_MISMATCH"
    );

    let mut next = release;
    next.manifest["dataset"]["revision"] = json!("next-revision");
    let expected = next.identity().unwrap();
    let next = installation(next, "environment");
    let next = cache.get_or_build(&next, &schema, &components).unwrap();
    assert!(!Arc::ptr_eq(&next, &cached));
    assert_eq!(next.identities().unwrap(), [expected]);
}

#[test]
fn splits_share_immutable_code_and_sample_bytes_remain_fixed() {
    let schema = ContractSchema::bundled();
    let release = fixture();
    let mut catalog = DatasetCatalog::default();
    catalog.insert(release.clone(), &schema).unwrap();
    catalog.insert(release.clone(), &schema).unwrap();
    let mut second = release.clone();
    second.manifest["dataset"]["revision"] = json!("second");
    second.manifest["dataset"]["split"] = json!("train");
    catalog.insert(second.clone(), &schema).unwrap();
    let mut invalid_package = second.clone();
    invalid_package.manifest["dataset"]["revision"] = json!("third");
    invalid_package.manifest["dataset_package"]["digest"] = json!(format!("sha256:{}", "0".repeat(64)));
    assert_eq!(catalog.insert(invalid_package, &schema).unwrap_err().code, "IMMUTABLE_PACKAGE_CONFLICT");
    let mut invalid_split = second;
    invalid_split.manifest["dataset"]["split"] = json!("all");
    assert!(catalog.insert(invalid_split, &schema).is_err());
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
