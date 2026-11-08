//! Pure resource arithmetic. Integer resources never pass through f64.
use serde_json::{Value, json};
use uenv_contracts::ControlError;
use uenv_contracts::Result;
use uenv_contracts::canonical_bytes;

/// Project physical capacity charges without changing execution/file quotas.
/// Only upgraded built-in tmpfs backends include workspace pages in task RAM.
/// Instances, unknown storage backends and old Workers retain disk admission.
pub fn allocation(worker: &Value, plan: &Value, resources: &Value) -> Value {
    let mut charged = resources.clone();
    if worker["workspace_memory_accounting"] == "task_cgroup_v1"
        && matches!(
            plan.pointer("/backend/implementation/id")
                .and_then(Value::as_str),
            Some("backends/process" | "backends/docker" | "backends/podman")
        )
        && plan["execution_kind"] != "instance_interaction"
    {
        charged["disk_bytes"] = serde_json::json!(0);
    }
    charged
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct Natural(Vec<u8>);

impl Natural {
    fn zero() -> Self {
        Self(Vec::new())
    }

    fn from_digits(value: &str) -> Self {
        let mut digits = value
            .bytes()
            .rev()
            .map(|digit| digit - b'0')
            .collect::<Vec<_>>();
        while digits.last() == Some(&0) {
            digits.pop();
        }
        Self(digits)
    }

    fn multiply_power_of_ten(&mut self, exponent: usize) {
        if !self.0.is_empty() {
            self.0.splice(0..0, std::iter::repeat_n(0, exponent));
        }
    }

    fn add_assign(&mut self, other: &Self) {
        let length = self.0.len().max(other.0.len());
        self.0.resize(length + 1, 0);
        let mut carry = 0;
        for index in 0..length {
            let sum = self.0[index] + other.0.get(index).copied().unwrap_or(0) + carry;
            self.0[index] = sum % 10;
            carry = sum / 10;
        }
        self.0[length] = carry;
        while self.0.last() == Some(&0) {
            self.0.pop();
        }
    }

    fn multiply(&self, other: &Self) -> Self {
        if self.0.is_empty() || other.0.is_empty() {
            return Self::zero();
        }
        let mut digits = vec![0u32; self.0.len() + other.0.len() + 1];
        for (left_index, left) in self.0.iter().enumerate() {
            for (right_index, right) in other.0.iter().enumerate() {
                digits[left_index + right_index] += u32::from(*left) * u32::from(*right);
            }
        }
        for index in 0..digits.len() - 1 {
            let carry = digits[index] / 10;
            digits[index] %= 10;
            digits[index + 1] += carry;
        }
        while digits.last() == Some(&0) {
            digits.pop();
        }
        Self(digits.into_iter().map(|digit| digit as u8).collect())
    }

    fn decimal_string(&self, scale: usize) -> String {
        let mut value = if self.0.is_empty() {
            "0".to_owned()
        } else {
            self.0
                .iter()
                .rev()
                .map(|digit| char::from(b'0' + *digit))
                .collect()
        };
        if scale == 0 {
            return value;
        }
        if value.len() <= scale {
            value = format!("{}{}", "0".repeat(scale + 1 - value.len()), value);
        }
        value.insert(value.len() - scale, '.');
        while value.ends_with('0') {
            value.pop();
        }
        if value.ends_with('.') {
            value.pop();
        }
        value
    }
}

impl Ord for Natural {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.0
            .len()
            .cmp(&other.0.len())
            .then_with(|| self.0.iter().rev().cmp(other.0.iter().rev()))
    }
}

impl PartialOrd for Natural {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct Ratio {
    numerator: Natural,
    denominator: Natural,
}

impl Ratio {
    fn compare(&self, other: &Self) -> std::cmp::Ordering {
        self.numerator
            .multiply(&other.denominator)
            .cmp(&other.numerator.multiply(&self.denominator))
    }
}

/// Shrink registered **memory** capacity by an exploration reserve ratio.
/// Used only for cold/provisional admissions while `resource_estimate` is on.
/// Only memory is taxed: it is the dynamically profiled dimension. CPU/disk/
/// process stay on the full registered advertisement (still subject to clamp).
pub fn apply_exploration_reserve(capacity: &Value, ratio: f64) -> Result<Value> {
    if !(ratio.is_finite() && ratio > 0.0) {
        return Ok(capacity.clone());
    }
    let keep = (1.0 - ratio.min(0.95)).max(0.05);
    let mut out = capacity.clone();
    if let Some(limit) = capacity.get("memory_bytes").and_then(Value::as_u64) {
        let scaled = ((limit as f64) * keep).floor() as u64;
        out["memory_bytes"] = json!(scaled.max(1).min(limit));
    }
    Ok(out)
}

/// Highest projected utilization among CPU, memory, disk and process capacity.
/// Values are compared with exact decimal arithmetic and are never converted to f64.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct DominantResourceUtilization(Ratio);

impl Ord for DominantResourceUtilization {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.0.compare(&other.0)
    }
}

impl PartialOrd for DominantResourceUtilization {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

/// First dimension whose summed requirement exceeds capacity, in the same
/// check order as `fits`. `None` means the allocations fit. Placement shadow
/// records this so bottleneck analysis can attribute rejections to the
/// dimension that actually blocked placement instead of guessing from
/// utilization alone.
pub fn rejection_reason(capacity: &Value, allocations: &[Value]) -> Result<Option<&'static str>> {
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
            return Ok(Some(field));
        }
    }
    if decimal_sum_fits(
        &capacity["cpu_cores"],
        &allocations
            .iter()
            .map(|v| &v["cpu_cores"])
            .collect::<Vec<_>>(),
    )? {
        Ok(None)
    } else {
        Ok(Some("cpu_cores"))
    }
}

/// Name of the dimension with the highest projected utilization, using the
/// same exact arithmetic as `dominant_utilization`.
pub fn dominant_dimension(capacity: &Value, allocations: &[Value]) -> Result<&'static str> {
    let mut dominant: Option<(&'static str, Ratio)> = None;
    for field in ["cpu_cores", "memory_bytes", "disk_bytes", "process_limit"] {
        let limit = decimal(&capacity[field], "INVALID_RESOURCE_CAPACITY")?;
        if limit.0 == Natural::zero() {
            return Err(ControlError::new("INVALID_RESOURCE_CAPACITY"));
        }
        let values = allocations
            .iter()
            .map(|allocation| decimal(&allocation[field], "INVALID_RESOURCE_REQUIREMENT"))
            .collect::<Result<Vec<_>>>()?;
        let scale = values
            .iter()
            .map(|value| value.1)
            .chain([limit.1])
            .max()
            .unwrap_or(0);
        let mut numerator = Natural::zero();
        for (mut value, fraction) in values {
            value.multiply_power_of_ten(scale - fraction);
            numerator.add_assign(&value);
        }
        let mut denominator = limit.0;
        denominator.multiply_power_of_ten(scale - limit.1);
        let utilization = Ratio {
            numerator,
            denominator,
        };
        if dominant
            .as_ref()
            .is_none_or(|(_, current)| utilization.compare(current).is_gt())
        {
            dominant = Some((field, utilization));
        }
    }
    Ok(dominant.unwrap().0)
}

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

/// Apply a conservative host-availability cap to dimensions with a trustworthy
/// heartbeat signal. Only reservations observed in that heartbeat are added
/// back, because `fits` also charges them. A pending/new dispatch must remain
/// charged against the reported headroom, including across scheduler ticks.
/// Missing dimensions retain registered capacity; CPU/process stay static.
pub fn clamp_to_available(
    registered: &Value,
    available: Option<&Value>,
    observed_reservations: &[Value],
) -> Result<Value> {
    let Some(available) = available else {
        return Ok(registered.clone());
    };
    let mut capacity = registered.clone();
    for field in ["memory_bytes", "disk_bytes"] {
        let Some(reported) = available.get(field).and_then(Value::as_u64) else {
            continue;
        };
        let reserved = observed_reservations.iter().try_fold(0u64, |total, item| {
            total
                .checked_add(
                    item.get(field)
                        .and_then(Value::as_u64)
                        .ok_or_else(|| ControlError::new("INVALID_RESOURCE_REQUIREMENT"))?,
                )
                .ok_or_else(|| ControlError::new("RESOURCE_OVERFLOW"))
        })?;
        let registered_limit = registered
            .get(field)
            .and_then(Value::as_u64)
            .ok_or_else(|| ControlError::new("INVALID_RESOURCE_CAPACITY"))?;
        capacity[field] =
            serde_json::json!(registered_limit.min(reported.saturating_add(reserved)));
    }
    Ok(capacity)
}

pub fn dominant_utilization(
    capacity: &Value,
    allocations: &[Value],
) -> Result<DominantResourceUtilization> {
    let mut dominant: Option<Ratio> = None;
    for field in ["cpu_cores", "memory_bytes", "disk_bytes", "process_limit"] {
        let limit = decimal(&capacity[field], "INVALID_RESOURCE_CAPACITY")?;
        if limit.0 == Natural::zero() {
            return Err(ControlError::new("INVALID_RESOURCE_CAPACITY"));
        }
        let values = allocations
            .iter()
            .map(|allocation| decimal(&allocation[field], "INVALID_RESOURCE_REQUIREMENT"))
            .collect::<Result<Vec<_>>>()?;
        let scale = values
            .iter()
            .map(|value| value.1)
            .chain([limit.1])
            .max()
            .unwrap_or(0);
        let mut numerator = Natural::zero();
        for (mut value, fraction) in values {
            value.multiply_power_of_ten(scale - fraction);
            numerator.add_assign(&value);
        }
        let mut denominator = limit.0;
        denominator.multiply_power_of_ten(scale - limit.1);
        let utilization = Ratio {
            numerator,
            denominator,
        };
        if dominant
            .as_ref()
            .is_none_or(|current| utilization.compare(current).is_gt())
        {
            dominant = Some(utilization);
        }
    }
    Ok(DominantResourceUtilization(dominant.unwrap()))
}

pub fn sum_cpu_cores(allocations: &[Value]) -> Result<String> {
    let parsed = allocations
        .iter()
        .map(|allocation| decimal(&allocation["cpu_cores"], "INVALID_CPU_RESOURCE"))
        .collect::<Result<Vec<_>>>()?;
    let scale = parsed.iter().map(|value| value.1).max().unwrap_or(0);
    let mut total = Natural::zero();
    for (mut value, fraction) in parsed {
        value.multiply_power_of_ten(scale - fraction);
        total.add_assign(&value);
    }
    Ok(total.decimal_string(scale))
}

fn decimal(value: &Value, error_code: &'static str) -> Result<(Natural, usize)> {
    if !value.is_number() {
        return Err(ControlError::new(error_code));
    }
    let text =
        String::from_utf8(canonical_bytes(value)?).map_err(|_| ControlError::new(error_code))?;
    if text.starts_with('-') {
        return Err(ControlError::new(error_code));
    }
    let fraction = text
        .split_once('.')
        .map_or(0, |(_, fraction)| fraction.len());
    Ok((Natural::from_digits(&text.replace('.', "")), fraction))
}
// Canonical JSON represents decimals without exponents. Add their decimal
// digits exactly, so 0.1+0.2 fits 0.3 and integer byte counts keep all bits.
fn decimal_sum_fits(limit: &Value, values: &[&Value]) -> Result<bool> {
    let limit = decimal(limit, "INVALID_CPU_RESOURCE")?;
    let parsed = values
        .iter()
        .map(|v| decimal(v, "INVALID_CPU_RESOURCE"))
        .collect::<Result<Vec<_>>>()?;
    let scale = parsed
        .iter()
        .map(|v| v.1)
        .chain([limit.1])
        .max()
        .unwrap_or(0);
    let digits = |v: &(Natural, usize)| -> Vec<u8> {
        let mut natural = v.0.clone();
        natural.multiply_power_of_ten(scale - v.1);
        natural.0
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
    if plan.get("checkpoint_resume").is_some_and(|v| !v.is_null())
        && !super::worker_capacity::checkpoint_supported(worker)
    {
        return false;
    }
    // Instance plans carry no dataset or catalog components; only the
    // plan's explicit capabilities constrain placement. The env-gateway
    // backend is a Worker runtime capability, not a catalog item.
    if plan["execution_kind"] == "instance_interaction" {
        let Some(capabilities) = worker["capabilities"].as_array() else {
            return false;
        };
        let Some(required) = plan["required_capabilities"].as_array() else {
            return false;
        };
        return required.iter().all(|value| capabilities.contains(value));
    }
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
    components.contains(&plan["backend"]["implementation"])
}

#[cfg(test)]
mod available_capacity_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn checkpoint_resume_requires_v2_without_restricting_ordinary_work() {
        let mut worker = json!({"capabilities":[],"components":[{"id":"backend"}]});
        let mut plan =
            json!({"required_capabilities":[],"backend":{"implementation":{"id":"backend"}}});
        assert!(compatible(&worker, &plan));
        plan["checkpoint_resume"] = json!({"state":{"version":2}});
        assert!(!compatible(&worker, &plan));
        worker["capabilities"] = json!(["checkpoint.v1"]);
        assert!(!compatible(&worker, &plan));
        worker["capabilities"] = json!(["checkpoint.v2"]);
        assert!(compatible(&worker, &plan));
    }

    #[test]
    fn tmpfs_is_charged_once_only_on_accounting_capable_workers() {
        let worker = json!({"workspace_memory_accounting":"task_cgroup_v1"});
        let plan = json!({"backend":{"implementation":{"id":"backends/process"}}});
        let resources =
            json!({"cpu_cores":1,"memory_bytes":100,"disk_bytes":9999,"process_limit":8});
        let charged = allocation(&worker, &plan, &resources);
        assert_eq!(charged["disk_bytes"], 0);
        assert_eq!(charged["memory_bytes"], 100);
        let capacity = json!({"cpu_cores":2,"memory_bytes":200,"disk_bytes":1,"process_limit":16});
        assert!(fits(&capacity, &[charged.clone(), charged.clone()]).unwrap());
        assert!(!fits(&capacity, &[charged.clone(), charged.clone(), charged]).unwrap());
        assert_eq!(allocation(&json!({}), &plan, &resources), resources);
        assert_eq!(
            allocation(
                &worker,
                &json!({"backend":{"implementation":{"id":"external/disk"}}}),
                &resources
            ),
            resources
        );
        assert_eq!(
            allocation(
                &worker,
                &json!({"execution_kind":"instance_interaction"}),
                &resources
            ),
            resources
        );
    }

    #[test]
    fn clamp_adds_known_reservations_back_and_preserves_untrusted_dimensions() {
        let registered =
            json!({"cpu_cores":8,"memory_bytes":1000,"disk_bytes":2000,"process_limit":64});
        let available = json!({"memory_bytes":100,"disk_bytes":250});
        let reservations =
            [json!({"memory_bytes":200,"disk_bytes":300,"cpu_cores":2,"process_limit":8})];
        let clamped = clamp_to_available(&registered, Some(&available), &reservations).unwrap();
        assert_eq!(
            clamped,
            json!({"cpu_cores":8,"memory_bytes":300,"disk_bytes":550,"process_limit":64})
        );
        assert!(
            fits(
                &clamped,
                &[json!({"cpu_cores":7,"memory_bytes":300,"disk_bytes":550,"process_limit":64})]
            )
            .unwrap()
        );
        assert!(
            !fits(
                &clamped,
                &[json!({"cpu_cores":9,"memory_bytes":300,"disk_bytes":550,"process_limit":64})]
            )
            .unwrap()
        );
    }

    #[test]
    fn rejection_reason_names_the_blocking_dimension() {
        let capacity =
            json!({"cpu_cores":2,"memory_bytes":1000,"disk_bytes":2000,"process_limit":64});
        assert_eq!(
            rejection_reason(
                &capacity,
                &[json!({"cpu_cores":1,"memory_bytes":500,"disk_bytes":100,"process_limit":8})]
            )
            .unwrap(),
            None
        );
        assert_eq!(
            rejection_reason(
                &capacity,
                &[json!({"cpu_cores":1,"memory_bytes":1500,"disk_bytes":100,"process_limit":8})]
            )
            .unwrap(),
            Some("memory_bytes")
        );
        assert_eq!(
            rejection_reason(
                &capacity,
                &[json!({"cpu_cores":3,"memory_bytes":500,"disk_bytes":100,"process_limit":8})]
            )
            .unwrap(),
            Some("cpu_cores")
        );
        assert_eq!(
            rejection_reason(
                &capacity,
                &[json!({"cpu_cores":1,"memory_bytes":500,"disk_bytes":100,"process_limit":65})]
            )
            .unwrap(),
            Some("process_limit")
        );
        assert_eq!(
            dominant_dimension(
                &capacity,
                &[json!({"cpu_cores":1,"memory_bytes":900,"disk_bytes":100,"process_limit":8})]
            )
            .unwrap(),
            "memory_bytes"
        );
        // fits and rejection_reason must agree on every case above.
        for allocations in [
            json!({"cpu_cores":1,"memory_bytes":500,"disk_bytes":100,"process_limit":8}),
            json!({"cpu_cores":1,"memory_bytes":1500,"disk_bytes":100,"process_limit":8}),
        ] {
            assert_eq!(
                fits(&capacity, &[allocations.clone()]).unwrap(),
                rejection_reason(&capacity, &[allocations])
                    .unwrap()
                    .is_none()
            );
        }
    }

    #[test]
    fn exploration_reserve_scales_memory_only() {
        let capacity =
            json!({"cpu_cores":10.0,"memory_bytes":1000,"disk_bytes":2000,"process_limit":100});
        let scaled = apply_exploration_reserve(&capacity, 0.2).unwrap();
        assert_eq!(scaled["memory_bytes"], 800);
        assert_eq!(scaled["disk_bytes"], 2000);
        assert_eq!(scaled["process_limit"], 100);
        assert_eq!(scaled["cpu_cores"], 10.0);
        assert_eq!(apply_exploration_reserve(&capacity, 0.0).unwrap(), capacity);
    }

    #[test]
    fn clamp_is_bounded_by_registration_and_missing_signal_is_noop() {
        let registered =
            json!({"cpu_cores":8,"memory_bytes":1000,"disk_bytes":2000,"process_limit":64});
        assert_eq!(
            clamp_to_available(&registered, None, &[]).unwrap(),
            registered
        );
        let available =
            json!({"memory_bytes":5000,"disk_bytes":5000,"cpu_cores":0.1,"process_limit":1});
        assert_eq!(
            clamp_to_available(&registered, Some(&available), &[]).unwrap(),
            registered
        );
    }
}
