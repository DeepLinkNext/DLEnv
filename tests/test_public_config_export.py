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
from uenv.bridge.result_export import export_results, iter_run_results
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

    def test_public_run_reuses_existing_expansion_and_requires_metadata(self):
        run = {'run_id': 'selected'}
        with self.assertRaisesRegex(ValueError, 'resolved package metadata'):
            prepare_run(run)
        full = deepcopy(self.fixture.run)
        with patch('uenv.sdk.run_config.expand_run', return_value=full) as expand:
            self.assertEqual(prepare_run(run, {}), full)
            self.assertEqual(expand.call_args.args[:2], (run, {}))
        self.assertEqual(run, {'run_id': 'selected'})

    def test_config_export_resolves_inline_dataset_through_hub(self):
        public = {"dataset":{"id":"test", "revision":"v1", "split":"test", "subset":""}}
        resolved = {"run_id":"bound"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, output = root / "run.json", root / "resolved.json"
            source.write_text(json.dumps(public))
            with patch.dict("os.environ", {}), patch("uenv.bridge.client.resolve_hub_run", return_value=(resolved, {})) as resolve, patch("sys.stdout", new_callable=io.StringIO):
                main(["config", "export", "--run", str(source), "--hub", "http://localhost:1234", "--output", str(output)])
            self.assertEqual(resolve.call_args.args[0], public)
            self.assertEqual(resolve.call_args.args[1].origin.geturl(), "http://localhost:1234")
            self.assertEqual(json.loads(output.read_text()), resolved)

    def test_retry_limit_rejected_before_network(self):
        run = deepcopy(self.fixture.run)
        run['model']['max_transport_retries'] = 1
        with self.assertRaisesRegex(ValueError, 'UNSUPPORTED_MODEL_TRANSPORT_RETRIES'):
            prepare_run(run, registry=self.fixture.registry)

    def test_removed_environment_config_is_rejected_in_full_and_public_runs(self):
        from uenv.sdk.run_config import expand_run
        full = deepcopy(self.fixture.run)
        self.assertNotIn("environment", prepare_run(full, registry=self.fixture.registry))
        for value in ({}, {"question_prefix": "unused"}):
            with self.subTest(value=value):
                invalid = {**full, "environment": value}
                with self.assertRaisesRegex(Exception, "environment"):
                    prepare_run(invalid, registry=self.fixture.registry)
                public = deepcopy(invalid)
                public.pop("schema_version")

                components = [{"component": public["dataset_package"],
                               "roles": ["environment", "scorer"],
                               "role_config_schemas": {}}]
                for role in ("agent", "backend"):
                    components.append({"component": public[role]["implementation"],
                                       "roles": [role],
                                       "role_config_schemas": {role: full[role]["config"]["schema_ref"] for role in [role] if role == "agent"}})
                    if role == "agent":
                        public[role]["config"] = public[role]["config"]["data"]
                public["tools"] = []
                with self.assertRaisesRegex(Exception, "environment"):
                    expand_run(public, {"components": components}, self.fixture.registry)

    def test_removed_backend_and_scoring_configuration_is_rejected(self):
        for role in ("backend", "scoring"):
            for value in ({}, {"runtime_profile": "tutorial"}):
                with self.subTest(role=role, value=value):
                    run = deepcopy(self.fixture.run)
                    run[role]["config"] = value
                    with self.assertRaises(Exception):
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


class SavedResultsExportTests(unittest.TestCase):
    def test_fresh_client_loads_pinned_schema_once_and_rejects_bad_custom_data(self):
        import hashlib
        from uenv.bridge import UEnvClient
        from jsonschema import ValidationError

        f = training_fixtures.TrainingConsumerTests()
        f.setUp()
        hub = Mock()
        hub.data.return_value = {"dataset_package": f.run["dataset_package"]}
        hub.package.return_value = ({}, f.run["dataset_package"])
        hub.register_package_schemas.side_effect = lambda manifest, component, registry: [
            registry.register(schema) for schema in f.registry.extensions.values()
        ]
        client = UEnvClient(channel=Mock(), hub=hub)
        events = deepcopy(f.events)
        events[0]["payload"]["messages"][0]["content"] = [{
            "kind": "structured", "structured": deepcopy(f.batch["episodes"][0]["task"]["input"])
        }]
        blobs = {}

        def store(data):
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            ref = dict(uri="uenv-file://" + digest, digest=digest, size_bytes=len(data), media_type="application/json")
            blobs[ref["uri"]] = data
            return ref

        def result_for_events():
            segment = store(b"\n".join(json.dumps(event).encode() for event in events))
            manifest = dict(f.manifest, event_segments=[segment])
            return dict(f.result, trajectory_ref=store(json.dumps(manifest).encode()))

        client.read_result_file = lambda result, ref: blobs[ref["uri"]]
        result = result_for_events()
        self.assertEqual(client.load_trajectory(result)[1], events)
        self.assertEqual(client.load_trajectory(result)[1], events)
        hub.data.assert_called_once_with(result["dataset"])
        hub.package.assert_called_once_with(f.run["dataset_package"])
        self.assertEqual(hub.register_package_schemas.call_count, 1)
        events[0]["payload"]["messages"][0]["content"][0]["structured"]["data"] = {"unexpected": True}
        with self.assertRaises(ValidationError):
            client.load_trajectory(result_for_events())

    def test_schema_fetch_failure_is_not_cached_or_silently_ignored(self):
        from uenv.bridge import UEnvClient
        f = training_fixtures.TrainingConsumerTests()
        f.setUp()
        hub = Mock()
        hub.data.side_effect = PermissionError("denied")
        client = UEnvClient(channel=Mock(), hub=hub)
        client.read_result_file = Mock()
        for _ in range(2):
            with self.assertRaises(PermissionError):
                client.load_trajectory(f.result)
        self.assertEqual(hub.data.call_count, 2)
        client.read_result_file.assert_not_called()

    def test_pages_and_identity_are_preserved(self):
        client = Mock()
        first, second = {"run_id": "training-1", "episode_id": "a"}, {"run_id": "training-1", "episode_id": "b"}
        client.results.side_effect = [[{"sequence": 3, "result": first}], [{"sequence": 8, "result": second}], []]
        self.assertEqual(list(iter_run_results(client, "training-1")), [first, second])
        self.assertEqual([c.kwargs["after_sequence"] for c in client.results.call_args_list], [0, 3, 8])

    def test_unknown_run_fails_before_reading_results(self):
        client = Mock()
        client.run_status.side_effect = ValueError("RUN_NOT_FOUND")
        with self.assertRaisesRegex(ValueError, "RUN_NOT_FOUND"):
            list(iter_run_results(client, "unknown"))
        client.results.assert_not_called()

    def test_wrong_run_and_nonadvancing_cursor_fail(self):
        for event in ({"sequence": 1, "result": {"run_id": "other"}},
                      {"sequence": 0, "result": {"run_id": "run"}}):
            with self.subTest(event=event):
                client = Mock()
                client.results.return_value = [event]
                with self.assertRaises(ValueError):
                    list(iter_run_results(client, "run"))

    def test_cli_run_export_and_python_training_share_exporter(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("export_example", ROOT / "examples/scripts/export_trajectories.py")
        example = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(example)
        f = training_fixtures.TrainingConsumerTests()
        f.setUp()
        client = Mock(registry=f.registry)
        client.load_trajectory.return_value = (f.manifest, f.events)
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            client.results.side_effect = [[{"sequence": 1, "result": f.result}], []]
            with patch("uenv.bridge.client.UEnvClient", return_value=client), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(main(["export", "--endpoint", "http://localhost:1", "--run-id", f.result["run_id"], "--output", str(root / "cli")]), 0)
            training = root / "training"
            training.mkdir()
            (training / "run-000000.json").write_text(json.dumps({"run_id": f.result["run_id"]}))
            # The next batch may have completed even if its optimizer step failed;
            # no steps.jsonl is needed to retrieve its saved execution evidence.
            second = dict(f.result, run_id="second")
            (training / "run-000001.json").write_text(json.dumps({"run_id": "second"}))
            client.results.side_effect = [[{"sequence": 1, "result": f.result}], [], [{"sequence": 2, "result": second}], []]
            with patch.object(example, "UEnvClient", return_value=client), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(example.main(["--endpoint", "http://localhost:1", "--training-directory", str(training), "--output", str(root / "python")]), 0)
            report = json.loads((root / "python/index.json").read_text())
            self.assertEqual([e["identity"]["run_id"] for e in report["episodes"]], [f.result["run_id"], "second"])
            # Ordinary result files also use this path; no undefined metadata variable.
            source = root / "results.jsonl"
            source.write_text(json.dumps(f.result) + "\n")
            with patch.object(example, "UEnvClient", return_value=client), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(example.main(["--endpoint", "http://localhost:1", "--results", str(source), "--output", str(root / "file")]), 0)
