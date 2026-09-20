import io
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from uenv.sdk.run_config import prepare_run
from uenv.sdk import SchemaRegistry
from uenv.bridge.commands import main
from uenv.bridge.result_export import export_results
from tests import test_training_consumer as training_fixtures

ROOT = Path(__file__).resolve().parents[1]


class PublicConfigExportTests(unittest.TestCase):
    def setUp(self):
        fixture = training_fixtures.TrainingConsumerTests()
        fixture.setUp()
        self.fixture = fixture

    def test_full_run_export_is_offline_exclusive_and_unchanged(self):
        run = self.fixture.run
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp)/'run.json', Path(temp)/'resolved.json'
            source.write_text(json.dumps(run))
            # Tests use a package schema registered by the fixture.
            with patch('uenv.sdk.run_config.SchemaRegistry.bundled', return_value=self.fixture.registry), patch('sys.stdout', new_callable=io.StringIO):
                main(['config', 'export', '--run', str(source), '--output', str(output)])
                self.assertEqual(json.loads(output.read_text()), run)
                with self.assertRaises(FileExistsError):
                    main(['config', 'export', '--run', str(source), '--output', str(output)])

    def test_public_run_reuses_existing_expansion_and_requires_index(self):
        run = {'run_id': 'selected'}
        with self.assertRaisesRegex(ValueError, 'installed package index'):
            prepare_run(run)
        full = deepcopy(self.fixture.run)
        with patch('uenv.sdk.run_config.expand_run', return_value=full) as expand:
            self.assertEqual(prepare_run(run, {}), full)
            self.assertEqual(expand.call_args.args[:2], (run, {}))
        self.assertEqual(run, {'run_id': 'selected'})

    def test_config_export_binds_inline_dataset_from_installed_catalog(self):
        release = json.loads(
            (
                ROOT
                / "tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
            ).read_text()
        )
        dataset = deepcopy(release["manifest"]["dataset"])
        public = {"dataset": dataset, "purpose": "evaluation"}
        resolved = {
            "run_id": "bound",
            "dataset_package": release["manifest"]["dataset_package"],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run, index, output = root / "run.json", root / "index.json", root / "resolved.json"
            run.write_text(json.dumps(public))
            index.write_text(json.dumps({"datasets": [release]}))
            with (
                patch("uenv.sdk.run_config.prepare_run", return_value=resolved) as prepare,
                patch("sys.stdout", new_callable=io.StringIO),
            ):
                main(
                    [
                        "config",
                        "export",
                        "--run",
                        str(run),
                        "--index",
                        str(index),
                        "--output",
                        str(output),
                    ]
                )
            submitted = prepare.call_args.args[0]
            self.assertNotIn("dataset", submitted)
            self.assertEqual(
                submitted["dataset_package"],
                release["manifest"]["dataset_package"],
            )
            self.assertEqual(json.loads(output.read_text()), resolved)

    def test_retry_limit_rejected_before_network(self):
        run = deepcopy(self.fixture.run)
        run['model']['max_transport_retries'] = 1
        with self.assertRaisesRegex(ValueError, 'UNSUPPORTED_MODEL_TRANSPORT_RETRIES'):
            prepare_run(run, registry=self.fixture.registry)

    def test_export_retains_identity_partial_and_authorization_failure(self):
        f = self.fixture
        manifest = deepcopy(f.manifest)
        manifest['trajectory_status'] = 'final_partial'
        client = Mock(registry=f.registry)
        client.load_trajectory.return_value = (manifest, f.events)
        client.read_result_file.side_effect = PermissionError('secret transport text')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)/'archive'
            report = export_results(client, [f.result, f.result], root, attachments=True)
            self.assertEqual(report['exit_code'], 1)
            self.assertEqual(len(report['episodes']), 2)
            self.assertEqual(client.read_result_file.call_count, 2)
            self.assertNotIn('secret transport text', (root/'index.json').read_text())
            self.assertEqual(json.loads((root/'episode-000000/result.json').read_text()), f.result)
            with self.assertRaises(FileExistsError):
                export_results(client, [], root)

    def test_export_success_and_unsafe_identifiers_never_become_paths(self):
        import hashlib
        f = self.fixture
        content = b'attachment'
        reference = dict(f.reference, digest='sha256:'+hashlib.sha256(content).hexdigest(), size_bytes=len(content))
        reference['uri'] = 'uenv-file://' + reference['digest']
        result = deepcopy(f.result)
        result['episode_id'] = '../../outside'
        result['trajectory_ref'] = reference
        client = Mock(registry=f.registry)
        client.load_trajectory.return_value = (dict(f.manifest, event_segments=[]), [])
        client.read_result_file.return_value = content
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)/'archive'
            report = export_results(client, [result], root, attachments=True)
            self.assertEqual(report['exit_code'], 0)
            self.assertEqual((root/'episode-000000/file-000001').read_bytes(), content)
            self.assertFalse((Path(temp)/'outside').exists())
