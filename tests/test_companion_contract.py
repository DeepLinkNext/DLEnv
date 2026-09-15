import unittest
from uenv.sdk import SchemaRegistry


class CompanionContractTests(unittest.TestCase):
    def test_fixed_service_requires_digest_command_and_valid_port(self):
        registry = SchemaRegistry.bundled()
        valid = {
            "image": "example.test/browser@sha256:" + "a" * 64,
            "argv": ["/bin/browser"],
            "port": 9222,
        }
        registry.validate("CompanionContainer", valid)
        for changes in (
            {"image": "browser:latest"},
            {"argv": []},
            {"port": 0},
            {"port": 65536},
            {"enabled": True},
        ):
            with self.assertRaises(Exception):
                registry.validate("CompanionContainer", {**valid, **changes})
