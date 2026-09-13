"""Framework behavior belongs to its Agent package."""

import importlib
import sys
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
