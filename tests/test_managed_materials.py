import importlib.util
from copy import deepcopy
import json
import os
import shutil
from pathlib import Path
import unittest
import subprocess
import sys
import tempfile
import yaml

ROOT = Path(__file__).resolve().parents[1]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class ManagedMaterialsTests(unittest.TestCase):
    def installed_inputs(self, root):
        generation = root / 'generations/one'
        shutil.copytree(ROOT / 'deploy/config', generation / 'config')
        (generation / 'rootfs').mkdir()
        (root / 'config').symlink_to(generation / 'config', target_is_directory=True)
        (root / 'release/venv/bin').mkdir(parents=True)
        (root / 'current').symlink_to(root / 'release', target_is_directory=True)
        package = {'component': {'id': 'datasets/test', 'version': '1.0.0', 'digest': 'sha256:' + 'a' * 64},
                   'directory': '/packages/' + 'a' * 64, 'native_profiles': ['tutorial']}
        server = yaml.safe_load((generation / 'config/server.yaml').read_text())
        worker = yaml.safe_load((generation / 'config/worker.yaml').read_text())
        worker['tls'] = {'certificate': 'credentials/worker/cert', 'private_key': 'credentials/worker/key'}
        control = yaml.safe_load((ROOT / 'deploy/managed/control-resources.yaml').read_text())
        autoscaling = yaml.safe_load((ROOT / 'deploy/managed/autoscaling.yaml').read_text())
        provider = yaml.safe_load((ROOT / 'deploy/managed/kubernetes.yaml').read_text())
        provider['storage_class'] = 'test-storage'
        provider['container_template']['image'] = 'example/worker@sha256:' + 'b' * 64
        return server, worker, provider, control, autoscaling, package

    def test_command_renders_yaml_and_preserves_private_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for old_format in (False, True):
                inputs = {"server": {"metadata":{"python":"/python","worker_program":"/worker","hub":{"cache":"/cache"}}},
                    "worker": {"components":{}, "runtime": {"process_profiles": {}}},
                    "provider": {"type": "kubernetes", "namespace": "uenv"},
                    "control-resources": {"cpu_cores": 1}, "autoscaling": {"enabled": True}}
                args = [sys.executable, str(ROOT / "deploy/managed/render.py")]
                for name, value in inputs.items():
                    path = root / (name + (".json" if old_format else ".yaml"))
                    path.write_text(json.dumps(value) if old_format else "# Configuration\n" + yaml.safe_dump(value))
                    args += ["--" + name, str(path)]
                output = root / ("legacy.yaml" if old_format else "managed.yaml")
                args += ["--output", str(output)]
                subprocess.run(args, check=True, capture_output=True)
                config = yaml.safe_load(output.read_text())
                self.assertNotIn("clients", config)
                self.assertTrue(config["autoscaling"]["enabled"])
                self.assertEqual(config["deployment"]["worker"]["control_resources"]["cpu_cores"], 1)
                self.assertNotEqual(subprocess.run(args, capture_output=True).returncode, 0)

    def test_render_preserves_packages_resources_and_removes_only_generated_fields(self):
        render = module(ROOT/'deploy/managed/render.py').render
        server = {'database': '/server.db', 'metadata':{'python':'/python','worker_program':'/worker','hub':{'cache':'/cache'}}}
        worker = {'worker_id': 'old', 'capacity': 2,
                  'resource_capacity': {'cpu_cores': 2}, 'components':{'agents':[{'id':'agents/plain','version':'1.0.1'}]},
                  'runtime': {'session_directory': '/old/session',
                              'process_profiles': {'test': {'rootfs': '/rootfs', 'cgroup_parent': '/old'}},
                              'docker': {'socket': '/run/uenv/docker.sock', 'cgroup_parent': '/old'}}}
        provider = {'type': 'kubernetes', 'namespace': 'uenv'}
        result = render(server, worker, provider, {'cpu_cores': 1}, {'enabled': True})
        actual = result['deployment']['worker']['config']
        self.assertNotIn('worker_id', actual)
        self.assertNotIn('cgroup_parent', actual['runtime']['docker'])
        self.assertEqual(actual['components'], worker['components'])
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
