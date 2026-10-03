"""Operator interpreter paths must preserve their virtual environment."""
from pathlib import Path
import tempfile
import unittest
import yaml
from uenv.bridge.web import load_console_settings


class ConsoleSettingsTests(unittest.TestCase):
    def test_linked_python_retains_venv_path_for_training_and_deployment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            system = root / 'system-python'
            system.write_text('executable target')
            venv = root / 'venv/bin'
            venv.mkdir(parents=True)
            (venv / 'python').symlink_to(system)
            config = root / 'console.yaml'
            config.write_text(yaml.safe_dump({
                'deployment_python': './venv/bin/python',
                'training': {'python': './venv/bin/python', 'ray_endpoint': 'http://127.0.0.1:8265', 'shared_directory': './jobs'},
            }))
            settings = load_console_settings(config)
            self.assertEqual(settings['training']['python'], str(venv / 'python'))
            self.assertEqual(settings['deployment_python'], str(venv / 'python'))
            self.assertNotEqual(settings['training']['python'], str(system))
            self.assertEqual(settings['training']['shared_directory'], str(root / 'jobs'))

    def test_unknown_training_target_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'console.yaml'
            config.write_text(yaml.safe_dump({'training': {'python': '/venv/bin/python', 'ray_endpoint': 'http://ray:8265', 'shared_directory': '/shared/jobs', 'command': 'arbitrary'}}))
            with self.assertRaisesRegex(ValueError, 'INVALID_TRAINING_SETTINGS'):
                load_console_settings(config)
