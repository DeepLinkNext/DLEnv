"""Framework behavior belongs to its Agent package."""

import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class AgentPackages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Optional third-party tools are exercised by the real session test.
        with patch.object(
            sys, "path", [str(ROOT / "packages/agents/openhands/src"), *sys.path]
        ):
            importlib.import_module("uenv_openhands_agent.agent")

    def test_openhands_config_is_published_from_its_package(self):
        from jsonschema import ValidationError
        from uenv.sdk import SchemaRegistry
        from uenv.sdk.package_loader import build_manifest, load_package
        from uenv.v1 import common_pb2

        package = load_package(ROOT / "packages/agents/openhands")
        self.assertEqual(
            package["agent_config_model"].__module__, "uenv_openhands_agent.models"
        )
        self.assertNotIn(
            "OpenHandsAgentConfig", common_pb2.DESCRIPTOR.message_types_by_name
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = build_manifest(package, directory)
            reference = manifest["config_schemas"]["agent"]
            self.assertEqual(
                reference, "uenv://packages/agents/openhands/1.0.0/OpenHandsAgentConfig"
            )
            registry = SchemaRegistry.bundled()
            for artifact in manifest["schemas"]:
                registry.register_artifact(
                    artifact, (directory / artifact["uri"]).read_bytes()
                )
            self.assertEqual(registry.apply_defaults(reference, {}), {"system_prompt": ""})
            registry.validate(reference, {"system_prompt": "Explain your answer."})
            for invalid in (
                {"system_prompt": 3},
                {"system_prompt": "", "unknown": True},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                    registry.validate(reference, invalid)
            schema = json.loads(
                (directory / "schemas/OpenHandsAgentConfig.schema.json").read_bytes()
            )
            fixture = (
                ROOT
                / "tests/fixtures/contracts/packages/openhands/schemas/OpenHandsAgentConfig.schema.json"
            )
            self.assertEqual(schema, json.loads(fixture.read_bytes()))

    def test_native_close_does_not_require_interrupt_method(self):
        from types import SimpleNamespace

        from uenv_openhands_agent.agent import OpenHandsIntegration

        closed = []
        integration = object.__new__(OpenHandsIntegration)
        integration._closed_native = set()
        integration.native_definitions = {
            "finish": SimpleNamespace(
                executor=SimpleNamespace(close=lambda: closed.append(True))
            )
        }
        integration.close_native("finish")
        integration.close_native("finish")
        self.assertEqual(closed, [True])

    def test_openhands_accepts_structured_initial_observation(self):
        from types import SimpleNamespace
        from uenv_openhands_agent.agent import OpenHandsIntegration

        sent = []
        integration = object.__new__(OpenHandsIntegration)
        integration.conversation = SimpleNamespace(
            send_message=sent.append, run=lambda: None
        )
        integration.failure = None
        integration.final_answer = []
        from uenv_openhands_agent.content import ContentConverter

        integration.content = ContentConverter(SimpleNamespace())
        integration.run(
            {
                "terminated": False,
                "episode_truncated": False,
                "content": [
                    {"kind": "text", "text": "Task: "},
                    {
                        "kind": "structured",
                        "structured": {
                            "schema_ref": "uenv://test",
                            "data": {"z": "修复", "a": 1},
                        },
                    },
                ],
            }
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].role, "user")
        self.assertEqual(
            "".join(part.text for part in sent[0].content),
            'Task: {"a":1,"z":"修复"}',
        )
