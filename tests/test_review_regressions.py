"""CPU regression tests for model truncation, exact grading and tool recovery."""

from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_pro")

import asyncio
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uenv.sdk import SchemaRegistry, Observation
from uenv.worker.openai_model_provider import OpenAIModelProvider
from uenv.sdk.package_loader import load_package
from uenv.worker.tool_host import ToolHost
from uenv.sdk.tools import tool
from uenv.worker.session import SandboxSession as Session
from uenv.sdk.errors import RpcError

ROOT = Path(__file__).resolve().parents[1]


class ReviewRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_package(ROOT / "packages/datasets/gsm8k")
        load_package(ROOT / "packages/tools/workspace")

    def test_swe_test_names_cannot_match_substrings_or_another_file(self):
        from swe_pro.scorer import grade_report

        expected = "tests/test_api.py::test_create"
        for output in [
            "tests/test_api.py::test_create_extra PASSED",
            "other/test_api.py::test_create PASSED",
            "test_create PASSED",
        ]:
            self.assertFalse(
                grade_report(output, [expected], [], parser="multi_runner")["success"]
            )
        self.assertTrue(
            grade_report(expected + " PASSED", [expected], [], parser="multi_runner")[
                "success"
            ]
        )

    def test_length_preserves_original_response_without_executable_tool_calls(self):
        plan = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/execution_plan.json"
            ).read_text()
        )
        binding = {
            "name": "read_file",
            "implementation": {
                "id": "tools/read_file",
                "version": "1.0.0",
                "digest": "sha256:" + "1" * 64,
            },
        }
        provider = OpenAIModelProvider(
            {
                "read_file": SimpleNamespace(
                    description="read", input_schema={"type": "object"}
                )
            }
        )
        command = {
            "model": plan["model"],
            "messages": [{"role": "user", "content": [{"kind": "text", "text": "read"}]}],
            "generation_id": "generation-1",
            "seed": 1,
            "tools": [binding],
            "remaining_timeout_ms": 1000,
        }
        for arguments in ['{"path":"partial', '{"path":"complete"}']:
            response = {
                "model": plan["model"]["model_id"],
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": arguments,
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"completion_tokens": 10},
            }
            with patch(
                "uenv.worker.openai_model_provider.urlopen",
                return_value=io.BytesIO(json.dumps(response).encode()),
            ):
                result = provider.generate(command)
            SchemaRegistry.bundled().validate("GenerationEvent", result)
            self.assertEqual(result["raw_response"], response)
            self.assertEqual(result["output_token_count"], 10)
            self.assertEqual(result["response"], [])
            self.assertNotIn("tool_calls", result)

    def test_missing_file_is_feedback_but_permission_error_remains_fatal(self):
        from uenv_workspace_tools.tools import read_file

        @tool
        def denied() -> Observation:
            raise PermissionError("private diagnostic must not become public")

        async def check():
            registry = SchemaRegistry.bundled()
            with tempfile.TemporaryDirectory() as directory:
                context = SimpleNamespace(
                    config={}, workspace=Session({}, directory), environment=None
                )
                bindings = [
                    {
                        "name": name,
                        "implementation": {"id": "test/" + name},
                        "config": {
                            "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                            "data": {},
                        },
                    }
                    for name in ["read", "denied"]
                ]
                host = ToolHost(registry)
                host.prepare(
                    bindings,
                    {"test/read": read_file, "test/denied": denied},
                    {"read": context, "denied": context},
                    {},
                )
                call = {
                    "tool_call_id": "one",
                    "name": "read",
                    "implementation": bindings[0]["implementation"],
                    "arguments": {"path": "missing"},
                }
                feedback = await host.execute(call)
                registry.validate("ToolResult", feedback)
                self.assertEqual(feedback["status"], "error")
                self.assertEqual(feedback["error"]["code"], "TOOL_FILE_NOT_FOUND")
                Path(directory, "repo").mkdir()
                call["arguments"] = {"path": "repo"}
                feedback = await host.execute(call)
                registry.validate("ToolResult", feedback)
                self.assertEqual(feedback["status"], "error")
                self.assertEqual(feedback["error"]["code"], "TOOL_EXPECTED_FILE")
                self.assertEqual(list(Path(directory, "repo").iterdir()), [])
                Path(directory, "exists").write_text("actual contents")
                call["arguments"] = {"path": "exists"}
                self.assertEqual(
                    (await host.execute(call))["observation"]["content"],
                    [{"kind": "text", "text": "actual contents"}],
                )
                import os
                os.link(Path(directory, "exists"), Path(directory, "alias"))
                with self.assertRaisesRegex(ValueError, "WORKSPACE_REGULAR_FILE_REQUIRED"):
                    await host.execute(call)
                call["arguments"] = {"path": "../outside"}
                with self.assertRaisesRegex(ValueError, "WORKSPACE_PATH_OUTSIDE_ROOT"):
                    await host.execute(call)
                call.update(
                    name="denied",
                    implementation=bindings[1]["implementation"],
                    arguments={},
                )
                with self.assertRaises(PermissionError):
                    await host.execute(call)
                await host.freeze()

        asyncio.run(check())

    def test_external_tools_share_the_host_contract_without_workspace_access(self):
        @tool(execution_scope="external_service")
        def external(value: str, *, context) -> Observation:
            self.assertFalse(hasattr(context, "session"))
            self.assertGreater(context.remaining_timeout_ms(), 0)
            return Observation(content=value)

        binding = {
            "name": "external",
            "implementation": {"id": "tools/external"},
            "execution_scope": "external_service",
            "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}},
        }

        async def check():
            host = ToolHost(SchemaRegistry.bundled())
            context = SimpleNamespace(
                config={}, environment=None, remaining_timeout_ms=lambda: 1000
            )
            self.assertEqual(
                host.prepare(
                    [binding], {"tools/external": external}, {"external": context}, {}
                ),
                [binding],
            )
            call = {
                "tool_call_id": "one",
                "name": "external",
                "implementation": binding["implementation"],
                "arguments": {"value": "reply"},
                "timeout_ms": 1000,
            }
            result = await host.execute(call)
            self.assertEqual(result["observation"]["content"], [{"kind": "text", "text": "reply"}])
            await host.freeze()
            with self.assertRaisesRegex(RuntimeError, "FROZEN"):
                await host.execute(call)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
