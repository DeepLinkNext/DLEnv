import unittest
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uenv_openhands_agent.tools import PortableTerminalTool, TerminalTool


class TerminalBackendSelectionTests(unittest.TestCase):
    def test_shell_text_and_persistent_state_survive_native_escaping(self):
        from pathlib import Path
        from openhands.tools.terminal.definition import TerminalAction
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'repo').mkdir()
            Path(directory, 'repo/a.py').write_text('def blob(self): pass\n')
            state = SimpleNamespace(workspace=SimpleNamespace(working_dir=directory), env_observation_persistence_dir=None)
            tool = PortableTerminalTool.create(state, terminal_type='subprocess')[0].executor
            try:
                commands = [
                    ('cd repo && export UENV_TERMINAL_FIXTURE=kept', None),
                    (r"find . -name '*.py' -exec grep -l 'def blob(self)' {} \;", './a.py'),
                    (r'printf "%s\n" one\;two three\|four', 'three|four'),
                    ('printf "%s\\n" "$UENV_TERMINAL_FIXTURE"', 'kept'),
                    ("printf '%s\\n' \"quote's and $UENV_TERMINAL_FIXTURE\"", "quote's and kept"),
                    ("cat <<'END'\na;b|c\\d\nEND", 'a;b|c\\d'),
                ]
                for command, expected in commands:
                    action = TerminalAction(command=command, timeout=10)
                    result = tool(action)
                    self.assertEqual(action.command, command)
                    self.assertEqual(result.exit_code, 0, result.text)
                    self.assertEqual(result.command, command)
                    self.assertEqual(Path(result.metadata.working_dir), Path(directory, 'repo'))
                    if expected is not None:
                        self.assertIn(expected, result.text)
                result = tool(TerminalAction(command='false', timeout=10))
                self.assertNotEqual(result.exit_code, 0)
            finally:
                tool.close()

    def test_input_and_invalid_reset_keep_upstream_behavior(self):
        from openhands.tools.terminal.definition import TerminalAction
        with tempfile.TemporaryDirectory() as directory:
            state = SimpleNamespace(workspace=SimpleNamespace(working_dir=directory), env_observation_persistence_dir=None)
            tool = PortableTerminalTool.create(state, terminal_type='subprocess')[0].executor
            try:
                result = tool(TerminalAction(command='read value; printf "%s\\n" "$value"', timeout=1))
                self.assertEqual(result.exit_code, -1, result.model_dump_json())
                result = tool(TerminalAction(command='literal;value', is_input=True, timeout=5))
                self.assertIn('literal;value', result.text)
                self.assertEqual(result.exit_code, 0)
                with self.assertRaisesRegex(ValueError, 'Cannot use reset=True with is_input=True'):
                    tool(TerminalAction(command='x', reset=True, is_input=True))
            finally:
                tool.close()

    def test_real_official_factory_accepts_subprocess_backend_and_closes(self):
        from uenv_openhands_agent import tools
        which = tools.shutil.which
        def available(command, *args, **kwargs):
            return None if command == "tmux" else which(command, *args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            state = SimpleNamespace(workspace=SimpleNamespace(working_dir=directory), env_observation_persistence_dir=None)
            with patch("uenv_openhands_agent.tools.shutil.which", side_effect=available):
                definitions = PortableTerminalTool.create(state)
            self.assertEqual(len(definitions), 1)
            definitions[0].executor.close()

    def test_absent_or_unsearchable_tmux_uses_official_subprocess_backend(self):
        state = object()
        with patch("uenv_openhands_agent.tools.shutil.which", return_value=None), patch.object(TerminalTool, "create", return_value=[]) as create:
            self.assertEqual(PortableTerminalTool.create(state), [])
        create.assert_called_once_with(state, terminal_type="subprocess")

    def test_available_tmux_preserves_official_detection_and_arguments(self):
        state = object()
        with patch("uenv_openhands_agent.tools.shutil.which", return_value="/usr/bin/tmux"), patch.object(TerminalTool, "create", return_value=[]) as create:
            self.assertEqual(PortableTerminalTool.create(state, no_change_timeout_seconds=5), [])
        create.assert_called_once_with(state, no_change_timeout_seconds=5)
