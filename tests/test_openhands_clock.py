"""Agent-owned context clock wiring; no model, tools or framework loop replaced."""
import importlib.util
import unittest
from unittest.mock import patch, Mock

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import model_json_schema
from uenv.sdk.errors import RpcError
from uenv_openhands_agent.agent import OpenHandsAgent, _context_kwargs
from uenv_openhands_agent.models import OpenHandsAgentConfig


class OpenHandsClockTests(unittest.TestCase):
    def test_empty_default_does_not_replace_sdk_current_time(self):
        self.assertEqual(_context_kwargs('suffix', ''), {'system_message_suffix': 'suffix'})

    def test_fixed_string_is_not_parsed_reformatted_or_refreshed(self):
        value = '2026-10-10T13:14:15.123456+00:00'
        self.assertEqual(_context_kwargs('suffix', value),
                         {'system_message_suffix': 'suffix', 'current_datetime': value})

    def test_schema_exposes_string_clock_default(self):
        clock = model_json_schema(OpenHandsAgentConfig)['properties']['current_datetime']
        self.assertEqual(clock['type'], 'string')
        self.assertEqual(clock['default'], '')

    def prepare(self, config):
        agent = OpenHandsAgent(config=config)
        with patch('uenv_openhands_agent.agent.OpenHandsIntegration') as integration:
            integration.return_value.tool_definitions.return_value = {'selected': 'tool'}
            result = agent.prepare(Mock(), [], {}, {}, '/workspace/repo', 'openai/model')
            self.assertEqual(result, {'selected': 'tool'})
            return integration.call_args

    def test_legacy_complete_config_keeps_native_clock(self):
        call = self.prepare({'system_prompt': '', 'final_answer_tool': ''})
        self.assertEqual(call.args[-1], '')

    def test_explicit_clock_reaches_native_session_only(self):
        call = self.prepare({'system_prompt': 'suffix', 'final_answer_tool': '',
                             'context_condensation': True, 'current_datetime': 'recorded date'})
        self.assertEqual(call.args[-3:], ('', True, 'recorded date'))

    def test_wrong_clock_type_is_rejected(self):
        agent = OpenHandsAgent(config={'system_prompt': '', 'final_answer_tool': '', 'current_datetime': 123})
        with patch('uenv_openhands_agent.agent.OpenHandsIntegration') as integration:
            with self.assertRaises(RpcError):
                agent.prepare(Mock(), [], {}, {}, '/workspace/repo', 'openai/model')
            integration.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec('openhands') is not None, 'real SDK absent in this Python')
    def test_real_sdk_preserves_exact_initial_datetime_string(self):
        from openhands.sdk.context import AgentContext
        value = '2026-10-10T13:14:15.123456+00:00'
        context = AgentContext(**_context_kwargs('', value))
        self.assertEqual(context.get_formatted_datetime(), value)
        self.assertEqual(context.get_formatted_datetime(), value)


if __name__ == '__main__':
    unittest.main()
