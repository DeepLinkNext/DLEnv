import unittest
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uenv_openhands_agent.tools import PortableTerminalTool, TerminalTool


class TerminalBackendSelectionTests(unittest.TestCase):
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
