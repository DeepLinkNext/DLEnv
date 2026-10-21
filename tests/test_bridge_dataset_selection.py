"""One run configuration owns Hub and raw dataset selection."""

from copy import deepcopy
from contextlib import redirect_stderr
import io
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient


ROOT = Path(__file__).resolve().parents[1]
DATASET = {
    "id": "gsm8k",
    "revision": "synthetic-design-fixture-v1",
    "split": "example",
    "subset": "",
}


class FakeHub(HubClient):
    def __init__(self, total=0):
        super().__init__('http://localhost:2')
        self.release = json.loads(
            (
                ROOT
                / "tests/fixtures/contracts/episodes/gsm8k/dataset_release.json"
            ).read_text()
        )
        self.manifest = json.loads(
            (
                ROOT / "tests/fixtures/contracts/packages/gsm8k/manifest.json"
            ).read_text()
        )
        self.total = total
        self.calls = []

    def dataset_release(self, dataset):
        if dataset != DATASET:
            raise ValueError("unexpected dataset")
        return deepcopy(self.release)

    def package(self, component):
        return deepcopy(self.manifest), deepcopy(component)

    def register_package_schemas(self, manifest, component, registry):
        return None

    def samples(
        self, dataset, *, sample_ids=None, offset=None, limit, registry=None
    ):
        self.calls.append(
            {
                "sample_ids": deepcopy(sample_ids),
                "offset": offset,
                "limit": limit,
            }
        )
        if sample_ids is not None:
            return [{"sample_id": value} for value in sample_ids]
        start = offset or 0
        return [
            {"sample_id": str(value)}
            for value in range(start, min(self.total, start + limit))
        ]


class BridgeDatasetSelectionTests(unittest.TestCase):
    def test_input_confirmation_falls_back_only_for_absence_or_legacy_server(self):
        import grpc
        from uenv.v1 import common_pb2

        class Failure(grpc.RpcError):
            def __init__(self, code, detail):
                self.status, self.detail = code, detail
            def code(self):
                return self.status
            def details(self):
                return self.detail

        client = self.client()
        reference = {'uri': 'data', 'digest': 'sha256:' + 'a' * 64,
                     'size_bytes': 1, 'media_type': 'text/plain'}
        for code, detail in [(grpc.StatusCode.NOT_FOUND, 'INPUT_FILE_NOT_FOUND'),
                             (grpc.StatusCode.FAILED_PRECONDITION, 'ARTIFACT_INTEGRITY_MISMATCH')]:
            with self.subTest(detail=detail):
                client.stub.UploadInputFile = Mock(side_effect=Failure(code, detail))
                self.assertFalse(UEnvClient._input_file_present(client, reference))
        for code, detail in [(grpc.StatusCode.FAILED_PRECONDITION, 'INPUT_FILE_INTEGRITY_MISMATCH'),
                             (grpc.StatusCode.UNAVAILABLE, 'transport failure')]:
            with self.subTest(detail=detail):
                client.stub.UploadInputFile = Mock(side_effect=Failure(code, detail))
                with self.assertRaises(Failure):
                    UEnvClient._input_file_present(client, reference)
        client.stub.UploadInputFile = Mock(return_value=common_pb2.ArtifactRef(**reference))
        self.assertTrue(UEnvClient._input_file_present(client, reference))
        headers = list(client.stub.UploadInputFile.call_args.args[0])
        self.assertEqual(len(headers), 1)
        self.assertTrue(headers[0].check_existing)
        client.stub.UploadInputFile.return_value.uri = 'another-file'
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            UEnvClient._input_file_present(client, reference)

    def test_verified_server_input_avoids_download_and_upload(self):
        hub = FakeHub(total=1)
        reference = {"uri": "task.txt", "digest": "sha256:" + "a" * 64,
                     "size_bytes": 1, "media_type": "text/plain"}
        hub.release["manifest"]["artifacts"] = [reference]
        client = self.client()
        client.prepare = lambda *args, **kwargs: {"episodes": [
            {"task": {"input": {"document": reference}}}]}
        client._input_file_present = Mock(return_value=True)
        hub.cached_data_file = Mock(side_effect=AssertionError("unexpected transfer"))
        client.upload_file = Mock(side_effect=AssertionError("unexpected upload"))
        client.prepare_hub(self.run_config(), hub=hub)
        client._input_file_present.assert_called_once_with(reference)
        hub.cached_data_file.assert_not_called()
        # An existing Server object must not bypass publication membership.
        hub.release["manifest"]["artifacts"] = []
        fresh = self.client()
        fresh.prepare = client.prepare
        fresh._input_file_present = Mock(return_value=True)
        with self.assertRaisesRegex(ValueError, "not declared"):
            fresh.prepare_hub(self.run_config(), hub=hub)
        fresh._input_file_present.assert_not_called()

    def test_attachment_upload_reuses_selected_release_and_deduplicates(self):
        hub = FakeHub(total=1)
        content = b"public task material"
        digest = hashlib.sha256(content).hexdigest()
        reference = {"uri": "task.txt", "digest": "sha256:" + digest,
                     "size_bytes": len(content), "media_type": "text/plain"}
        hub.release["manifest"]["artifacts"] = [reference]
        with tempfile.TemporaryDirectory() as temporary:
            hub.cache = Path(temporary)
            (hub.cache / digest).write_bytes(content)
            hub.cached_data_file = lambda manifest, ref: HubClient.cached_data_file(hub, manifest, ref)
            client = self.client()
            client.prepare = lambda *args, **kwargs: {"episodes": [
                {"task": {"input": {"document": reference}},
                 "private_data": {"document": reference}}]}
            uploads = []
            client.upload_file = lambda path, **kwargs: uploads.append((path.read_bytes(), kwargs))
            client.prepare_hub(self.run_config(), hub=hub)
            self.assertEqual(uploads, [(content, {"reference": reference})])

    def test_attachment_not_in_selected_release_is_rejected_before_upload(self):
        hub = FakeHub(total=1)
        reference = {"uri": "undeclared.txt", "digest": "sha256:" + "a" * 64,
                     "size_bytes": 1, "media_type": "text/plain"}
        hub.cached_data_file = lambda manifest, ref: HubClient.cached_data_file(hub, manifest, ref)
        client = self.client()
        client.prepare = lambda *args, **kwargs: {"episodes": [
            {"task": {"input": {"document": reference}}}]}
        client.upload_file = Mock()
        with self.assertRaisesRegex(ValueError, "not declared"):
            client.prepare_hub(self.run_config(), hub=hub)
        client.upload_file.assert_not_called()

    def client(self):
        client = UEnvClient("http://localhost:1", index={})
        self.addCleanup(client.close)
        client._prepare_run = lambda value: deepcopy(value)
        client._input_file_present = lambda reference: False

        def prepare(run, samples, **options):
            return {
                "run_spec": deepcopy(run),
                "episodes": [],
                "selected_samples": deepcopy(samples),
            }

        client.prepare = prepare
        return client

    def run_config(self, **dataset_fields):
        return {
            "dataset": {**DATASET, **dataset_fields},
            "scoring": {"enabled": False},
        }

    def test_full_dataset_is_read_across_internal_pages_without_mutating_run(self):
        hub = FakeHub(total=2001)
        client = self.client()
        run = self.run_config()
        original = deepcopy(run)

        prepared = client.prepare_hub(run, hub=hub)

        self.assertEqual(run, original)
        self.assertEqual(len(prepared["selected_samples"]), 2001)
        self.assertEqual(
            [(call["offset"], call["limit"]) for call in hub.calls],
            [(0, 1000), (1000, 1000), (2000, 1000)],
        )
        self.assertNotIn("dataset", prepared["run_spec"])
        self.assertEqual(
            prepared["run_spec"]["dataset_package"],
            hub.release["manifest"]["dataset_package"],
        )

    def test_selected_ids_are_chunked_and_keep_user_order(self):
        selected = [f"sample-{index}" for index in range(2001, 0, -1)]
        hub = FakeHub()
        prepared = self.client().prepare_hub(
            self.run_config(sample_ids=selected), hub=hub
        )

        self.assertEqual(
            [row["sample_id"] for row in prepared["selected_samples"]], selected
        )
        self.assertEqual([call["limit"] for call in hub.calls], [1000, 1000, 1])

    def test_legacy_python_selection_keeps_the_bounded_default(self):
        hub = FakeHub(total=2001)
        prepared = self.client().prepare_hub(
            {"scoring": {"enabled": False}}, hub=hub, dataset=DATASET
        )

        self.assertEqual(len(prepared["selected_samples"]), 1000)
        self.assertEqual(hub.calls, [{"sample_ids": None, "offset": None, "limit": 1000}])

    def test_invalid_legacy_limits_are_not_silently_rewritten(self):
        for limit in (None, 0):
            with self.subTest(limit=limit):
                hub = FakeHub(total=1)
                hub.samples = Mock(side_effect=ValueError("invalid limit"))
                with self.assertRaisesRegex(ValueError, "invalid limit"):
                    self.client().prepare_hub(
                        {"scoring": {"enabled": False}},
                        hub=hub,
                        dataset=DATASET,
                        limit=limit,
                    )
                self.assertEqual(hub.samples.call_args.kwargs["limit"], limit)

    def test_inline_selection_rejects_pagination_invalid_ids_and_legacy_conflicts(self):
        client, hub = self.client(), FakeHub()
        for fields in ({"offset": 0}, {"limit": 1}, {"sample_ids": []}, {"sample_ids": [{}]}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                client.prepare_hub(self.run_config(**fields), hub=hub)
        with self.assertRaisesRegex(ValueError, "legacy Hub selection"):
            client.prepare_hub(self.run_config(), hub=hub, dataset=DATASET)
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            client.prepare_hub(
                {"scoring": {"enabled": False}},
                hub=hub,
                dataset=DATASET,
                sample_ids=[],
            )

    def test_malformed_run_keeps_the_prepare_run_error_contract(self):
        for run in ([], "invalid"):
            with self.subTest(run=run), self.assertRaisesRegex(
                ValueError, "Run configuration must be an object"
            ):
                self.client().prepare_hub(run, hub=FakeHub())

    def test_legacy_dataset_package_mismatch_is_not_overwritten(self):
        run = self.run_config()
        run["dataset_package"] = {"id": "datasets/other", "version": "1"}
        with self.assertRaisesRegex(ValueError, "DATASET_PACKAGE_MISMATCH"):
            self.client().prepare_hub(run, hub=FakeHub())

    def test_invalid_legacy_dataset_package_is_a_configuration_error(self):
        run = self.run_config()
        run["dataset_package"] = []
        with self.assertRaisesRegex(ValueError, "dataset_package must be an object"):
            self.client().prepare_hub(run, hub=FakeHub())

    def test_standardized_samples_do_not_guess_a_package_from_inline_dataset(self):
        from uenv.bridge.cli import main

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run = directory / "run.yaml"
            samples = directory / "samples.jsonl"
            run.write_text(json.dumps(self.run_config()))
            samples.write_text("{}\n")
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit):
                main(
                    [
                        "--direct",
                        "--endpoint",
                        "http://localhost:1",
                        "--hub-endpoint",
                        "http://localhost:2",
                        "--run",
                        str(run),
                        "--samples",
                        str(samples),
                    ]
                )
            self.assertIn("cannot be combined with --samples", error.getvalue())

    def test_legacy_raw_dataset_file_emits_deprecation_warning(self):
        from uenv.bridge.cli import main

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run, samples, dataset = (
                directory / "run.yaml",
                directory / "samples.jsonl",
                directory / "dataset.yaml",
            )
            run.write_text("{}")
            samples.write_text("{}\n")
            dataset.write_text(json.dumps(DATASET))
            client = Mock()
            client.prepare_raw.return_value = {
                "run_spec": {"run_id": "legacy"},
                "episodes": [],
            }
            client.submit_prepared.return_value = {"accepted": True}
            manager = Mock()
            manager.__enter__ = Mock(return_value=client)
            manager.__exit__ = Mock(return_value=False)
            error = io.StringIO()
            with (
                patch("uenv.bridge.cli.UEnvClient", return_value=manager),
                patch.dict("os.environ", {}),
                redirect_stderr(error),
            ):
                main(
                    [
                        "--direct",
                        "--endpoint",
                        "http://localhost:1",
                        "--hub-endpoint",
                        "http://localhost:2",
                        "--run",
                        str(run),
                        "--samples",
                        str(samples),
                        "--hub-endpoint",
                        "http://localhost:2",
                        "--raw-package",
                        str(directory),
                        "--dataset",
                        str(dataset),
                    ]
                )
            self.assertIn("--dataset is deprecated", error.getvalue())

    def test_legacy_hub_selection_file_still_uses_the_bridge_path(self):
        from uenv.bridge.cli import main

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            run = directory / "run.yaml"
            selection = directory / "selection.yaml"
            run_value = {
                "dataset_package": {"id": "datasets/gsm8k", "version": "1.0.1"},
                "scoring": {"enabled": False},
            }
            selection_value = {"dataset": DATASET, "offset": 7, "limit": 3}
            run.write_text(json.dumps(run_value))
            selection.write_text(json.dumps(selection_value))
            client = Mock()
            client.prepare_hub.return_value = {
                "run_spec": {"run_id": "legacy-hub"},
                "episodes": [],
            }
            client.submit_prepared.return_value = {"accepted": True}
            manager = Mock()
            manager.__enter__ = Mock(return_value=client)
            manager.__exit__ = Mock(return_value=False)
            hub = Mock()
            error = io.StringIO()
            with (
                patch("uenv.bridge.cli.UEnvClient", return_value=manager),
                patch.dict("os.environ", {}),
                patch("uenv.sdk.hub.HubClient", return_value=hub),
                redirect_stderr(error),
            ):
                main(
                    [
                        "--direct",
                        "--endpoint",
                        "http://localhost:1",
                        "--hub-endpoint",
                        "http://localhost:2",
                        "--run",
                        str(run),
                        "--hub-selection",
                        str(selection),
                        "--hub-endpoint",
                        "http://localhost:2",
                    ]
                )
            self.assertIn("--hub-selection is deprecated", error.getvalue())
            client.prepare_hub.assert_called_once_with(
                run_value,
                hub=hub,
                **selection_value,
            )

    def test_raw_preparation_derives_package_and_rejects_old_mismatch(self):
        client = self.client()
        package = {
            "declaration": {"id": "datasets/gsm8k", "version": "1.0.1"},
            "adapter": object(),
        }
        run = self.run_config()
        original = deepcopy(run)
        with (
            patch("uenv.bridge.client.load_package", return_value=package),
            patch("uenv.bridge.client.normalize_rows", return_value=[{"normalized": True}]) as normalize,
        ):
            prepared = client.prepare_raw(run, [{}], package_directory="package")
            self.assertEqual(run, original)
            self.assertEqual(normalize.call_args.args[1], DATASET)
            self.assertEqual(
                prepared["run_spec"]["dataset_package"],
                {"id": "datasets/gsm8k", "version": "1.0.1"},
            )
            mismatch = self.run_config()
            mismatch["dataset_package"] = {
                "id": "datasets/gsm8k",
                "version": "old",
            }
            with self.assertRaisesRegex(ValueError, "DATASET_PACKAGE_MISMATCH"):
                client.prepare_raw(mismatch, [{}], package_directory="package")


if __name__ == "__main__":
    unittest.main()
