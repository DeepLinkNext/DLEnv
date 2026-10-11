"""Repeated validation retains the current instance's complete schema rules."""
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry
from uenv.sdk.schema_registry import canonical_bytes


class CanonicalEncodingTests(unittest.TestCase):
    def test_nested_integer_documents_keep_exact_identity_and_rejections(self):
        value = {'z': [True, None, -2, 2**80], 'a': {'中文': '"\\\n'}}
        self.assertEqual(canonical_bytes(value),
                         '{"a":{"中文":"\\"\\\\\\n"},"z":[true,null,-2,1208925819614629174706176]}'.encode())
        # A late float must use fixed decimal throughout the whole document.
        self.assertEqual(canonical_bytes({'z': [1e-8], 'a': value['z']}),
                         b'{"a":[true,null,-2,1208925819614629174706176],"z":[0.00000001]}')
        for invalid in ({'a': [{1: 'key'}]}, {'a': [(1, 2)]}, {'a': [b'bytes']}):
            with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                canonical_bytes(invalid)

    def test_string_escaping_and_unicode_match_json_contract(self):
        # Include every control character, quotes, backslash, non-ASCII and
        # supplementary characters in both keys and values.
        text = ''.join(map(chr, range(256))) + '中文\u2028\u2029😀'
        self.assertEqual(canonical_bytes({text: [text]}),
                         json.dumps({text: [text]}, ensure_ascii=False,
                                    separators=(',', ':')).encode())

    def test_fixed_decimal_and_type_rejections_are_unchanged(self):
        self.assertEqual(canonical_bytes({'z': -0.0, 'a': [1e-7, 1e20, True, None]}),
                         b'{"a":[0.0000001,100000000000000000000,true,null],"z":0}')
        for value in ({1: 'invalid key'}, (1, 2), object()):
            with self.subTest(value=value), self.assertRaises(TypeError):
                canonical_bytes(value)
        for value in (float('nan'), float('inf'), -float('inf')):
            with self.assertRaises(ValueError):
                canonical_bytes(value)


class ValidationContextTests(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        self.ref = {'uri': 'file:///example', 'digest': 'sha256:' + 'a' * 64,
                    'size_bytes': 3, 'media_type': 'text/plain'}

    def test_repeated_validations_still_reject_invalid_values(self):
        for _ in range(3):
            self.registry.validate('ArtifactRef', self.ref)
            with self.assertRaises(ValidationError):
                self.registry.validate('ArtifactRef', {**self.ref, 'size_bytes': -1})

    def test_nested_core_change_is_observed_after_success(self):
        self.registry.validate('ArtifactRef', self.ref)
        self.registry.core['$defs']['ArtifactRef']['properties']['size_bytes']['minimum'] = 4
        with self.assertRaises(ValidationError):
            self.registry.validate('ArtifactRef', self.ref)

    def test_registration_and_nested_extension_change_are_observed(self):
        self.registry.validate('ArtifactRef', self.ref)
        identifier = 'https://example.invalid/test-schema'
        self.registry.register({'$id': identifier, 'type': 'integer', 'minimum': 1})
        self.registry.validate('TypedConfig', {'schema_ref': identifier, 'data': 1})
        self.registry.extensions[identifier]['minimum'] = 2
        with self.assertRaises(ValidationError):
            self.registry.validate('TypedConfig', {'schema_ref': identifier, 'data': 1})
        self.registry.extensions.clear()
        with self.assertRaises(ValidationError):
            self.registry.validate('TypedConfig', {'schema_ref': identifier, 'data': 2})

    def test_registry_instances_do_not_share_custom_rules(self):
        other = SchemaRegistry.bundled()
        self.registry.validate('ArtifactRef', self.ref)
        other.core['$defs']['ArtifactRef'] = False
        with self.assertRaises(ValidationError):
            other.validate('ArtifactRef', self.ref)
        self.registry.validate('ArtifactRef', self.ref)

    def test_concurrent_readers_preserve_validation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.registry.validate('ArtifactRef', self.ref), range(32)))
        with self.assertRaises(ValidationError):
            self.registry.validate('ArtifactRef', {**self.ref, 'extra': True})

    def test_bound_schema_remains_an_independent_copy(self):
        self.registry.validate('ArtifactRef', self.ref)
        self.registry.bound_schema()['$defs']['ArtifactRef'] = False
        self.registry.validate('ArtifactRef', self.ref)

    def test_typed_config_selects_registered_schema_without_relaxing_shape(self):
        identifiers = ['https://example.invalid/text', 'https://example.invalid/number']
        self.registry.register({'$id': identifiers[0], 'type': 'object',
                                'properties': {'text': {'type': 'string'}},
                                'required': ['text'], 'additionalProperties': False})
        self.registry.register({'$id': identifiers[1], 'type': 'integer', 'minimum': 1})
        for good in ({'schema_ref': identifiers[0], 'data': {'text': 'ok'}},
                     {'schema_ref': identifiers[1], 'data': 1}):
            self.registry.validate('TypedConfig', good)
        invalid = [None, [], {}, {'schema_ref': identifiers[0]},
                   {'data': 1}, {'schema_ref': 'missing', 'data': 1},
                   {'schema_ref': [], 'data': 1},
                   {'schema_ref': identifiers[0], 'data': 1},
                   {'schema_ref': identifiers[0], 'data': {'text': 'ok', 'extra': 1}},
                   {'schema_ref': identifiers[1], 'data': 0},
                   {'schema_ref': identifiers[1], 'data': 1, 'extra': True}]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.registry.validate('TypedConfig', value)
