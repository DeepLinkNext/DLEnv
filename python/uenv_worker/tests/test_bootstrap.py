import unittest

from uenv.sdk.tools import ToolDefinition
from uenv.worker.bootstrap import definitions


class BootstrapTests(unittest.TestCase):
    def test_agent_receives_remote_tool_schema_without_executor(self):
        loaded = {"declaration": {"id": "datasets/demo"}, "tools": {}}
        config = {
            "tool_bindings": [
                {
                    "name": "lookup",
                    "execution_scope": "sandbox",
                    "implementation": {"id": "tools/example/tools/lookup"},
                }
            ],
            "tool_schemas": {
                "lookup": {
                    "description": "Lookup",
                    "input_schema": {"type": "object", "properties": {}},
                }
            },
        }
        tools = definitions(loaded, config, "agent_state")
        definition = tools["tools/example/tools/lookup"]
        self.assertIsInstance(definition, ToolDefinition)
        with self.assertRaisesRegex(RuntimeError, "REMOTE_TOOL_REQUIRES_WORKER_STEP"):
            definition.execute()
