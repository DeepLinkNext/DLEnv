"""Framework behavior belongs to its Agent package."""

import importlib
import inspect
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

    def test_context_condensation_is_optional_typed_and_still_uses_integration(self):
        from uenv_openhands_agent.agent import OpenHandsAgent, OpenHandsIntegration
        from uenv.sdk.errors import RpcError
        integration_signature = inspect.signature(OpenHandsIntegration)
        for enabled in (None, False, True):
            config={"system_prompt":"", "final_answer_tool":""}
            if enabled is not None: config["context_condensation"]=enabled
            with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as constructor:
                OpenHandsAgent(config).prepare(None, [], {}, {}, "/tmp", "model")
                arguments = integration_signature.bind(
                    *constructor.call_args.args, **constructor.call_args.kwargs
                ).arguments
                self.assertIs(arguments["context_condensation"], enabled is True)
                self.assertEqual(arguments["current_datetime"], "")
        with self.assertRaisesRegex(RpcError,"OPENHANDS_CONFIG_NOT_SUPPORTED"):
            OpenHandsAgent({"system_prompt":"", "final_answer_tool":"", "context_condensation":"true"}).prepare(None, [], {}, {}, "/tmp", "model")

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
                reference,
                f"uenv://packages/{package['declaration']['id']}/{package['declaration']['version']}/OpenHandsAgentConfig",
            )
            registry = SchemaRegistry.bundled()
            for artifact in manifest["schemas"]:
                registry.register_artifact(
                    artifact, (directory / artifact["uri"]).read_bytes()
                )
            self.assertEqual(registry.apply_defaults(reference, {}), {
                "system_prompt": "", "final_answer_tool": "",
                "context_condensation": False, "current_datetime": "",
            })
            registry.validate(reference, {"system_prompt": "Explain your answer."})
            for invalid in (
                {"system_prompt": 3},
                {"current_datetime": 3},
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
            # Historical plans keep their published schema. New fields live only
            # in the new package schema and are defaulted at submission.
            previous = json.loads(fixture.read_bytes())
            self.assertEqual(schema["properties"]["system_prompt"], previous["properties"]["system_prompt"])
            self.assertNotIn("final_answer_tool", previous["properties"])
            registry.validate(reference, {"final_answer_tool": "export_patch"})
            with self.assertRaises(ValidationError):
                registry.validate(reference, {"final_answer_tool": 7})

    def test_openhands_agent_returns_native_definitions_and_owns_close(self):
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv.sdk.tools import ToolDefinition
        agent = OpenHandsAgent({"system_prompt": "", "final_answer_tool": ""})
        agent.close()
        with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as constructor:
            integration = constructor.return_value
            expected = {"selected": ToolDefinition("Native", {}, None)}
            integration.tool_definitions.return_value = expected
            self.assertIs(agent.prepare(None, [], {}, {}, "/tmp", "model"), expected)
            agent.close()
            agent.close()
            integration.close.assert_called_once()

    def test_final_tool_observation_is_copied_without_changing_worker_content(self):
        from uenv.sdk import Observation
        from uenv_openhands_agent.agent import OpenHandsIntegration
        owner = object.__new__(OpenHandsIntegration)
        owner.tool_observations, owner.final_answer, owner.stopped = {}, [], False
        owner.final_answer_tool = "submit"
        observation = Observation("answer with trailing space \n")
        self.assertFalse(owner.record_observation({"name": "read", "tool_call_id": "read"}, observation))
        self.assertFalse(owner.stopped)
        self.assertTrue(owner.record_observation({"name": "submit", "tool_call_id": "submit"}, observation))
        self.assertTrue(owner.stopped)
        self.assertEqual(owner.final_answer, observation.content)
        observation.content.clear()
        self.assertEqual(owner.final_answer, [{"kind": "text", "text": "answer with trailing space \n"}])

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
            self.assertEqual(reference,"uenv://packages/agents/plain/1.0.4/PlainAgentConfig")
            registry=SchemaRegistry.bundled()
            for artifact in manifest["schemas"]:
                registry.register_artifact(artifact,(directory/artifact["uri"]).read_bytes())
            defaults={"history_policy":"full","system_prompt":"","final_answer_tool":""}
            self.assertEqual(registry.apply_defaults(reference,{}), defaults)
            registry.validate("TypedConfig",{"schema_ref":reference,"data":defaults})
            registry.validate("TypedConfig",{"schema_ref":"uenv://schemas/vnext/PlainAgentConfig",
                                           "data":{"history_policy":"full","system_prompt":""}})
            for invalid in ({"history_policy":"unknown","system_prompt":""},
                            {**defaults,"system_prompt":3}, {**defaults,"unknown":True}):
                with self.subTest(invalid=invalid),self.assertRaises(ValidationError):
                    registry.validate(reference,invalid)

    def test_agent_entrypoints_validate_complete_package_configs(self):
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv_plain_agent.agent import PlainAgent

        plain = {"history_policy": "full", "system_prompt": "", "final_answer_tool": ""}
        PlainAgent(plain)
        for invalid in ({}, {**plain, "unknown": True},
                        {**plain, "history_policy": "unknown"},
                        {**plain, "system_prompt": 3}):
            with self.subTest(agent="plain", config=invalid):
                with self.assertRaisesRegex(ValueError, "UNSUPPORTED_PLAIN_AGENT_CONFIGURATION"):
                    PlainAgent(invalid)
        with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as integration:
            OpenHandsAgent({"system_prompt": "", "final_answer_tool": ""}).prepare(None, [], {}, {}, "/tmp", "model")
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
            PlainAgent({"history_policy": "full", "system_prompt": "", "final_answer_tool": "", "new_option": "value"})
        with patch("uenv_openhands_agent.agent.OpenHandsAgentConfig", ExtendedOpenHands):
            with patch("uenv_openhands_agent.agent.OpenHandsIntegration") as integration:
                OpenHandsAgent({"system_prompt": "", "final_answer_tool": "", "new_option": "value"}).prepare(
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
    def tool_context(self, names):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from uenv.sdk import Observation
        with patch.object(sys, "path", [str(ROOT / "packages/agents/plain_agent/src"), *sys.path]):
            from uenv_plain_agent.agent import PlainAgent
        agent = PlainAgent({"history_policy":"full", "system_prompt":"", "final_answer_tool":"submit_patch"})
        calls = [{"name": name, "tool_call_id": str(i), "generation_id": "original",
                  "arguments": {}, "implementation": {}} for i, name in enumerate(names)]
        artifact = {"uri": "patch", "digest": "sha256:" + "a"*64,
                    "size_bytes": 5, "media_type": "text/x-diff"}
        generation = {"finish_reason": "tool_calls", "response": [], "tool_calls": calls,
                      "output_token_ids": [31, 42], "output_logprobs": [-0.2, -0.1]}
        context = SimpleNamespace(observation=Observation("source"),
            generate=AsyncMock(return_value=generation),
            call_tool=AsyncMock(side_effect=[Observation("edited"), Observation(artifact)]))
        return agent, context, generation, artifact

    async def test_final_tool_submits_admitted_artifact_without_another_generation(self):
        from copy import deepcopy
        agent, context, generation, artifact = self.tool_context(["edit", "submit_patch"])
        original = deepcopy(generation)
        answer = await agent.run(context)
        self.assertEqual(answer, [{"kind": "artifact", "artifact": artifact}])
        self.assertEqual(generation, original)
        self.assertEqual(context.call_tool.await_args_list[0].args[0], original["tool_calls"][0])
        self.assertEqual(context.call_tool.await_args_list[1].args[0], original["tool_calls"][1])
        context.generate.assert_awaited_once()

    async def test_single_final_tool_returns_its_admitted_artifact(self):
        from uenv.sdk import Observation
        agent, context, generation, artifact = self.tool_context(["submit_patch"])
        context.call_tool.side_effect = [Observation(artifact)]
        answer = await agent.run(context)
        self.assertEqual(answer, [{"kind":"artifact", "artifact":artifact}])
        context.generate.assert_awaited_once()
        context.call_tool.assert_awaited_once_with(generation["tool_calls"][0])

    async def test_final_tool_cannot_skip_following_calls_or_ignore_tool_failure(self):
        agent, context, _, _ = self.tool_context(["submit_patch", "edit"])
        with self.assertRaisesRegex(ValueError, "FINAL_ANSWER_TOOL_MUST_BE_LAST"):
            await agent.run(context)
        context.call_tool.assert_not_awaited()
        agent, context, _, _ = self.tool_context(["edit", "submit_patch"])
        context.call_tool.side_effect = RuntimeError("EDIT_REQUIRES_UNIQUE_MATCH")
        with self.assertRaisesRegex(RuntimeError, "EDIT_REQUIRES_UNIQUE_MATCH"):
            await agent.run(context)
        self.assertEqual(context.call_tool.await_count, 1)

    def test_final_tool_must_be_explicitly_selected(self):
        agent, _, _, _ = self.tool_context([])
        with self.assertRaisesRegex(ValueError, "FINAL_ANSWER_TOOL_NOT_SELECTED"):
            agent.prepare(None, [{"name": "edit"}], {}, {}, "/tmp", "model")
        self.assertEqual(agent.prepare(None, [{"name": "submit_patch"}], {}, {}, "/tmp", "model"), {})

    async def test_completed_is_a_final_response_without_guessing_stop_cause(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        with patch.object(sys, "path", [str(ROOT / "packages/agents/plain_agent/src"), *sys.path]):
            from uenv_plain_agent.agent import PlainAgent
        agent=PlainAgent({"history_policy":"full","system_prompt":"","final_answer_tool":""})
        final=[{"kind":"text","text":"#### 5"}]
        for reason in ("stop","length","completed"):
            context=SimpleNamespace(observation=SimpleNamespace(content=[{"kind":"text","text":"2+3?"}],terminated=False,episode_truncated=False),
                generate=AsyncMock(return_value={"finish_reason":reason,"response":final}))
            self.assertEqual(await agent.run(context), final)
            context.generate.assert_awaited_once()
