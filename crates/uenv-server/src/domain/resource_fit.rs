//! Pure resource arithmetic. Integer resources never pass through f64.
use serde_json::Value;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;

pub fn fits(capacity: &Value, allocations: &[Value]) -> Result<bool> {
    for field in ["memory_bytes", "disk_bytes", "process_limit"] {
        let limit = capacity[field]
            .as_u64()
            .ok_or_else(|| ControlError::new("INVALID_RESOURCE_CAPACITY"))?
            as u128;
        let mut used = 0u128;
        for item in allocations {
            used = used
                .checked_add(
                    item[field]
                        .as_u64()
                        .ok_or_else(|| ControlError::new("INVALID_RESOURCE_REQUIREMENT"))?
                        as u128,
                )
                .ok_or_else(|| ControlError::new("RESOURCE_OVERFLOW"))?;
        }
        if used > limit {
            return Ok(false);
        }
    }
    decimal_sum_fits(
        &capacity["cpu_cores"],
        &allocations
            .iter()
            .map(|v| &v["cpu_cores"])
            .collect::<Vec<_>>(),
    )
}
// Canonical JSON represents decimals without exponents. Add their decimal
// digits exactly, so 0.1+0.2 fits 0.3 and integer byte counts keep all bits.
fn decimal_sum_fits(limit: &Value, values: &[&Value]) -> Result<bool> {
    fn decimal(v: &Value) -> Result<(String, usize)> {
        if !v.is_number() {
            return Err(ControlError::new("INVALID_CPU_RESOURCE"));
        }
        let s = String::from_utf8(canonical_bytes(v)?)
            .map_err(|_| ControlError::new("INVALID_CPU_RESOURCE"))?;
        if s.starts_with('-') {
            return Err(ControlError::new("INVALID_CPU_RESOURCE"));
        }
        let fraction = s.split_once('.').map_or(0, |(_, b)| b.len());
        Ok((
            s.replace('.', "").trim_start_matches('0').to_owned(),
            fraction,
        ))
    }
    let limit = decimal(limit)?;
    let parsed = values
        .iter()
        .map(|v| decimal(v))
        .collect::<Result<Vec<_>>>()?;
    let scale = parsed
        .iter()
        .map(|v| v.1)
        .chain([limit.1])
        .max()
        .unwrap_or(0);
    let digits = |v: &(String, usize)| -> Vec<u8> {
        let s = format!("{}{}", v.0, "0".repeat(scale - v.1));
        s.bytes().rev().map(|b| b - b'0').collect()
    };
    let mut total = vec![0u8];
    for value in parsed {
        let d = digits(&value);
        total.resize(total.len().max(d.len()) + 1, 0);
        let mut carry = 0;
        for (i, slot) in total.iter_mut().enumerate() {
            let n = *slot + d.get(i).copied().unwrap_or(0) + carry;
            *slot = n % 10;
            carry = n / 10;
        }
    }
    let mut bound = digits(&limit);
    while total.last() == Some(&0) {
        total.pop();
    }
    while bound.last() == Some(&0) {
        bound.pop();
    }
    Ok(total.len() < bound.len()
        || (total.len() == bound.len() && total.iter().rev().cmp(bound.iter().rev()).is_le()))
}

pub fn compatible(worker: &Value, plan: &Value) -> bool {
    let Some(capabilities) = worker["capabilities"].as_array() else {
        return false;
    };
    let Some(required) = plan["required_capabilities"].as_array() else {
        return false;
    };
    if required.iter().any(|v| !capabilities.contains(v)) {
        return false;
    }
    let Some(components) = worker["components"].as_array() else {
        return false;
    };
    [
        &plan["dataset_package"],
        &plan["agent"]["implementation"],
        &plan["backend"]["implementation"],
    ]
    .into_iter()
    .chain(
        plan["tools"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|t| &t["implementation"]),
    )
    .all(|v| components.contains(v))
}
