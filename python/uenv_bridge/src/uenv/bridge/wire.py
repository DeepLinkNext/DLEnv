"""Only uenv-sdk owns generated uenv.v1 modules; Bridge owns no protobuf copy."""
import base64
import json
from copy import deepcopy
from uenv.v1 import annotations_pb2 as annotations
from uenv.sdk.schema_registry import canonical_bytes
from google.protobuf import json_format
from google.protobuf.descriptor import FieldDescriptor

_INTEGER64 = {FieldDescriptor.TYPE_INT64, FieldDescriptor.TYPE_UINT64,
              FieldDescriptor.TYPE_SINT64, FieldDescriptor.TYPE_FIXED64,
              FieldDescriptor.TYPE_SFIXED64}


def encode(value, message_type, registry):
    registry.validate(message_type.DESCRIPTOR.name, value)
    value = deepcopy(value)
    def transform(data, descriptor):
        for field in descriptor.fields:
            if field.name not in data:
                continue
            if field.GetOptions().Extensions[annotations.json_value]:
                data[field.name] = base64.b64encode(canonical_bytes(data[field.name])).decode('ascii')
            elif field.type == FieldDescriptor.TYPE_MESSAGE:
                current = data[field.name]
                for item in current if field.is_repeated else [current]:
                    transform(item, field.message_type)
    transform(value, message_type.DESCRIPTOR)
    return json_format.ParseDict(value, message_type(), ignore_unknown_fields=False)


def decode(message, registry):
    value = json_format.MessageToDict(message, preserving_proto_field_name=True,
                                     always_print_fields_with_no_presence=True)

    def restore_integers(data, descriptor):
        if descriptor.full_name.startswith('google.protobuf.'):
            return
        for field in descriptor.fields:
            if field.name not in data:
                continue
            current = data[field.name]
            options = field.GetOptions()
            if field.is_repeated and current == [] and not options.Extensions[annotations.required]:
                rules = json.loads(options.Extensions[annotations.field_rule] or "{}")
                if rules.get("minItems", 0) > 0:
                    # Repeated protobuf fields cannot distinguish absence from an empty list.
                    del data[field.name]
                    continue
            if options.Extensions[annotations.json_value]:
                data[field.name] = json.loads(base64.b64decode(current, validate=True))
            elif field.type in _INTEGER64:
                data[field.name] = [int(x) for x in current] if field.is_repeated else int(current)
            elif field.type == FieldDescriptor.TYPE_MESSAGE:
                if field.message_type.GetOptions().map_entry:
                    continue
                for item in current if field.is_repeated else [current]:
                    restore_integers(item, field.message_type)

    restore_integers(value, message.DESCRIPTOR)
    registry.validate(message.DESCRIPTOR.name, value)
    return value
