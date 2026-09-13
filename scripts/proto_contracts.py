"""Build generated transports and JSON validators from proto field annotations."""
import importlib
import json
from pathlib import Path
import shutil
import os
import sys

LOCAL_DEPENDENCIES = Path(__file__).resolve().parents[1] / '.dependencies'
if LOCAL_DEPENDENCIES.is_dir():
    sys.path.insert(0, str(LOCAL_DEPENDENCIES))

from google.protobuf import descriptor_pb2
import grpc_tools
from grpc_tools import protoc

FUNCTION_DESCRIPTION_PREFIX = '【功能：'


def require_function_description(name, rules):
    description = rules.get('description')
    if not isinstance(description, str) or not description.startswith(FUNCTION_DESCRIPTION_PREFIX):
        raise ValueError(
            f'{name} must define a description beginning with '
            f'{FUNCTION_DESCRIPTION_PREFIX}功能名称】'
        )


def load_contracts(root):
    source = root / 'contracts/proto'
    generated = root / 'contracts/generated/python'
    generated.mkdir(parents=True, exist_ok=True)
    descriptor = root / 'contracts/generated/uenv.pb'
    sources = sorted(source.glob('uenv/v1/*.proto'))
    protoc_args = ['grpc_tools.protoc',
        '-I' + str(source), '-I' + str(Path(grpc_tools.__file__).parent / '_proto'),
        '--python_out=' + str(generated), '--grpc_python_out=' + str(generated),
        '--descriptor_set_out=' + str(descriptor), '--include_imports',
        *[p.relative_to(source).as_posix() for p in sources]]
    previous_cwd = Path.cwd()
    try:
        os.chdir(source)
        return_code = protoc.main(protoc_args)
    finally:
        os.chdir(previous_cwd)
    if return_code != 0:
        raise RuntimeError(f"grpc_tools.protoc failed with exit code {return_code}")
    sdk = root / 'python/uenv_sdk/src/uenv/v1'
    sdk.mkdir(parents=True, exist_ok=True)
    (sdk / '__init__.py').write_text('"""Generated from contracts/proto; do not edit."""\n', encoding='utf-8')
    for path in (generated / 'uenv/v1').glob('*_pb2*.py'):
        shutil.copyfile(path, sdk / path.name)
    sys.path.insert(0, str(generated))
    if 'uenv' in sys.modules:
        sys.modules['uenv'].__path__.append(str(generated / 'uenv'))
    annotations = importlib.import_module('uenv.v1.annotations_pb2')
    files = descriptor_pb2.FileDescriptorSet.FromString(descriptor.read_bytes())
    primitive = {1: 'number', 2: 'number', 3: 'integer', 4: 'integer', 5: 'integer',
                 8: 'boolean', 9: 'string', 13: 'integer', 18: 'integer'}
    definitions, configs = {}, []
    for file in files.file:
        if file.package != 'uenv.v1':
            continue
        for message in file.message_type:
            rules = json.loads(message.options.Extensions[annotations.message_rule] or '{}')
            message_name = f'{file.package}.{message.name}'
            require_function_description(message_name, rules)
            if not message.field:
                # EmptyConfig is an empty object; TypedConfig's abstract
                # envelope constraints are supplied by the registered schemas.
                if 'oneOf' in rules:
                    definitions[message.name] = rules
                    continue
            properties, required = {}, []
            for field in message.field:
                if field.options.Extensions[annotations.json_value]:
                    assert field.type == field.TYPE_BYTES
                    item = {}
                elif field.type == field.TYPE_BYTES:
                    item = {'type': 'string', 'contentEncoding': 'base64'}
                elif field.type in primitive:
                    item = {'type': primitive[field.type]}
                elif field.type_name == '.google.protobuf.Struct':
                    item = {'type': 'object'}
                elif field.type_name == '.google.protobuf.Value':
                    item = {}
                else:
                    item = {'$ref': '#/$defs/' + field.type_name.rsplit('.', 1)[-1]}
                schema = {'type': 'array', 'items': item} if field.label == field.LABEL_REPEATED else item
                constraints = json.loads(field.options.Extensions[annotations.field_rule] or '{}')
                require_function_description(f'{message_name}.{field.name}', constraints)
                if field.label == field.LABEL_REPEATED and 'items' in constraints:
                    schema['items'].update(constraints.pop('items'))
                schema.update(constraints)
                properties[field.name] = schema
                if field.options.Extensions[annotations.required]:
                    required.append(field.name)
            definitions[message.name] = {'type': 'object', **rules,
                                         'properties': properties, 'required': required}
            if message.options.Extensions[annotations.extension_schema]:
                configs.append(message.name)
    return definitions, configs
