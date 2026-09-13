//! Cross-language canonical JSON: sorted keys, UTF-8 and fixed decimal numbers.
//! Numerically equivalent 1 and 1.0 hash equally; integer precision is retained.
use crate::ControlError;
use crate::Result;
use serde_json::Value;

fn number(raw: &str) -> Result<String> {
    let (mantissa, exponent) = raw.split_once(['e', 'E']).unwrap_or((raw, "0"));
    let exponent: i64 = exponent
        .parse()
        .map_err(|_| ControlError::new("INVALID_JSON_NUMBER"))?;
    if exponent.unsigned_abs() > 1_000_000 {
        return Err(ControlError::new("JSON_NUMBER_TOO_LARGE"));
    }
    let negative = mantissa.starts_with('-');
    let mantissa = mantissa.trim_start_matches('-');
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let digits = format!("{whole}{fraction}");
    let mut digits = digits.trim_start_matches('0').to_owned();
    if digits.is_empty() {
        return Ok("0".into());
    }
    let mut scale = exponent - fraction.len() as i64;
    while digits.ends_with('0') {
        digits.pop();
        scale += 1;
    }
    let point = digits.len() as i64 + scale;
    if point.unsigned_abs() > 1_000_000 || digits.len() > 1_000_000 {
        return Err(ControlError::new("JSON_NUMBER_TOO_LARGE"));
    }
    let sign = if negative { "-" } else { "" };
    Ok(if point <= 0 {
        format!("{sign}0.{}{digits}", "0".repeat((-point) as usize))
    } else if point >= digits.len() as i64 {
        format!("{sign}{digits}{}", "0".repeat(scale as usize))
    } else {
        format!(
            "{sign}{}.{}",
            &digits[..point as usize],
            &digits[point as usize..]
        )
    })
}
fn write(value: &Value, out: &mut Vec<u8>) -> Result<()> {
    match value {
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(v) => out.extend_from_slice(if *v { b"true" } else { b"false" }),
        Value::Number(v) => out.extend_from_slice(number(&v.to_string())?.as_bytes()),
        Value::String(v) => out.extend_from_slice(
            serde_json::to_string(v)
                .map_err(|_| ControlError::new("CANONICAL_JSON_FAILED"))?
                .as_bytes(),
        ),
        Value::Array(values) => {
            out.push(b'[');
            for (i, v) in values.iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                write(v, out)?;
            }
            out.push(b']');
        }
        Value::Object(values) => {
            out.push(b'{');
            let mut keys: Vec<_> = values.keys().collect();
            keys.sort();
            for (i, key) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                write(&Value::String(key.clone()), out)?;
                out.push(b':');
                write(&values[key], out)?;
            }
            out.push(b'}');
        }
    }
    Ok(())
}
pub fn encode(value: &Value) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    write(value, &mut out)?;
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn numbers_do_not_depend_on_exponent_or_float_spelling() {
        let a: Value =
            serde_json::from_str(r#"{"a":1.0,"b":1e-7,"c":9007199254740993,"d":-0.0}"#).unwrap();
        assert_eq!(
            String::from_utf8(encode(&a).unwrap()).unwrap(),
            r#"{"a":1,"b":0.0000001,"c":9007199254740993,"d":0}"#
        );
    }
}
