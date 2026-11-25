//! Lossless SDK JSON views over the canonical protobuf descriptors.
use crate::ContractSchema;
use crate::ControlError;
use crate::Result;
use crate::canonical_bytes;
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use prost::Message;
use prost_reflect::DescriptorPool;
use prost_reflect::DynamicMessage;
use prost_reflect::FieldDescriptor;
use prost_reflect::Kind;
use prost_reflect::MessageDescriptor;
use prost_reflect::SerializeOptions;
use serde_json::Value;
use std::sync::OnceLock;

fn pool() -> &'static DescriptorPool {
    static POOL: OnceLock<DescriptorPool> = OnceLock::new();
    POOL.get_or_init(|| {
        DescriptorPool::decode(include_bytes!("../../../contracts/generated/uenv.pb").as_slice())
            .expect("validated descriptor")
    })
}

fn omit_empty_optional_list(field: &FieldDescriptor) -> bool {
    let required = pool()
        .get_extension_by_name("uenv.v1.required")
        .expect("canonical required annotation");
    let rule = pool()
        .get_extension_by_name("uenv.v1.field_rule")
        .expect("canonical field_rule annotation");
    let options = field.options();
    if matches!(
        options.get_extension(&required).as_ref(),
        prost_reflect::Value::Bool(true)
    ) {
        return false;
    }
    match options.get_extension(&rule).as_ref() {
        prost_reflect::Value::String(rule) => serde_json::from_str::<Value>(rule)
            .ok()
            .and_then(|rule| rule.get("minItems").and_then(Value::as_u64))
            .is_some_and(|minimum| minimum > 0),
        _ => false,
    }
}

fn transform(descriptor: &MessageDescriptor, value: &mut Value, encode: bool) -> Result<()> {
    let annotation = pool()
        .get_extension_by_name("uenv.v1.json_value")
        .expect("canonical json_value annotation");
    for field in descriptor.fields() {
        let Some(data) = value.get_mut(field.name()) else {
            continue;
        };
        if !encode
            && field.is_list()
            && data.as_array().is_some_and(Vec::is_empty)
            && omit_empty_optional_list(&field)
        {
            // Repeated fields have no wire presence. An empty optional constrained
            // list represents an omitted value, while JSON input still must validate.
            value
                .as_object_mut()
                .expect("protobuf message object")
                .remove(field.name());
            continue;
        }
        let options = field.options();
        let json = matches!(
            options.get_extension(&annotation).as_ref(),
            prost_reflect::Value::Bool(true)
        );
        let one = |item: &mut Value| -> Result<()> {
            if json {
                *item = if encode {
                    Value::String(STANDARD.encode(canonical_bytes(item)?))
                } else {
                    serde_json::from_slice(
                        &STANDARD
                            .decode(
                                item.as_str()
                                    .ok_or_else(|| ControlError::new("INVALID_JSON_PAYLOAD"))?,
                            )
                            .map_err(|_| ControlError::new("INVALID_JSON_PAYLOAD"))?,
                    )
                    .map_err(|_| ControlError::new("INVALID_JSON_PAYLOAD"))?
                };
            } else if let Kind::Message(child) = field.kind() {
                transform(&child, item, encode)?;
            } else if encode && matches!(field.kind(), Kind::Double | Kind::Float) {
                // ProtoJSON accepts numeric strings for floating point fields.
                // Preserve the decimal text until prost-reflect parses it;
                // arbitrary_precision exposes JSON numbers as private maps.
                if let Value::Number(number) = item {
                    *item = Value::String(number.to_string());
                }
            }
            Ok(())
        };
        if field.is_list() {
            for item in data
                .as_array_mut()
                .ok_or_else(|| ControlError::new("INVALID_REPEATED_FIELD"))?
            {
                one(item)?;
            }
        } else {
            one(data)?;
        }
    }
    Ok(())
}
pub fn from_json<M: Message + Default>(
    name: &str,
    value: &Value,
    schema: &ContractSchema,
) -> Result<M> {
    schema.validate(name, value)?;
    let desc = pool()
        .get_message_by_name(&format!("uenv.v1.{name}"))
        .ok_or_else(|| ControlError::new("UNKNOWN_MESSAGE_TYPE"))?;
    let mut data = value.clone();
    transform(&desc, &mut data, true)?;
    let dynamic = DynamicMessage::deserialize(desc, data)
        .map_err(|_| ControlError::new("PROTOBUF_ENCODING_FAILED"))?;
    M::decode(dynamic.encode_to_vec().as_slice())
        .map_err(|_| ControlError::new("PROTOBUF_ENCODING_FAILED"))
}
pub fn to_json<M: Message>(name: &str, message: &M, schema: &ContractSchema) -> Result<Value> {
    let value = decode_json(name, message)?;
    schema.validate(name, &value)?;
    Ok(value)
}
/// Decode only. A caller resolving package schemas must fully validate the result
/// after resolution and before accepting a request or performing task side effects.
pub fn decode_json<M: Message>(name: &str, message: &M) -> Result<Value> {
    let desc = pool()
        .get_message_by_name(&format!("uenv.v1.{name}"))
        .ok_or_else(|| ControlError::new("UNKNOWN_MESSAGE_TYPE"))?;
    let dynamic = DynamicMessage::decode(desc.clone(), message.encode_to_vec().as_slice())
        .map_err(|_| ControlError::new("PROTOBUF_DECODING_FAILED"))?;
    let mut output = Vec::new();
    let options = SerializeOptions::new()
        .use_proto_field_name(true)
        .stringify_64_bit_integers(false)
        .skip_default_fields(false);
    dynamic
        .serialize_with_options(&mut serde_json::Serializer::new(&mut output), &options)
        .map_err(|_| ControlError::new("PROTOBUF_DECODING_FAILED"))?;
    let mut value: Value = serde_json::from_slice(&output)
        .map_err(|_| ControlError::new("PROTOBUF_DECODING_FAILED"))?;
    transform(&desc, &mut value, false)?;
    let value = serde_json::from_slice(&canonical_bytes(&value)?)
        .map_err(|_| ControlError::new("CANONICAL_JSON_FAILED"))?;
    Ok(value)
}
