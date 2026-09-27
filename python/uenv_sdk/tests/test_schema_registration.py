from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import unittest

from jsonschema import SchemaError, ValidationError
from uenv.sdk import SchemaRegistry


class SchemaRegistrationTests(unittest.TestCase):
    def test_repeated_registration_keeps_validation_and_copy_isolation(self):
        schema = {'$id': 'urn:test:repeated', 'type': 'integer', 'minimum': 1}
        a, b = SchemaRegistry.bundled(), SchemaRegistry.bundled()
        for registry in (a, b, a):
            registry.register(schema)
            registry.validate(schema['$id'], 2)
            with self.assertRaises(ValidationError):
                registry.validate(schema['$id'], 0)
        schema['minimum'] = 20
        b.validate(schema['$id'], 2)
        a.extensions[schema['$id']]['minimum'] = 10
        with self.assertRaises(ValidationError):
            a.validate(schema['$id'], 2)
        b.validate(schema['$id'], 2)
        with self.assertRaisesRegex(ValueError, 'different content'):
            b.register(schema)

    def test_changed_invalid_schema_is_rejected_across_registries(self):
        schema = {'$id': 'urn:test:changed', 'type': 'integer'}
        SchemaRegistry.bundled().register(schema)
        schema['type'] = 'not-a-json-schema-type'
        with self.assertRaises(SchemaError):
            SchemaRegistry.bundled().register(schema)

    def test_concurrent_registrations_do_not_share_mutable_schemas(self):
        schema = {'$id': 'urn:test:concurrent', 'type': 'array', 'items': {'type': 'integer'}}
        def create(_):
            registry = SchemaRegistry.bundled()
            registry.register(deepcopy(schema))
            registry.validate(schema['$id'], [1])
            return registry
        with ThreadPoolExecutor(max_workers=4) as pool:
            registries = list(pool.map(create, range(8)))
        registries[0].extensions[schema['$id']]['items']['type'] = 'string'
        for registry in registries[1:]:
            registry.validate(schema['$id'], [1])


if __name__ == '__main__':
    unittest.main()
