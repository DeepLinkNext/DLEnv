import unittest
import os
from unittest.mock import patch
from uenv.sdk import Observation, text_part
from uenv.sdk.tools import ToolDefinition
from uenv.worker.bootstrap import definitions, settings


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_is_consumed_before_any_tool_child_process_starts(self):
        with patch.dict(os.environ, {"UENV_BOOTSTRAP": '{"schemas": []}', "PATH": "/bin"}):
            self.assertEqual(settings(), {"schemas": []})
            self.assertNotIn("UENV_BOOTSTRAP", os.environ)
            self.assertEqual(os.environ["PATH"], "/bin")

    def test_task_host_loads_selected_python_executors_for_all_scopes(self):
        definition = ToolDefinition(
            "Lookup", {"type": "object"},
            lambda *args: Observation(content=[text_part("ok")]),
        )
        loaded = {
            "declaration": {"id": "datasets/demo"},
            "tools": {"lookup": definition, "unused": definition},
        }
        for scope in ("sandbox", "agent_state", "external_service"):
            config = {
                "tool_bindings": [
                    {
                        "name": "lookup",
                        "execution_scope": scope,
                        "implementation": {"id": "datasets/demo/tools/lookup"},
                    }
                ]
            }
            selected = definitions(loaded, config, None)
            self.assertEqual(list(selected), ["datasets/demo/tools/lookup"])
            self.assertEqual(
                selected["datasets/demo/tools/lookup"].execute(),
                Observation(content=[text_part("ok")]),
            )
