//! Validate instantiated tools before Agent execution.
use serde_json::Value;
use std::collections::BTreeMap;
use uenv_contracts::{ControlError, Result, string};

pub fn verify_actual_tools(expected: &[Value], actual: &[Value]) -> Result<()> {
    fn routes(values: &[Value]) -> Result<BTreeMap<String, Value>> {
        let mut routes = BTreeMap::new();
        for value in values {
            let name = string(value, "name")?.to_owned();
            if routes.insert(name, value.clone()).is_some() {
                return Err(ControlError::new("DUPLICATE_ACTUAL_TOOL_NAME"));
            }
        }
        Ok(routes)
    }
    if routes(expected)? != routes(actual)? {
        return Err(ControlError::new("ACTUAL_TOOL_ROUTING_MISMATCH"));
    }
    Ok(())
}
