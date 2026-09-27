use serde_json::json;
use std::sync::Arc;
use uenv_contracts::ContractSchema;

#[test]
fn concurrent_validation_reuses_verified_registry() {
    let schema = ContractSchema::bundled();
    let cloned = schema.clone();
    let first = schema.validator("RunQuery").unwrap();
    assert!(Arc::ptr_eq(&first, &cloned.validator("RunQuery").unwrap()));
    std::thread::scope(|scope| {
        let jobs: Vec<_> = (0..16).map(|_| scope.spawn(|| {
            schema.validate("RunQuery", &json!({"run_id":"run"})).unwrap();
            assert!(schema.validate("RunQuery", &json!({"run_id":42})).is_err());
            schema.validator("BatchReceipt").unwrap()
        })).collect();
        let validators: Vec<_> = jobs.into_iter().map(|job| job.join().unwrap()).collect();
        assert!(validators.iter().all(|v| Arc::ptr_eq(v, &validators[0])));
    });
}

#[test]
fn registering_extension_invalidates_only_the_changed_registry() {
    let original = ContractSchema::bundled();
    let value = json!({"schema_ref":"urn:test:new-input","data":"hello"});
    assert!(original.validate("TypedConfig", &value).is_err());
    let original_validator = original.validator("TypedConfig").unwrap();
    let mut changed = original.clone();
    let extension = json!({"$id":"urn:test:new-input","type":"string"});
    changed.register_extension(extension.clone()).unwrap();
    changed.validate("TypedConfig", &value).unwrap();
    assert!(original.validate("TypedConfig", &value).is_err());
    assert!(!Arc::ptr_eq(&original_validator, &changed.validator("TypedConfig").unwrap()));
    let registered = changed.validator("TypedConfig").unwrap();
    changed.register_extension(extension).unwrap();
    assert!(Arc::ptr_eq(&registered, &changed.validator("TypedConfig").unwrap()));
    assert!(changed.register_extension(json!({"$id":"urn:test:new-input","type":"integer"})).is_err());
    changed.validate("TypedConfig", &value).unwrap();
}
