"""Operator interpreter paths must preserve their virtual environment."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch
import yaml
from uenv.bridge.web import load_console_settings


class ConsoleSettingsTests(unittest.TestCase):
    def test_ray_authentication_is_available_only_to_trusted_training_control(self):
        from uenv.bridge.web import _process_environment
        credentials = {'RAY_AUTH_MODE': 'token', 'RAY_AUTH_TOKEN_PATH': '/private/ray-token',
                       'RAY_AUTH_TOKEN': 'test-ray-secret', 'UENV_SERVICE_AUTH_FILE': '/private/service.json'}
        with patch.dict(os.environ, {**credentials, 'PRIVATE_TEST_SECRET': 'unrelated-secret'}, clear=True):
            self.assertEqual(_process_environment(service_credentials=True), credentials)
            self.assertEqual(_process_environment(), {})

    def test_framework_targets_are_independent_and_execution_paths_stay_absolute(self):
        from uenv.bridge.training_settings import load_training_settings, select_environment
        with tempfile.TemporaryDirectory() as directory:
            supplied = {'control_python': './control/bin/python', 'environments': {
                name: {'python': f'/opt/{name}/bin/python', 'ray_endpoint': f'http://{name}:8265',
                       'shared_directory': f'/shared/{name}'} for name in ('verl', 'slime')}}
            loaded = load_training_settings(supplied, directory)
            for name in ('verl', 'slime'):
                control, target = select_environment(loaded, name)
                self.assertEqual(control, str(Path(directory)/'control/bin/python'))
                self.assertEqual(target, supplied['environments'][name])
            supplied['environments']['slime']['python'] = './slime/python'
            with self.assertRaisesRegex(ValueError, 'TRAINING_EXECUTION_PATH_MUST_BE_ABSOLUTE'):
                load_training_settings(supplied, directory)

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
            self.assertEqual(settings['training']['control_python'], str(venv / 'python'))
            self.assertEqual(settings['deployment_python'], str(venv / 'python'))
            self.assertNotEqual(settings['training']['control_python'], str(system))
            self.assertEqual(settings['training']['environments']['verl']['shared_directory'], str(root / 'jobs'))

    def test_unknown_training_target_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'console.yaml'
            config.write_text(yaml.safe_dump({'training': {'python': '/venv/bin/python', 'ray_endpoint': 'http://ray:8265', 'shared_directory': '/shared/jobs', 'command': 'arbitrary'}}))
            with self.assertRaisesRegex(ValueError, 'INVALID_TRAINING_SETTINGS'):
                load_console_settings(config)
