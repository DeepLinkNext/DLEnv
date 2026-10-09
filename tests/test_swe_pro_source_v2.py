"""Offline V2 preparation preserves the existing Adapter and runtime contracts."""
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

def load(name):
    p = ROOT / 'examples/datasets' / name
    spec = importlib.util.spec_from_file_location('v2_' + p.stem, p)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class SweProV2SourceTests(unittest.TestCase):
    def task(self):
        return dict(sample_id='instance_example__repo-one', repo='example/repo', base_commit='a' * 40)

    def declaration(self, path='/testbed'):
        return dict(image='ghcr.io/scaleapi/swe-bench_pro-v2@sha256:' + '1' * 64,
                    platform='linux/amd64', repo_source_path=path)

    def test_offline_mapping_retains_original_identity_and_path(self):
        m = load('prepare_swe_source.py'); task = self.task(); record = self.declaration()
        with tempfile.TemporaryDirectory() as d, patch.object(m.subprocess, 'run', side_effect=AssertionError('no engine')), patch.object(m.subprocess, 'check_output', side_effect=AssertionError('no inspect')):
            output = Path(d) / 'images.json'
            m.prepare_v2_images([task], {task['sample_id']: record}, output)
            self.assertEqual(json.loads(output.read_bytes()), {task['sample_id']: {'image': record['image'], 'repo_source_path': '/testbed'}})
            before = output.read_bytes()
            m.prepare_v2_images([task], {task['sample_id']: record}, output)
            self.assertEqual(output.read_bytes(), before)

    def test_invalid_or_missing_metadata_never_writes_output(self):
        m = load('prepare_swe_source.py'); task = self.task()
        invalid = [None, self.declaration()['image'], {},
                   {**self.declaration(), 'platform': 'linux/arm64'},
                   {**self.declaration(), 'repo_source_path': '/guess'},
                   {**self.declaration(), 'repo_source_path': ''},
                   {**self.declaration(), 'image': 'ghcr.io/scaleapi/swe-bench_pro-v2:latest'},
                   {**self.declaration(), 'extra': True}]
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'images.json'
            for record in invalid:
                with self.subTest(record=record), self.assertRaises(ValueError):
                    m.prepare_v2_images([task], {task['sample_id']: record}, output)
                self.assertFalse(output.exists())

    def test_complete_unique_coverage_and_exact_commit_required(self):
        m = load('prepare_swe_source.py'); task = self.task(); records = {task['sample_id']: self.declaration()}
        cases = [([], {}), ([task, task], records), ([task], {}),
                 ([task], {**records, 'another': self.declaration()}),
                 ([{**task, 'base_commit': 'main'}], records)]
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'images.json'
            for tasks, declaration in cases:
                with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                    m.prepare_v2_images(tasks, declaration, output)
                self.assertFalse(output.exists())

    def test_changed_fixed_metadata_preserves_completed_output(self):
        m = load('prepare_swe_source.py'); task = self.task()
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'images.json'
            m.prepare_v2_images([task], {task['sample_id']: self.declaration()}, output)
            before = output.read_bytes()
            for record in [self.declaration('/app'), {**self.declaration(), 'image': self.declaration()['image'][:-1] + '2'}]:
                with self.assertRaisesRegex(ValueError, 'Existing'):
                    m.prepare_v2_images([task], {task['sample_id']: record}, output)
                self.assertEqual(output.read_bytes(), before)

    def test_legacy_checkpoint_can_complete_without_engine(self):
        m = load('prepare_swe_source.py'); task = self.task(); record = self.declaration()
        bound = {**task, 'image': record['image']}
        source = hashlib.sha256(json.dumps(['swe_pro', 'v2', [bound]], sort_keys=True).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'images.json'; progress = output.with_name(output.name + '.partial')
            progress.write_text(json.dumps({'source': source, 'images': {task['sample_id']: {'image': record['image'], 'repo_source_path': record['repo_source_path']}}}))
            m.prepare_v2_images([task], {task['sample_id']: record}, output)
            self.assertTrue(output.exists()); self.assertFalse(progress.exists())

    def test_wrong_legacy_checkpoint_is_preserved(self):
        m = load('prepare_swe_source.py'); task = self.task()
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'images.json'; progress = output.with_name(output.name + '.partial')
            progress.write_text(json.dumps({'source': 'changed', 'images': {}})); before = progress.read_bytes()
            with self.assertRaisesRegex(ValueError, 'Partial'):
                m.prepare_v2_images([task], {task['sample_id']: self.declaration()}, output)
            self.assertFalse(output.exists()); self.assertEqual(progress.read_bytes(), before)

    def test_v2_engine_parameters_fail_before_reading_source(self):
        m = load('prepare_swe_source.py')
        for kwargs in [{'engine': 'docker'}, {'image_mappings': []}]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'offline'):
                m.prepare_raw(Path('/unused'), 'swe_pro', version='v2', **kwargs)

    def test_v2_preserves_parquet_and_requires_full_task_set(self):
        m = load('prepare_swe_source.py')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); raw = root / 'raw'; raw.mkdir(); (root / 'swe_pro').mkdir(); m.__file__ = str(root / 'prepare.py')
            data = b'fixed original parquet bytes'; (raw / 'test.parquet').write_bytes(data)
            rows = [dict(instance_id=f'instance_example__repo-{i}', repo='example/repo', base_commit='a' * 40) for i in range(642)]
            manifest = ''.join('f' * 64 + '  tasks/' + r['instance_id'] + '/instruction.md\n' for r in rows)
            (raw / 'official/v2').mkdir(parents=True); (raw / 'official/v2/SHA256SUMS').write_text(manifest)
            entry = dict(path='test.parquet', partition='test', records=642, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            companion = dict(path='official/v2/SHA256SUMS', size_bytes=len(manifest), sha256=hashlib.sha256(manifest.encode()).hexdigest())
            source = dict(files=[entry], companions=[companion], source_commit='a' * 40, dataset_revision='b' * 40, images={r['instance_id']: self.declaration() for r in rows}, splits={'test': dict(split='test', subset='', count=642)})
            spec = root / 'swe_pro/source-v2.json'; spec.write_text(json.dumps(source))
            parquet = types.ModuleType('pyarrow.parquet'); parquet.ParquetFile = lambda p: types.SimpleNamespace(iter_batches=lambda: [types.SimpleNamespace(to_pylist=lambda: rows)])
            arrow = types.ModuleType('pyarrow'); arrow.parquet = parquet
            with patch.dict(sys.modules, {'pyarrow': arrow, 'pyarrow.parquet': parquet}), patch.object(m.subprocess, 'run', side_effect=AssertionError('no process')), patch.object(m.subprocess, 'check_output', side_effect=AssertionError('no inspect')):
                m.prepare_raw(raw, 'swe_pro', version='v2')
                self.assertEqual((raw / 'test.parquet').read_bytes(), data); self.assertFalse(list(raw.glob('*.jsonl')))
                bindings = json.loads((raw / 'image-bindings.json').read_bytes())
                self.assertEqual(len(bindings['tasks']), 642)
                self.assertEqual(bindings['tasks'][rows[0]['instance_id']]['repo_source_path'], '/testbed')
                before = (raw / 'image-bindings.json').read_bytes()
                m.prepare_raw(raw, 'swe_pro', version='v2'); self.assertEqual((raw / 'image-bindings.json').read_bytes(), before)
                source['images'].pop(rows[0]['instance_id']); spec.write_text(json.dumps(source))
                with self.assertRaisesRegex(ValueError, 'complete official 642'):
                    m.prepare_raw(raw, 'swe_pro', version='v2')
                self.assertEqual((raw / 'image-bindings.json').read_bytes(), before)

    def test_v2_manifest_declares_complete_pinned_metadata(self):
        s = json.loads((ROOT / 'examples/datasets/swe_pro/source-v2.json').read_bytes())
        self.assertEqual(s['files'][0]['records'], 642); self.assertEqual(len(s['images']), 642)
        for record in s['images'].values():
            self.assertEqual(set(record), {'image', 'platform', 'repo_source_path'})
            self.assertEqual(record['platform'], 'linux/amd64')
            self.assertIn(record['repo_source_path'], ('/app', '/testbed'))
            self.assertRegex(record['image'], r'^ghcr\.io/scaleapi/swe-bench_pro-v2@sha256:[0-9a-f]{64}$')
        material = [p for p in s['companions'] if p['path'].startswith('official/v2/') and not p['path'].endswith('/SHA256SUMS')]
        self.assertEqual(len(material), 6436)
        self.assertEqual({p['path'].split('/')[3] for p in material if p['path'].startswith('official/v2/tasks/')}, set(s['images']))

    def test_other_dataset_versions_remain_rejected(self):
        for module, method, args in [('download.py', 'download', (Path('/unused'), 'scitab', 'v2')), ('prepare_swe_source.py', 'prepare_raw', (Path('/unused'), 'swe_verified', None, 'v2'))]:
            with self.assertRaisesRegex(ValueError, 'only for SWE-Pro'):
                getattr(load(module), method)(*args)

    def test_runtime_missing_repository_and_commit_still_fail(self):
        script = ROOT / 'packages/datasets/swe_pro/src/swe_pro/repository.py'
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); image = root / 'image'; image.mkdir()
            def invoke(base, destination):
                req = root / 'request.json'
                req.write_text(json.dumps({'input': {'workspace_path': str(root / destination), 'repo_source_path': str(image), 'base_commit': base}, 'archives': []}))
                return subprocess.run([sys.executable, '-B', str(script), str(req)], cwd=root, capture_output=True, text=True)
            absent = invoke('a' * 40, 'missing-repo')
            self.assertNotEqual(absent.returncode, 0); self.assertIn('REPOSITORY_NOT_PREPARED_IN_RUNTIME', absent.stderr)
            subprocess.run(['git', 'init', '-q', str(image)], check=True)
            missing = invoke('a' * 40, 'missing-commit')
            self.assertNotEqual(missing.returncode, 0); self.assertIn('REPOSITORY_PREPARATION_FAILED', missing.stderr)

if __name__ == '__main__':
    unittest.main()
