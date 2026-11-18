use std::collections::BTreeMap;
use std::collections::BTreeSet;
use std::sync::{Arc, OnceLock, RwLock};

use serde_json::Map;
use serde_json::Value;
use sha2::Digest;
use sha2::Sha256;

const CORE_SCHEMA: &str = include_str!("../../../contracts/uenv.schema.json");
include!(concat!(env!("OUT_DIR"), "/schemas.rs"));

/// Reads field names from the generated contract instead of declaring a second
/// Rust wire model. Full JSON Schema validation remains at RPC/package edges;
/// this executable reference adds the control-path semantic checks.
#[derive(Clone, Debug)]
pub struct ContractSchema {
    root: Arc<Value>,
    extensions: Arc<BTreeMap<String, Value>>,
    validators: Arc<RwLock<BTreeMap<String, Arc<jsonschema::Validator>>>>,
}

impl ContractSchema {
    pub fn bundled() -> Self {
        static BUNDLED: OnceLock<ContractSchema> = OnceLock::new();
        BUNDLED
            .get_or_init(|| {
                let mut schema = Self {
                    root: Arc::new(
                        serde_json::from_str(CORE_SCHEMA)
                            .expect("bundled contract must be valid JSON"),
                    ),
                    extensions: Arc::default(),
                    validators: Arc::default(),
                };
                for value in BUILTIN_SCHEMAS {
                    schema
                        .register_extension(
                            serde_json::from_str(value).expect("generated schema JSON"),
                        )
                        .expect("unique generated schema");
                }
                schema
            })
            .clone()
    }

    /// Persist the verified, attempt-local schema set with the original claim.
    pub fn extensions(&self) -> impl Iterator<Item = &Value> {
        self.extensions.values()
    }

    pub fn register_extension(&mut self, schema: Value) -> Result<()> {
        if !jsonschema::meta::try_is_valid(&schema).unwrap_or(false) {
            return Err(ControlError::new("INVALID_EXTENSION_SCHEMA"));
        }
        let id = string(&schema, "$id")?.to_owned();
        if id.is_empty() || Some(id.as_str()) == self.root["$id"].as_str() {
            return Err(ControlError::new("INVALID_EXTENSION_SCHEMA_ID"));
        }
        if let Some(existing) = self.extensions.get(&id) {
            return if existing == &schema {
                Ok(())
            } else {
                Err(ControlError::new("SCHEMA_VERSION_CONFLICT"))
            };
        }
        Arc::make_mut(&mut self.extensions).insert(id, schema);
        // Clones may share validators only while their registries are identical.
        self.validators = Arc::default();
        Ok(())
    }

    /// Full validation at the external boundary, using only already verified
    /// schemas. Unknown resources never trigger an implicit network download.
    pub fn validate(&self, name: &str, value: &Value) -> Result<()> {
        self.validator(name)?
            .validate(value)
            .map_err(|_| ControlError::new(format!("INVALID_CONTRACT:{name}")))
    }

    /// Reuse compiled validators across requests and identical registry clones.
    pub fn validator(&self, name: &str) -> Result<Arc<jsonschema::Validator>> {
        self.definition(name)?;
        if let Some(validator) = self
            .validators
            .read()
            .map_err(|_| ControlError::new("SCHEMA_CACHE_LOCK_POISONED"))?
            .get(name)
        {
            return Ok(validator.clone());
        }
        let mut validators = self
            .validators
            .write()
            .map_err(|_| ControlError::new("SCHEMA_CACHE_LOCK_POISONED"))?;
        if let Some(validator) = validators.get(name) {
            return Ok(validator.clone());
        }
        let validator = Arc::new(self.compile_validator(name)?);
        validators.insert(name.to_owned(), validator.clone());
        Ok(validator)
    }

    fn compile_validator(&self, name: &str) -> Result<jsonschema::Validator> {
        let mut document = self.root.as_ref().clone();
        let mut locations =
            BTreeMap::from([(string(&self.root, "$id")?.to_owned(), "#".to_owned())]);
        for (i, id) in self.extensions.keys().enumerate() {
            locations.insert(id.clone(), format!("#/$defs/extension_{i}"));
        }
        fn rewrite(
            value: &mut Value,
            base: &str,
            locations: &BTreeMap<String, String>,
        ) -> Result<()> {
            match value {
                Value::Object(map) => {
                    map.remove("$id");
                    if let Some(Value::String(reference)) = map.get_mut("$ref") {
                        let (uri, fragment) = reference
                            .split_once('#')
                            .unwrap_or((reference.as_str(), ""));
                        let prefix = if uri.is_empty() {
                            base
                        } else {
                            locations
                                .get(uri)
                                .ok_or_else(|| ControlError::new("UNKNOWN_SCHEMA_REFERENCE"))?
                        };
                        *reference = format!("{prefix}{fragment}");
                    }
                    for child in map.values_mut() {
                        rewrite(child, base, locations)?;
                    }
                }
                Value::Array(values) => {
                    for child in values {
                        rewrite(child, base, locations)?;
                    }
                }
                _ => (),
            }
            Ok(())
        }
        rewrite(&mut document, "#", &locations)?;
        for (i, (id, schema)) in self.extensions.iter().enumerate() {
            let mut schema = schema.clone();
            rewrite(&mut schema, &locations[id], &locations)?;
            document["$defs"][format!("extension_{i}")] = schema;
        }
        document["$defs"]["TypedConfig"] = serde_json::json!({"oneOf":self.extensions.keys().map(|id|serde_json::json!({
            "type":"object","properties":{"schema_ref":{"const":id},"data":{"$ref":locations[id]}},
            "required":["schema_ref","data"],"additionalProperties":false
        })).collect::<Vec<_>>()});
        if self.extensions.is_empty() {
            document["$defs"]["TypedConfig"] = Value::Bool(false);
        }
        self.definition(name)?;
        document["$ref"] = Value::String(format!("#/$defs/{name}"));
        let validator = jsonschema::validator_for(&document).map_err(|error| {
            eprintln!("Schema compilation failed for {name}: {error}");
            ControlError::new("INVALID_REGISTERED_SCHEMA")
        })?;
        Ok(validator)
    }

    pub fn has_extension(&self, id: &str) -> bool {
        self.extensions.contains_key(id)
    }

    pub fn definition(&self, name: &str) -> Result<&Value> {
        self.root
            .get("$defs")
            .and_then(|v| v.get(name))
            .ok_or_else(|| ControlError::new(format!("UNKNOWN_CONTRACT:{name}")))
    }

    /// Enforces the contract's required and allowed top-level fields. Nested
    /// values are checked by their owning boundary or full JSON Schema validator.
    pub fn validate_shape(&self, name: &str, value: &Value) -> Result<()> {
        let definition = self.definition(name)?;
        let object = value
            .as_object()
            .ok_or_else(|| ControlError::new(format!("{name}_MUST_BE_OBJECT")))?;
        let properties = definition
            .get("properties")
            .and_then(Value::as_object)
            .ok_or_else(|| ControlError::new(format!("{name}_HAS_NO_PROPERTIES")))?;
        let required: BTreeSet<&str> = definition
            .get("required")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .collect();

        for field in &required {
            if !object.contains_key(*field) {
                return Err(ControlError::new(format!("MISSING_FIELD:{name}.{field}")));
            }
        }
        for field in object.keys() {
            if !properties.contains_key(field) {
                return Err(ControlError::new(format!("UNKNOWN_FIELD:{name}.{field}")));
            }
        }
        if name == "ContentPart" {
            let kind = string(value, "kind")?;
            let known = properties["kind"]["enum"]
                .as_array()
                .is_some_and(|values| values.iter().any(|v| v == kind));
            if !known || object.len() != 2 || !object.contains_key(kind) {
                return Err(ControlError::new("INVALID_CONTENT_PART"));
            }
            match kind {
                "text" => {
                    string(value, "text")?;
                }
                "artifact" => self.validate_shape("ArtifactRef", &value["artifact"])?,
                "structured" => {
                    self.validate_shape("TypedConfig", &value["structured"])?;
                    string(&value["structured"], "schema_ref")?;
                    if !value["structured"]["data"].is_object() {
                        return Err(ControlError::new("STRUCTURED_CONTENT_MUST_BE_MODEL"));
                    }
                }
                _ => unreachable!(),
            }
        } else if name == "ToolResult" {
            self.validate_shape("Observation", &value["observation"])?;
            let status = string(value, "status")?;
            if !["ok", "error", "timeout", "cancelled"].contains(&status) {
                return Err(ControlError::new("INVALID_TOOL_RESULT_STATUS"));
            }
            bool_field(value, "output_truncated")?;
        } else if name == "Observation" {
            for part in array(value, "content")? {
                self.validate_shape("ContentPart", part)?;
            }
            bool_field(value, "terminated")?;
            bool_field(value, "episode_truncated")?;
        }
        Ok(())
    }

    pub fn fields(&self, name: &str) -> Result<BTreeSet<String>> {
        Ok(self
            .definition(name)?
            .get("properties")
            .and_then(Value::as_object)
            .ok_or_else(|| ControlError::new(format!("{name}_HAS_NO_PROPERTIES")))?
            .keys()
            .cloned()
            .collect())
    }
}

pub fn canonical_bytes(value: &Value) -> Result<Vec<u8>> {
    canonical_json::encode(value)
}

pub fn digest(value: &Value) -> Result<String> {
    let bytes = canonical_bytes(value)?;
    Ok(digest_bytes(&bytes))
}

pub fn digest_bytes(bytes: &[u8]) -> String {
    format!("sha256:{:x}", Sha256::digest(bytes))
}

pub fn object<'a>(value: &'a Value, name: &str) -> Result<&'a Map<String, Value>> {
    value
        .as_object()
        .ok_or_else(|| ControlError::new(format!("{name}_MUST_BE_OBJECT")))
}

pub fn array<'a>(value: &'a Value, field: &str) -> Result<&'a Vec<Value>> {
    value
        .get(field)
        .and_then(Value::as_array)
        .ok_or_else(|| ControlError::new(format!("INVALID_FIELD:{field}")))
}

pub fn string<'a>(value: &'a Value, field: &str) -> Result<&'a str> {
    value
        .get(field)
        .and_then(Value::as_str)
        .ok_or_else(|| ControlError::new(format!("INVALID_FIELD:{field}")))
}

pub fn u64_field(value: &Value, field: &str) -> Result<u64> {
    value
        .get(field)
        .and_then(Value::as_u64)
        .ok_or_else(|| ControlError::new(format!("INVALID_FIELD:{field}")))
}

pub fn bool_field(value: &Value, field: &str) -> Result<bool> {
    value
        .get(field)
        .and_then(Value::as_bool)
        .ok_or_else(|| ControlError::new(format!("INVALID_FIELD:{field}")))
}

use thiserror::Error;

#[derive(Clone, Debug, Error, PartialEq, Eq)]
#[error("{code}")]
pub struct ControlError {
    pub code: String,
    pub retryable: bool,
    pub phase: Option<&'static str>,
    pub operation_id: Option<String>,
    pub diagnostic_ref: Option<Value>,
}

impl ControlError {
    pub fn new(code: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            retryable: false,
            phase: None,
            operation_id: None,
            diagnostic_ref: None,
        }
    }

    pub fn retryable(code: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            retryable: true,
            phase: None,
            operation_id: None,
            diagnostic_ref: None,
        }
    }

    pub fn in_phase(mut self, phase: &'static str) -> Self {
        if self.phase.is_none() {
            self.phase = Some(phase);
        }
        self
    }

    pub fn with_diagnostic(mut self, reference: Value) -> Self {
        self.diagnostic_ref = Some(reference);
        self
    }

    pub fn with_operation(mut self, operation_id: impl Into<String>) -> Self {
        self.operation_id = Some(operation_id.into());
        self
    }
}

pub type Result<T> = std::result::Result<T, ControlError>;

pub mod protocol {
    include!(concat!(env!("OUT_DIR"), "/uenv.v1.rs"));
}

pub mod wire;

mod canonical_json;

pub fn same_json(a: &Value, b: &Value) -> Result<bool> {
    Ok(canonical_bytes(a)? == canonical_bytes(b)?)
}

/// Hub HTTP administration contracts; kept outside generated gRPC messages.
pub mod hub_http;
