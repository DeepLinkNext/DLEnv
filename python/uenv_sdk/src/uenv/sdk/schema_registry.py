"""Offline package-extensible validation; no implicit network schema fetch."""
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
from importlib.resources import files
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


def _native_json_types(value):
    # Native JSON encoding has the same canonical representation for this
    # subset. Floats require our fixed-decimal spelling; subclasses retain
    # the existing traversal/validation instead of bypassing their behavior.
    kind = type(value)
    if value is None or kind in (str, bool, int):
        return True
    if kind is list:
        return all(map(_native_json_types, value))
    if kind is dict:
        return all(type(k) is str and _native_json_types(v) for k, v in value.items())
    return False


def canonical_bytes(value):
    """Same fixed-decimal, sorted-key representation as Rust contracts."""
    if _native_json_types(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode('utf-8')

    def encode(item):
        if item is None:
            return 'null'
        if isinstance(item, bool):
            return 'true' if item else 'false'
        if isinstance(item, int):
            return str(item)
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError('Non-finite JSON number')
            if item == 0:
                return '0'
            text = format(Decimal(str(item)), 'f')
            return text.rstrip('0').rstrip('.') if '.' in text else text
        if isinstance(item, str):
            # JSONEncoder's string primitive preserves the same escaping without
            # constructing an encoder for every key/value of a dataset index.
            return json.encoder.encode_basestring(item)
        if isinstance(item, list):
            return '[' + ','.join(encode(v) for v in item) + ']'
        if isinstance(item, dict):
            if not all(isinstance(k, str) for k in item):
                raise TypeError('JSON object keys must be strings')
            return '{' + ','.join(encode(k) + ':' + encode(item[k]) for k in sorted(item)) + '}'
        raise TypeError(f'Unsupported JSON value: {type(item).__name__}')
    return encode(value).encode('utf-8')


@lru_cache(maxsize=32)
def _check_schema_bytes(payload):
    # Retain at most 8 MiB of keys; oversized schemas bypass this cache.
    Draft202012Validator.check_schema(json.loads(payload))


class SchemaRegistry:
    def __init__(self, contract_path=None):
        path = Path(contract_path) if contract_path else files('uenv.sdk').joinpath('resources/uenv.schema.json')
        self.core = json.loads(path.read_text(encoding='utf-8'))
        self.extensions = {}
        self._validation_state = None

    @classmethod
    def bundled(cls):
        registry = cls()
        for path in files('uenv.sdk').joinpath('resources/extensions').iterdir():
            registry.register(json.loads(path.read_text(encoding='utf-8')))
        return registry

    def register(self, schema):
        schema = deepcopy(schema)
        payload = canonical_bytes(schema)
        # Repeated registries still own independent mutable schema objects.
        # Only successful meta-validation of exact immutable bytes is shared.
        if len(payload) <= 256 * 1024:
            _check_schema_bytes(payload)
        else:
            Draft202012Validator.check_schema(schema)
        identifier = schema.get('$id')
        if not isinstance(identifier, str) or not identifier or identifier == self.core['$id']:
            raise ValueError('Extension requires a unique explicit $id')
        if identifier in self.extensions:
            if canonical_bytes(self.extensions[identifier]) != payload:
                raise ValueError('Schema ID already registered with different content')
            return
        self.extensions[identifier] = schema
        self._validation_state = None

    def register_artifact(self, reference, content):
        if len(content) != reference['size_bytes'] or 'sha256:'+hashlib.sha256(content).hexdigest() != reference['digest']:
            raise ValueError('Schema artifact integrity mismatch')
        self.register(json.loads(content))

    def bound_schema(self):
        core = deepcopy(self.core)
        # Schema identities are disjoint. Check each identity condition without
        # validating a large payload against every unrelated extension.
        core['$defs']['TypedConfig'] = {
            'type': 'object',
            'properties': {'schema_ref': {'enum': sorted(self.extensions)}, 'data': True},
            'required': ['schema_ref', 'data'], 'additionalProperties': False,
            'allOf': [
                {'if': {'properties': {'schema_ref': {'const': identifier}},
                        'required': ['schema_ref']},
                 'then': {'properties': {'data': {'$ref': identifier}}}}
                for identifier in sorted(self.extensions)]
        } if self.extensions else False
        return core

    def apply_defaults(self, name, value):
        """Copy public input and fill declared defaults at submission only.

        Missing objects are created only when explicitly defaulted to {}.
        Explicit null/false/zero and unknown fields are preserved for validation.
        This deliberately does not resolve conditional/union defaults.
        """
        document = self.core if name in self.core['$defs'] else self.extensions[name]
        schema = document['$defs'][name] if document is self.core else document

        def expand(schema, value, document):
            if '$ref' in schema:
                uri, _, fragment = schema['$ref'].partition('#')
                target = document if not uri else (
                    self.core if uri == self.core['$id'] else self.extensions[uri])
                resolved = target
                for part in fragment.lstrip('/').split('/') if fragment else []:
                    resolved = resolved[part.replace('~1', '/').replace('~0', '~')]
                value = expand(resolved, value, target)
            if isinstance(value, dict):
                for key, child in schema.get('properties', {}).items():
                    if key not in value and 'default' in child:
                        value[key] = deepcopy(child['default'])
                    if key in value:
                        value[key] = expand(child, value[key], document)
            elif isinstance(value, list) and 'items' in schema:
                value = [expand(schema['items'], item, document) for item in value]
            return value

        return expand(schema, deepcopy(value), document)

    def validate(self, name, value):
        canonical_bytes(value)
        state = self._validation_state
        # Keep one context per instance. Compare snapshots as callers may edit
        # the exposed core/extensions dictionaries, including nested schemas.
        if state is None or self.core != state[0] or self.extensions != state[1]:
            core_snapshot, extensions_snapshot = deepcopy(self.core), deepcopy(self.extensions)
            core = self.bound_schema()
            registry = Registry().with_resource(core['$id'], Resource.from_contents(core))
            for identifier, schema in extensions_snapshot.items():
                registry = registry.with_resource(identifier, Resource.from_contents(schema, default_specification=DRAFT202012))
            state = (core_snapshot, extensions_snapshot, core, registry)
            self._validation_state = state
        core, registry = state[2:]
        if name in core['$defs']:
            target = {'$ref':core['$id']+'#/$defs/'+name}
        elif name in self.extensions:
            target = {'$ref':name}
        else:
            raise ValidationError('Unknown schema: '+name)
        Draft202012Validator(target, registry=registry).validate(value)
        if name == 'ScoreResult':
            names = [metric['name'] for metric in value['metrics']]
            if len(names) != len(set(names)):
                raise ValidationError('Duplicate metric names')
