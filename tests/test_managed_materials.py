import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class ManagedMaterialsTests(unittest.TestCase):
    def test_render_preserves_packages_resources_and_removes_only_generated_fields(self):
        render = module(ROOT/'deploy/managed/render.py').render
        server = {'database': '/server.db', 'clients': {'user': 'private'}}
        worker = {'worker_id': 'old', 'token_file': '/old/token', 'capacity': 2,
                  'resource_capacity': {'cpu_cores': 2}, 'catalog': '/catalog',
                  'runtime': {'session_directory': '/old/session', 'component_packages': [{'component': 'fixed'}],
                              'process_profiles': {'test': {'rootfs': '/rootfs', 'cgroup_parent': '/old'}},
                              'docker': {'socket': '/run/uenv/docker.sock', 'cgroup_parent': '/old'}}}
        provider = {'type': 'kubernetes', 'namespace': 'uenv'}
        result = render(server, worker, provider, {'cpu_cores': 1}, {'enabled': True})
        actual = result['deployment']['worker']['config']
        self.assertNotIn('worker_id', actual)
        self.assertNotIn('cgroup_parent', actual['runtime']['docker'])
        self.assertEqual(actual['runtime']['component_packages'], worker['runtime']['component_packages'])
        self.assertEqual(actual['runtime']['process_profiles']['test'], {'rootfs': '/rootfs'})
        self.assertEqual(worker['worker_id'], 'old')
        self.assertNotIn('deployment', server)
        with self.assertRaises(ValueError):
            render(result, worker, provider, {}, {'enabled': True})

    def test_engine_is_private_and_cgroup_driver_explicit(self):
        command = module(ROOT/'deploy/worker-image/entrypoint.py').engine_command
        self.assertIsNone(command({'runtime': {}}, Path('/delegated')))
        with self.assertRaises(ValueError):
            command({'runtime': {'docker': {'socket': '/var/run/docker.sock'}}}, Path('/delegated'))
        args = command({'runtime': {'docker': {'socket': '/run/uenv/docker.sock'}}}, Path('/delegated'))
        self.assertIn('--exec-opt=native.cgroupdriver=cgroupfs', args)
        self.assertIn('--cgroup-parent=/delegated/tasks', args)

    def test_training_example_rejects_unsupported_modes_before_loading_models(self):
        validate = module(ROOT/'examples/verl/train.py').validate_example
        run = json.loads((ROOT/'tests/fixtures/contracts/episodes/gsm8k/run_spec.json').read_text())
        run['purpose'] = 'training'
        run['model']['source'] = 'real'
        run['model']['generation']['temperature'] = 1
        run['training'] = {'parallel_mode': 'sync', 'version_policy': 'fixed_episode', 'require_token_trace': True}
        validate(run)
        run['training']['parallel_mode'] = 'fully_async'
        with self.assertRaisesRegex(ValueError, 'sync/fixed_episode'):
            validate(run)
