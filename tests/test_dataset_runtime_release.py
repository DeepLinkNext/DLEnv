"""Deployment role runtimes include declared dataset dependencies offline."""
from pathlib import Path
import hashlib
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT))
from build_deployment import dataset_runtime_requirements, write_runtime_lock
from deploy.runtime.prepare_runtime import locked_requirements


class DatasetRuntimeReleaseTests(unittest.TestCase):
    def test_declared_extras_and_pins_are_preserved_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, deps in [('one', ['uenv-sdk==0.1.0']),
                               ('two', ['uenv-sdk==0.1.0', 'profiles[validate]==0.0.9'])]:
                project = root / 'packages/datasets' / name / 'pyproject.toml'
                project.parent.mkdir(parents=True)
                project.write_text('[project]\ndependencies = ' + repr(deps) + '\n')
            self.assertEqual(dataset_runtime_requirements(root),
                             ['profiles[validate]==0.0.9', 'uenv-sdk==0.1.0'])

    def test_complete_resolved_wheel_set_is_hashed_for_offline_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ['uenv_worker_python-0.1.0-py3-none-any.whl',
                         'profiles-0.0.9-py3-none-any.whl',
                         'extra_dependency-1.0-py3-none-any.whl']:
                (root / name).write_bytes(name.encode())
            lock = write_runtime_lock(root, root / 'requirements.lock')
            content = locked_requirements(lock).decode()
            self.assertEqual(len(content.splitlines()), 3)
            self.assertIn('extra-dependency==1.0 --hash=sha256:' +
                          hashlib.sha256(b'extra_dependency-1.0-py3-none-any.whl').hexdigest(), content)
            self.assertEqual(lock, write_runtime_lock(root, lock))

    def test_conflicting_versions_and_empty_role_wheelhouse_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(ValueError, 'uenv-worker-python'):
                write_runtime_lock(root, root / 'requirements.lock')
            for version in ['0.1.0', '0.2.0']:
                (root / f'uenv_worker_python-{version}-py3-none-any.whl').touch()
            with self.assertRaisesRegex(ValueError, 'Conflicting'):
                write_runtime_lock(root, root / 'requirements.lock')
