use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::path::PathBuf;

use serde_json::Value;
use serde_json::json;
use uenv_common::catalog::AgentToolProfile;
use uenv_common::catalog::ComponentCatalog;
use uenv_common::catalog::ComponentMetadata;
use uenv_common::catalog::ToolMetadata;
use uenv_common::validation::seal_plan;
use uenv_common::validation::validate_execution_plan;
use uenv_contracts::ContractSchema;
use uenv_server::application::plan::PlanResolver;
use uenv_server::application::plan::retry_execution_plan;
use uenv_server::application::plan::validate_batch_submission;

fn design_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn read(path: impl AsRef<Path>) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

#[test]
fn unsupported_model_transport_retries_fail_at_submission() {
    let schema = ContractSchema::bundled();
    let mut batch =
        read(design_root().join("tests/fixtures/contracts/episodes/gsm8k/batch_request.json"));
    batch["run_spec"]["model"]["max_transport_retries"] = json!(1);
    let error = validate_batch_submission(&batch, None, &schema).unwrap_err();
    assert_eq!(error.code, "UNSUPPORTED_MODEL_TRANSPORT_RETRIES");
}

#[test]
fn removed_environment_config_fails_at_submission() {
    let schema = ContractSchema::bundled();
    let baseline =
        read(design_root().join("tests/fixtures/contracts/episodes/gsm8k/batch_request.json"));
    for value in [json!({}), json!({"question_prefix": "unused"})] {
        let mut batch = baseline.clone();
        batch["run_spec"]["environment"] = value;
        let error = validate_batch_submission(&batch, None, &schema).unwrap_err();
        assert_eq!(error.code, "UNKNOWN_FIELD:RunSpec.environment");
    }
}

fn strings(value: &Value, field: &str) -> BTreeSet<String> {
    value[field]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| item.as_str().unwrap().to_owned())
        .collect()
}

fn insert_component(
    catalog: &mut ComponentCatalog,
    component: Value,
    role: &str,
    config_schema: &str,
    task_schema: &str,

    tool: Option<ToolMetadata>,
) {
    catalog
        .insert(ComponentMetadata {
            component,
            roles: BTreeSet::from([role.to_owned()]),
            role_config_schemas: [(role.to_owned(), config_schema.to_owned())]
                .into_iter()
                .filter(|(role, _)| matches!(role.as_str(), "agent" | "tool"))
                .collect(),
            required_capabilities: BTreeSet::new(),
            task_schemas: BTreeSet::from([task_schema.to_owned()]),
            private_schemas: BTreeSet::new(),

            tool,

            requires_internet_access: false,

            requires_scoring_internet_access: false,
            supports_internet_access: true,
            resource_prior: None,
        })
        .unwrap();
}

#[test]
fn catalog_rejects_a_conflicting_requested_digest() {
    let mut catalog = ComponentCatalog::default();
    let component = json!({
        "id": "agents/example",
        "version": "1.0.0",
        "digest": format!("sha256:{}", "0".repeat(64)),
    });
    insert_component(
        &mut catalog,
        component,
        "agent",
        "uenv://schemas/vnext/EmptyConfig",
        "uenv://schemas/vnext/InstructionInput",
        None,
    );
    let metadata = catalog.get(&json!({"id": "agents/example", "version": "1.0.0", "digest": format!("sha256:{}", "0".repeat(64))})).unwrap();
    let mut legacy = serde_json::to_value(metadata).unwrap();
    legacy
        .as_object_mut()
        .unwrap()
        .remove("requires_scoring_internet_access");
    let restored: ComponentMetadata = serde_json::from_value(legacy.clone()).unwrap();
    assert!(!restored.requires_scoring_internet_access);
    assert_eq!(&restored, metadata);
    assert_eq!(serde_json::to_value(&restored).unwrap(), legacy);
    let conflicting = json!({
        "id": "agents/example",
        "version": "1.0.0",
        "digest": format!("sha256:{}", "1".repeat(64)),
    });
    assert_eq!(
        catalog.get(&conflicting).unwrap_err().code,
        "COMPONENT_DIGEST_MISMATCH"
    );
}

#[test]
fn native_tools_must_match_selected_agent_and_owner_version() {
    let mut schema = ContractSchema::bundled();
    schema
        .register_extension(read(design_root().join(
            "tests/fixtures/contracts/packages/openhands/schemas/OpenHandsAgentConfig.schema.json",
        )))
        .unwrap();
    let plan = read(
        design_root().join("tests/fixtures/contracts/episodes/swe_verified/execution_plan.json"),
    );
    validate_execution_plan(&plan, &schema).unwrap();
    let mut wrong_agent = plan.clone();
    wrong_agent["agent"]["implementation"]["id"] = json!("agents/plain");
    assert_eq!(
        validate_execution_plan(&seal_plan(&wrong_agent).unwrap(), &schema)
            .unwrap_err()
            .code,
        "NATIVE_TOOL_AGENT_MISMATCH"
    );
    let mut wrong_version = plan.clone();
    wrong_version["tools"][0]["implementation"]["version"] = json!("other");
    assert_eq!(
        validate_execution_plan(&seal_plan(&wrong_version).unwrap(), &schema)
            .unwrap_err()
            .code,
        "NATIVE_TOOL_VERSION_MISMATCH"
    );
    let mut old_interface = plan;
    old_interface["tools"][0]["interface"] = json!("mcp.v1");
    assert_eq!(
        validate_execution_plan(&seal_plan(&old_interface).unwrap(), &schema)
            .unwrap_err()
            .code,
        "UNKNOWN_FIELD:ResolvedToolBinding.interface"
    );
}

#[test]
fn purpose_accepts_only_its_matching_training_configuration() {
    let schema = ContractSchema::bundled();
    let path = design_root().join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json");
    let mut evaluation = read(path);
    evaluation.as_object_mut().unwrap().insert(
        "training".to_owned(),
        json!({

            "require_token_trace": false,



        }),
    );
    let evaluation = seal_plan(&evaluation).unwrap();
    assert_eq!(
        validate_execution_plan(&evaluation, &schema)
            .unwrap_err()
            .code,
        "UNEXPECTED_TRAINING_CONFIGURATION"
    );

    let mut training = evaluation.as_object().unwrap().clone();
    training.insert("purpose".to_owned(), Value::String("training".to_owned()));
    training.remove("training");
    let training = seal_plan(&Value::Object(training)).unwrap();
    assert_eq!(
        validate_execution_plan(&training, &schema)
            .unwrap_err()
            .code,
        "MISSING_TRAINING_CONFIGURATION"
    );
}

#[test]
fn nine_plans_are_rebuilt_by_one_rust_resolver() {
    check_contract_plan_fixtures(false);
}

#[test]
#[ignore = "explicit fixture authoring: cargo test -p uenv-server --test plan regenerate_contract_plan_fixtures -- --ignored --exact"]
fn regenerate_contract_plan_fixtures() {
    check_contract_plan_fixtures(true);
}

fn write_fixture(path: impl AsRef<Path>, value: &Value) {
    let path = path.as_ref();
    if read(path) != *value {
        fs::write(
            path,
            format!("{}\n", serde_json::to_string_pretty(value).unwrap()),
        )
        .unwrap();
    }
}

fn check_contract_plan_fixtures(regenerate: bool) {
    let mut schema = ContractSchema::bundled();
    let generated = design_root().join("tests/fixtures/contracts");
    let mut packages: Vec<PathBuf> = fs::read_dir(generated.join("packages"))
        .unwrap()
        .filter_map(|entry| {
            let path = entry.unwrap().path();
            (path.join("manifest.json").exists()
                && generated
                    .join("episodes")
                    .join(path.file_name().unwrap())
                    .is_dir())
            .then_some(path)
        })
        .collect();
    packages.sort();
    assert_eq!(packages.len(), 9);
    for package in &packages {
        for entry in fs::read_dir(package.join("schemas")).unwrap() {
            schema
                .register_extension(read(entry.unwrap().path()))
                .unwrap();
        }
    }
    let mut episodes: Vec<PathBuf> = fs::read_dir(generated.join("episodes"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.join("batch_request.json").exists())
        .collect();
    episodes.sort();
    assert_eq!(episodes.len(), 11);

    for episode_folder in episodes {
        let name = episode_folder.file_name().unwrap();
        let mut release = read(episode_folder.join("dataset_release.json"));
        let folder = packages
            .iter()
            .find(|folder| {
                read(folder.join("manifest.json"))["id"]
                    == release["manifest"]["dataset_package"]["id"]
            })
            .unwrap();
        let package = read(folder.join("manifest.json"));
        let component = json!({"id":package["id"],"version":package["version"],"digest":uenv_contracts::digest(&package).unwrap()});
        let mut expected = read(episode_folder.join("execution_plan.json"));
        if regenerate {
            // Rebind synthetic source data with the same canonical digest and
            // sample-index implementation used by normal dataset publications.
            let mut task = read(episode_folder.join("task.json"));
            task["input_digest"] = json!(uenv_contracts::digest(&task["input"]).unwrap());
            let mut episode = read(episode_folder.join("episode_request.json"));
            episode["task"] = task.clone();
            let mut sample = json!({"task":task});
            if let Some(private) = episode.get("private_data") {
                sample["private_data"] = private.clone();
            }
            release["manifest"]["dataset_package"] = component.clone();
            release["execution_index"] =
                json!({"samples":[uenv_common::dataset_catalog::sample_entry(&sample).unwrap()]});
            let samples = json!([sample]);
            release["manifest"]["files"][0]["digest"] =
                json!(uenv_contracts::digest(&samples).unwrap());
            release["manifest"]["files"][0]["size_bytes"] =
                json!(uenv_contracts::canonical_bytes(&samples).unwrap().len());
            release["manifest"]["execution_index"]["digest"] =
                json!(uenv_contracts::digest(&release["execution_index"]).unwrap());
            release["manifest"]["execution_index"]["size_bytes"] = json!(
                uenv_contracts::canonical_bytes(&release["execution_index"])
                    .unwrap()
                    .len()
            );
            episode["resolved_dataset"] = json!({"dataset":release["manifest"]["dataset"],"manifest_digest":uenv_contracts::digest(&release["manifest"]).unwrap()});
            let mut batch = read(episode_folder.join("batch_request.json"));
            batch["run_spec"] = read(episode_folder.join("run_spec.json"));
            batch["episodes"][0] = episode.clone();
            expected["dataset_package"] = component.clone();
            write_fixture(episode_folder.join("task.json"), &task);
            write_fixture(episode_folder.join("episode_request.json"), &episode);
            write_fixture(episode_folder.join("dataset_release.json"), &release);
            write_fixture(episode_folder.join("batch_request.json"), &batch);
        }
        let batch = read(episode_folder.join("batch_request.json"));
        validate_batch_submission(&batch, None, &schema).unwrap();
        validate_batch_submission(&batch, Some(&batch["run_spec"]), &schema).unwrap();
        let run = &batch["run_spec"];
        let episode = &batch["episodes"][0];
        assert_eq!(*run, read(episode_folder.join("run_spec.json")));
        assert_eq!(*episode, read(episode_folder.join("episode_request.json")));
        assert_eq!(episode["task"], read(episode_folder.join("task.json")));
        assert_eq!(expected["dataset_package"], component);
        schema
            .validate("TypedConfig", &episode["task"]["input"])
            .unwrap();
        if let Some(private) = episode.get("private_data") {
            schema.validate("TypedConfig", private).unwrap();
        }
        let task_schema = package["task_schema"].as_str().unwrap();
        let mut catalog = ComponentCatalog::default();

        let private_schemas = package
            .get("private_schema")
            .and_then(Value::as_str)
            .into_iter()
            .map(str::to_owned)
            .collect();
        let role_config_schemas = package["config_schemas"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(role, schema)| (role.clone(), schema.as_str().unwrap().to_owned()))
            .collect();
        catalog
            .insert(ComponentMetadata {
                component: expected["dataset_package"].clone(),
                roles: BTreeSet::from(["environment".to_owned(), "scorer".to_owned()]),
                role_config_schemas,
                required_capabilities: strings(&package, "required_capabilities"),
                task_schemas: BTreeSet::from([task_schema.to_owned()]),
                private_schemas,

                tool: None,

                requires_internet_access: package["internet_access"].as_bool().unwrap(),

                requires_scoring_internet_access: package["scoring_internet_access"]
                    .as_bool()
                    .unwrap_or(false),

                supports_internet_access: false,
                resource_prior: package.get("resource_prior").cloned(),
            })
            .unwrap();
        insert_component(
            &mut catalog,
            expected["agent"]["implementation"].clone(),
            "agent",
            run["agent"]["config"]["schema_ref"].as_str().unwrap(),
            task_schema,
            None,
        );
        insert_component(
            &mut catalog,
            expected["backend"]["implementation"].clone(),
            "backend",
            "",
            task_schema,
            None,
        );

        for tool in expected["tools"].as_array().unwrap() {
            insert_component(
                &mut catalog,
                tool["implementation"].clone(),
                "tool",
                tool["config"]["schema_ref"].as_str().unwrap(),
                task_schema,
                Some(ToolMetadata {
                    native_agent: tool.get("native_agent").cloned(),
                    execution_scope: tool["execution_scope"].as_str().unwrap().to_owned(),
                    required_capabilities: strings(tool, "required_capabilities"),
                }),
            );
        }
        let required_names = if expected["tools"].as_array().unwrap().is_empty() {
            BTreeSet::new()
        } else {
            BTreeSet::from(["finish".to_owned()])
        };
        let profile = AgentToolProfile {
            agent: expected["agent"]["implementation"].clone(),
            required_names,
        };
        let mut datasets = uenv_common::dataset_catalog::DatasetCatalog::default();
        datasets
            .insert(
                serde_json::from_value(read(episode_folder.join("dataset_release.json"))).unwrap(),
                &schema,
            )
            .unwrap();
        let resolver = PlanResolver {
            datasets: &datasets,
            schema: &schema,
            catalog: &catalog,
            agent_profile: Some(&profile),
        };
        let rebuilt = resolver
            .resolve(episode, run, 1_800_000_000_000)
            .unwrap_or_else(|error| panic!("{}: {}", folder.display(), error.code));
        if regenerate {
            write_fixture(episode_folder.join("execution_plan.json"), &rebuilt);
            expected = rebuilt.clone();
        }
        assert_eq!(rebuilt, expected, "{}", folder.display());
        validate_execution_plan(&rebuilt, &schema).unwrap();
        // Unscored collection must not load private scoring material, even
        // when a reused sample contains an unavailable private schema.
        let mut collection = run.clone();
        collection["purpose"] = json!("trajectory_collection");
        collection["run_id"] = json!("collection-test");
        collection["scoring"] = json!({"enabled": false});
        let mut source = episode.clone();
        source["private_data"] = json!({"schema_ref": "unavailable-private-schema", "data": {
            "answer": "private"
        }});
        let unscored = resolver
            .resolve(&source, &collection, 1_800_000_000_000)
            .unwrap();
        assert_eq!(unscored["scoring"]["enabled"], false);
        assert!(unscored.get("private_data").is_none());
        validate_execution_plan(&unscored, &schema).unwrap();
        let mut wrong = unscored.clone();
        wrong["purpose"] = json!("evaluation");
        assert_eq!(
            validate_execution_plan(&seal_plan(&wrong).unwrap(), &schema)
                .unwrap_err()
                .code,
            "SCORING_REQUIRED"
        );
        wrong["purpose"] = json!("trajectory_collection");
        wrong["training"] = json!({});
        assert_eq!(
            validate_execution_plan(&seal_plan(&wrong).unwrap(), &schema)
                .unwrap_err()
                .code,
            "UNEXPECTED_TRAINING_CONFIGURATION"
        );
        let mut multi = batch.clone();
        let mut second = episode.clone();
        second["request_id"] = json!("second-request");
        second["episode_id"] = json!("second-episode");
        second["sample_index"] = json!(1);
        multi["episodes"].as_array_mut().unwrap().push(second);
        validate_batch_submission(&multi, Some(run), &schema).unwrap();
        let second_plan = resolver
            .resolve(&multi["episodes"][1], &multi["run_spec"], 1_800_000_000_000)
            .unwrap();
        let mut expected_second = expected.clone();
        expected_second["episode_id"] = json!("second-episode");
        assert_eq!(second_plan, seal_plan(&expected_second).unwrap());
        if name == "gsm8k" {
            let identities = [
                expected["dataset_package"].clone(),
                expected["agent"]["implementation"].clone(),
                expected["backend"]["implementation"].clone(),
            ];
            let mut prior_catalog = ComponentCatalog::default();
            for identity in identities.iter().chain(
                expected["tools"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|tool| &tool["implementation"]),
            ) {
                let mut metadata = catalog.get(identity).unwrap().clone();
                if identity == &expected["dataset_package"] {
                    metadata.resource_prior = Some(json!({
                        "cpu_cores":1,"memory_bytes":4294967296u64,
                        "disk_bytes":1073741824u64,"process_limit":64
                    }));
                }
                prior_catalog.insert(metadata).unwrap();
            }
            let prior_resolver = PlanResolver {
                datasets: &datasets,
                schema: &schema,
                catalog: &prior_catalog,
                agent_profile: Some(&profile),
            };
            let prior_plan = prior_resolver
                .resolve(episode, run, 1_800_000_000_000)
                .unwrap();
            assert_eq!(
                prior_plan["scheduling_prior"]["memory_bytes"],
                4294967296u64
            );
            validate_execution_plan(&prior_plan, &schema).unwrap();

            for task_network in [false, true] {
                for scoring_network in [false, true] {
                    let mut policies = ComponentCatalog::default();
                    for identity in &identities {
                        let mut metadata = catalog.get(identity).unwrap().clone();
                        if identity == &expected["dataset_package"] {
                            metadata.requires_internet_access = task_network;
                            metadata.requires_scoring_internet_access = scoring_network;
                        }
                        policies.insert(metadata).unwrap();
                    }
                    let policy_resolver = PlanResolver {
                        catalog: &policies,
                        ..resolver
                    };
                    let locked = policy_resolver
                        .resolve(episode, run, 1_800_000_000_000)
                        .unwrap();
                    assert_eq!(locked["internet_access"], task_network);
                    assert_eq!(
                        locked
                            .get("scoring_internet_access")
                            .and_then(Value::as_bool)
                            .unwrap_or(false),
                        scoring_network
                    );
                    assert_eq!(
                        strings(&locked, "required_capabilities").contains("internet_access.v1"),
                        task_network || scoring_network
                    );
                    validate_execution_plan(&locked, &schema).unwrap();
                    let retried = retry_execution_plan(&locked, &schema, 1, 2).unwrap();
                    assert_eq!(
                        retried.get("scoring_internet_access"),
                        locked.get("scoring_internet_access")
                    );
                    let unscored = policy_resolver
                        .resolve(&source, &collection, 1_800_000_000_000)
                        .unwrap();
                    assert!(unscored.get("scoring_internet_access").is_none());
                    assert_eq!(unscored["internet_access"], task_network);
                    if scoring_network && !task_network {
                        let mut offline = ComponentCatalog::default();
                        for identity in &identities {
                            let mut metadata = policies.get(identity).unwrap().clone();
                            if identity == &expected["backend"]["implementation"] {
                                metadata.supports_internet_access = false;
                            }
                            offline.insert(metadata).unwrap();
                        }
                        let offline_resolver = PlanResolver {
                            catalog: &offline,
                            ..policy_resolver
                        };
                        assert_eq!(
                            offline_resolver
                                .resolve(episode, run, 1_800_000_000_000)
                                .unwrap_err()
                                .code,
                            "INTERNET_ACCESS_UNAVAILABLE"
                        );
                    }
                }
            }
        }
    }
}

#[test]
fn batch_submission_checks_config_reuse_and_member_identity() {
    let schema = ContractSchema::bundled();
    let batch =
        read(design_root().join("tests/fixtures/contracts/episodes/gsm8k/batch_request.json"));
    let stored = batch["run_spec"].clone();
    let mut changed = batch.clone();
    changed["run_spec"]["limits"]["max_generations"] = json!(2);
    assert_eq!(
        validate_batch_submission(&changed, Some(&stored), &schema)
            .unwrap_err()
            .code,
        "RUN_CONFIG_CONFLICT"
    );
    assert_eq!(stored, batch["run_spec"]);
    let mut next = batch.clone();
    next["batch_id"] = json!("next-batch");
    next["episodes"][0]["batch_id"] = json!("next-batch");
    validate_batch_submission(&next, Some(&stored), &schema).unwrap();
    for (field, value, code) in [
        ("batch_id", json!("wrong-batch"), "BATCH_ID_MISMATCH"),
        ("sample_index", json!(1), "SAMPLE_INDEX_MISMATCH"),
        (
            "run_id",
            json!("override"),
            "UNKNOWN_FIELD:EpisodeRequest.run_id",
        ),
        (
            "run_spec",
            stored.clone(),
            "UNKNOWN_FIELD:EpisodeRequest.run_spec",
        ),
    ] {
        let mut invalid = batch.clone();
        invalid["episodes"][0][field] = value;
        assert_eq!(
            validate_batch_submission(&invalid, None, &schema)
                .unwrap_err()
                .code,
            code
        );
    }
    let mut empty = batch.clone();
    empty["episodes"] = json!([]);
    assert_eq!(
        validate_batch_submission(&empty, None, &schema)
            .unwrap_err()
            .code,
        "EMPTY_BATCH"
    );
    for field in ["request_id", "episode_id"] {
        let mut duplicate = batch.clone();
        let mut second = duplicate["episodes"][0].clone();
        second["sample_index"] = json!(1);
        second["request_id"] = json!("different-request");
        second["episode_id"] = json!("different-episode");
        second[field] = duplicate["episodes"][0][field].clone();
        duplicate["episodes"].as_array_mut().unwrap().push(second);
        assert_eq!(
            validate_batch_submission(&duplicate, None, &schema)
                .unwrap_err()
                .code,
            "DUPLICATE_BATCH_MEMBER"
        );
    }
}

#[test]
fn scoring_switch_and_package_selection_have_no_overrides() {
    let schema = ContractSchema::bundled();
    let baseline =
        read(design_root().join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"));
    for (field, value, expected) in [
        (
            "implementation",
            json!({"id": "other/package", "version": "2"}),
            "UNKNOWN_SCORING_FIELD",
        ),
        ("enabled", json!(false), "SCORING_REQUIRED"),
        ("config", json!({}), "UNKNOWN_SCORING_FIELD"),
        ("enabled", json!("false"), "INVALID_SCORING_ENABLED"),
    ] {
        let mut invalid = baseline.clone();
        invalid["scoring"][field] = value;
        let error = validate_execution_plan(&seal_plan(&invalid).unwrap(), &schema).unwrap_err();
        assert_eq!(error.code, expected);
    }
    let mut invalid = baseline.clone();
    invalid["environment"] = json!({});
    assert_eq!(
        validate_execution_plan(&seal_plan(&invalid).unwrap(), &schema)
            .unwrap_err()
            .code,
        "UNKNOWN_FIELD:ExecutionPlan.environment"
    );
    let mut invalid = baseline.clone();
    invalid["scorer"] = json!({"implementation": baseline["dataset_package"]});
    assert_eq!(
        validate_execution_plan(&seal_plan(&invalid).unwrap(), &schema)
            .unwrap_err()
            .code,
        "UNKNOWN_FIELD:ExecutionPlan.scorer"
    );
}

#[test]
fn retry_changes_only_attempt_and_digest() {
    let schema = ContractSchema::bundled();
    let path = design_root().join("tests/fixtures/contracts/episodes/gsm8k/execution_plan.json");
    let first = read(path);
    let second = retry_execution_plan(&first, &schema, 1, 2).unwrap();
    assert_eq!(second["attempt_id"], 2);
    let mut first_without = first.as_object().unwrap().clone();
    let mut second_without = second.as_object().unwrap().clone();
    first_without.remove("attempt_id");
    second_without.remove("attempt_id");
    first_without.remove("plan_digest");
    second_without.remove("plan_digest");
    assert_eq!(first_without, second_without);
    assert_eq!(seal_plan(&second).unwrap(), second);
}

#[test]
fn contract_is_the_only_wire_field_dictionary() {
    let schema = ContractSchema::bundled();
    let plan_fields = schema.fields("ExecutionPlan").unwrap();
    assert!(plan_fields.contains("runtime"));
    for alias in [
        "dependencies",
        "env_type",
        "sandbox_mode",
        "agent_pool_id",
        "score_config",
        "task_view",
    ] {
        assert!(!plan_fields.contains(alias));
    }
    let score_fields = schema.fields("ScoreResult").unwrap();
    assert_eq!(
        score_fields,
        BTreeSet::from([
            "error".to_owned(),
            "evidence".to_owned(),
            "generation_rewards".to_owned(),
            "metrics".to_owned(),
            "reward".to_owned(),
            "scorer".to_owned(),
            "status".to_owned(),
            "success".to_owned(),
        ])
    );
}

#[test]
fn users_cannot_override_package_scoring_network_policy() {
    let schema = ContractSchema::bundled();
    let baseline =
        read(design_root().join("tests/fixtures/contracts/episodes/gsm8k/batch_request.json"));
    for value in [json!(true), json!(false)] {
        let mut batch = baseline.clone();
        batch["run_spec"]["scoring_internet_access"] = value.clone();
        assert_eq!(
            validate_batch_submission(&batch, None, &schema)
                .unwrap_err()
                .code,
            "UNKNOWN_FIELD:RunSpec.scoring_internet_access"
        );
        let mut batch = baseline.clone();
        batch["run_spec"]["scoring"]["scoring_internet_access"] = value;
        assert!(validate_batch_submission(&batch, None, &schema).is_err());
    }
}
