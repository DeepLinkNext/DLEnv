use serde_json::Value;
use std::collections::BTreeSet;
pub fn collect_references(value: &Value, references: &mut BTreeSet<Vec<u8>>) {
    match value {
        Value::Object(map) => {
            if ["uri", "digest", "size_bytes", "media_type"]
                .iter()
                .all(|field| map.contains_key(*field))
            {
                if let Ok(bytes) = crate::contracts::canonical_bytes(value) {
                    references.insert(bytes);
                }
            } else {
                for child in map.values() {
                    collect_references(child, references);
                }
            }
        }
        Value::Array(values) => {
            for child in values {
                collect_references(child, references);
            }
        }
        _ => (),
    }
}
