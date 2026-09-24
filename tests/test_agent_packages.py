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
            sys, "path", [str(ROOT / "packages/agents/openhands/src"),
                          str(ROOT / "packages/agents/plain_agent/src"), *sys.path]
        ):
            importlib.import_module("uenv_openhands_agent.agent")
            importlib.import_module("uenv_plain_agent.agent")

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
                reference, "uenv://packages/agents/openhands/1.0.1/OpenHandsAgentConfig"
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
            # The old published schema stays immutable. A new package version
            # changes its identity, not these unchanged config fields.
            previous = json.loads(fixture.read_bytes())
            self.assertEqual({k:v for k,v in schema.items() if k != "$id"},
                             {k:v for k,v in previous.items() if k != "$id"})

    def test_openhands_agent_returns_native_definitions_and_owns_close(self):
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv.sdk.tools import ToolDefinition
        agent = OpenHandsAgent({"system_prompt": ""})
        agent.close()
        with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as constructor:
            integration = constructor.return_value
            expected = {"selected": ToolDefinition("Native", {}, None)}
            integration.tool_definitions.return_value = expected
            self.assertIs(agent.prepare(None, [], {}, {}, "/tmp", "model"), expected)
            agent.close()
            agent.close()
            integration.close.assert_called_once()

    def test_openhands_cleanup_attempts_all_resources_and_deduplicates_executors(self):
        from types import SimpleNamespace
        from uenv_openhands_agent.agent import OpenHandsIntegration
        for failing in ("interrupt", "native", "conversation", "mcp"):
            with self.subTest(failing=failing):
                events = []
                def cleanup(name):
                    events.append(name)
                    if name == failing:
                        raise RuntimeError(name)
                executor = SimpleNamespace(interrupt=lambda: cleanup("interrupt"),
                                           close=lambda: cleanup("native"))
                integration = object.__new__(OpenHandsIntegration)
                integration._closed = False
                integration._closed_native = set()
                integration._native_executors = {id(executor):executor}
                integration.shared_executors = {"shared":executor}
                integration.native_definitions = {"one":SimpleNamespace(executor=executor),
                                                   "two":SimpleNamespace(executor=executor)}
                integration.conversation = SimpleNamespace(close=lambda: cleanup("conversation"))
                integration.mcp_client = SimpleNamespace(sync_close=lambda: cleanup("mcp"))
                with self.assertRaisesRegex(RuntimeError, failing):
                    integration.close()
                integration.close_native("two")
                integration.close()
                self.assertEqual(events, ["interrupt", "native", "conversation", "mcp"])

    def test_plain_config_is_package_owned_and_old_plans_still_validate(self):
        from jsonschema import ValidationError
        from uenv.sdk import SchemaRegistry
        from uenv.sdk.package_loader import build_manifest, load_package
        package = load_package(ROOT / "packages/agents/plain_agent")
        self.assertEqual(package["agent_config_model"].__module__, "uenv_plain_agent.models")
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            manifest=build_manifest(package,directory)
            reference=manifest["config_schemas"]["agent"]
            self.assertEqual(reference,"uenv://packages/agents/plain/1.0.2/PlainAgentConfig")
            registry=SchemaRegistry.bundled()
            for artifact in manifest["schemas"]:
                registry.register_artifact(artifact,(directory/artifact["uri"]).read_bytes())
            defaults={"history_policy":"full","system_prompt":""}
            self.assertEqual(registry.apply_defaults(reference,{}), defaults)
            registry.validate("TypedConfig",{"schema_ref":reference,"data":defaults})
            registry.validate("TypedConfig",{"schema_ref":"uenv://schemas/vnext/PlainAgentConfig","data":defaults})
            for invalid in ({"history_policy":"unknown","system_prompt":""},
                            {**defaults,"system_prompt":3}, {**defaults,"unknown":True}):
                with self.subTest(invalid=invalid),self.assertRaises(ValidationError):
                    registry.validate(reference,invalid)

    def test_agent_entrypoints_validate_complete_package_configs(self):
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv_plain_agent.agent import PlainAgent

        plain = {"history_policy": "full", "system_prompt": ""}
        PlainAgent(plain)
        for invalid in ({}, {**plain, "unknown": True},
                        {**plain, "history_policy": "unknown"},
                        {**plain, "system_prompt": 3}):
            with self.subTest(agent="plain", config=invalid):
                with self.assertRaisesRegex(ValueError, "UNSUPPORTED_PLAIN_AGENT_CONFIGURATION"):
                    PlainAgent(invalid)
        with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as integration:
            OpenHandsAgent({"system_prompt": ""}).prepare(None, [], {}, {}, "/tmp", "model")
            integration.assert_called_once()
            integration.reset_mock()
            for invalid in ({}, {"system_prompt": 3}, {"system_prompt": "", "unknown": True}):
                with self.subTest(agent="openhands", config=invalid):
                    with self.assertRaisesRegex(RpcError, "OPENHANDS_CONFIG_NOT_SUPPORTED"):
                        OpenHandsAgent(invalid).prepare(None, [], {}, {}, "/tmp", "model")
            integration.assert_not_called()

    def test_agent_entrypoints_follow_new_model_fields_without_a_second_whitelist(self):
        from uenv_openhands_agent.models import OpenHandsAgentConfig
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv_plain_agent.models import PlainAgentConfig
        from uenv_plain_agent.agent import PlainAgent

        class ExtendedPlain(PlainAgentConfig):
            new_option: str = ""

        class ExtendedOpenHands(OpenHandsAgentConfig):
            new_option: str = ""

        with patch("uenv_plain_agent.agent.PlainAgentConfig", ExtendedPlain):
            PlainAgent({"history_policy": "full", "system_prompt": "", "new_option": "value"})
        with patch("uenv_openhands_agent.agent.OpenHandsAgentConfig", ExtendedOpenHands):
            with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as integration:
                OpenHandsAgent({"system_prompt": "", "new_option": "value"}).prepare(
                    None, [], {}, {}, "/tmp", "model")
                integration.assert_called_once()

    def test_local_schema_generation_does_not_bind_or_rebind_publication_identity(self):
        from uenv.sdk import UEnvModel, model_json_schema

        class Config(UEnvModel):
            option: str = ""

        self.assertNotIn("$id", model_json_schema(Config))
        self.assertIsNone(Config.__schema_id__)
        published = model_json_schema(Config, "uenv://test/config")
        local = model_json_schema(Config)
        self.assertEqual(Config.__schema_id__, "uenv://test/config")
        self.assertEqual(local, {key: value for key, value in published.items() if key != "$id"})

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


class PlainGenerationCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_is_a_final_response_without_guessing_stop_cause(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with patch.object(sys, "path", [str(ROOT / "packages/agents/plain_agent/src"), *sys.path]):
            from uenv_plain_agent.agent import PlainAgent
        agent=PlainAgent({"history_policy":"full","system_prompt":""})
        final=[{"kind":"text","text":"#### 5"}]
        for reason in ("stop","length","completed"):
            context=SimpleNamespace(observation=SimpleNamespace(content=[{"kind":"text","text":"2+3?"}],terminated=False,episode_truncated=False),
                generate=AsyncMock(return_value={"finish_reason":reason,"response":final}))
            self.assertEqual(await agent.run(context), final)
            context.generate.assert_awaited_once()
