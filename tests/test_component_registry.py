"""Published package bytes remain the authority after installation."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from uenv.sdk.component_registry import builtin_backends, identity, install_components, installed_components
from uenv.sdk.data_publication import build_dataset_release
from uenv.sdk.package_release import build_release

ROOT = Path(__file__).resolve().parents[1]


class BuiltinBackendTests(unittest.TestCase):
    def test_bundled_contract_is_shared_and_selection_is_explicit(self):
        import hashlib
        from importlib.resources import files
        from uenv.sdk.schema_registry import SchemaRegistry, canonical_bytes
        source = json.loads((ROOT / "contracts/backends.json").read_text())
        self.assertEqual(source, json.loads(files("uenv.sdk").joinpath("resources/backends.json").read_text()))
        all_backends = builtin_backends()["components"]
        registry = SchemaRegistry.bundled()
        for definition, actual in zip(source, all_backends, strict=True):
            registry.validate("ResolvedComponent", actual["component"])
            self.assertEqual(actual["component"]["digest"], "sha256:" + hashlib.sha256(canonical_bytes(definition)).hexdigest())
        selected = builtin_backends(["podman", "process"])["components"]
        self.assertEqual(selected, [all_backends[2], all_backends[0]])
        selected[0]["component"]["version"] = "broken"
        self.assertEqual(builtin_backends(["podman"])["components"][0], all_backends[2])
        self.assertEqual(builtin_backends([])["components"], [])
        for invalid in (["missing"], ["process", "process"], "process", [None]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "INVALID_BACKEND_SELECTION"):
                builtin_backends(invalid)

    def test_metadata_request_needs_no_worker_executable(self):
        import io
        from unittest.mock import patch
        from uenv.sdk import component_registry
        class Publications:
            def package(self, selected):
                return {}
        request = {"operation": "hub", "hub": {}, "datasets": [],
                   "run": {"agent": {"implementation": {"id": "test-agent"}}}}
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(request))), patch("sys.stdout", output), \
                patch.object(component_registry, "hub_publications", return_value=Publications()), \
                patch("subprocess.Popen", side_effect=AssertionError("metadata must not execute a Worker")):
            component_registry.main()
        self.assertEqual(json.loads(output.getvalue())["components"], builtin_backends()["components"])


class ComponentRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.agent = build_release(ROOT / "packages/agents/plain_agent", cls.root / "agent")
        cls.tool = build_release(ROOT / "packages/tools/arithmetic", cls.root / "tool")
        rows = cls.root / "rows.jsonl"
        rows.write_text('{"id":"one","question":"2+3?","answer":"#### 5"}\n')
        cls.dataset = {"id":"registry-test", "revision":"v1", "split":"test", "subset":""}
        cls.release = build_dataset_release(ROOT / "packages/datasets/gsm8k", cls.dataset, rows, cls.root / "dataset")
        cls.selection = {
            "agents": [{**cls.agent, "source": str(cls.root / "agent")}],
            "tools": [{**cls.tool, "source": str(cls.root / "tool")}],
            "datasets": [{**cls.dataset, "source": str(cls.root / "dataset"), "process_profiles": ["tutorial"]}],
        }

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_install_reload_and_roles_without_aggregate_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components(self.selection, rootfs)
            loaded = installed_components(self.selection, rootfs, {})
            self.assertEqual(len(loaded["packages"]), 3)
            self.assertEqual(loaded["metadata"]["datasets"], [self.release])
            self.assertEqual(loaded["packages"][-1]["native_profiles"], ["tutorial"])
            self.assertEqual(loaded["packages"][0]["directory"], "/packages/" + self.agent["digest"].split(":")[1])
            self.assertFalse(list(rootfs.rglob("catalog.json")))
            self.assertFalse(list(rootfs.rglob("locations.json")))
            # Cached packages do not silently enable themselves.
            self.assertEqual(installed_components({}, rootfs, {})["packages"], [])

    def test_two_splits_install_one_package_and_union_profiles(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            train = {**self.dataset, "split": "train"}
            release = build_dataset_release(ROOT / "packages/datasets/gsm8k", train,
                self.root / "rows.jsonl", root / "train", implementation_release=self.root / "dataset/release")
            selection = {"datasets": [self.selection["datasets"][0],
                {**train, "source": str(root / "train"), "process_profiles": ["other"]}]}
            install_components(selection, root / "rootfs")
            loaded = installed_components(selection, root / "rootfs", {})
            self.assertEqual(len(loaded["packages"]), 1)
            self.assertEqual(len(loaded["metadata"]["datasets"]), 2)
            self.assertEqual(set(loaded["packages"][0]["native_profiles"]), {"tutorial", "other"})
            self.assertEqual(release["manifest"]["dataset_package"], self.release["manifest"]["dataset_package"])

    def test_public_run_uses_bundled_backend_schema_and_rejects_wrong_identity(self):
        import yaml
        from jsonschema import ValidationError
        from uenv.sdk.package_release import merge_catalogs, package_catalog
        from uenv.sdk.run_config import prepare_run
        package = self.release["manifest"]["dataset_package"]
        metadata = merge_catalogs(package_catalog(self.root / "agent", self.agent),
                                 package_catalog(self.root / "dataset/release", package))
        run = yaml.safe_load((ROOT / "tests/fixtures/deployment/run.yaml").read_text())
        run.pop("dataset")
        run["dataset_package"] = package
        run["agent"]["implementation"] = self.agent
        resolved = prepare_run(run, metadata)
        self.assertEqual(resolved["backend"]["config"]["schema_ref"],
                         builtin_backends(["process"])["components"][0]["role_config_schemas"]["backend"])
        for change in ({"version": "99.0.0"}, {"digest": "sha256:" + "0" * 64}):
            bad = deepcopy(run)
            bad["backend"]["implementation"].update(change)
            with self.assertRaisesRegex(ValueError, "Expected one installed backend"):
                prepare_run(bad, metadata)
        bad = deepcopy(run)
        bad["backend"]["config"]["unknown_option"] = True
        with self.assertRaises(ValidationError):
            prepare_run(bad, metadata)

    def test_wrong_version_digest_and_role_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components(self.selection, rootfs)
            for change in ({"version":"99.0.0"}, {"digest":"sha256:" + "0" * 64}):
                selected = deepcopy(self.selection)
                selected["agents"][0].update(change)
                with self.assertRaisesRegex(ValueError, "Expected one installed|PACKAGE_MANIFEST_MISSING_OR_CHANGED"):
                    installed_components(selected, rootfs, {})
            with self.assertRaisesRegex(ValueError, "PACKAGE_ROLE_MISMATCH"):
                installed_components({"agents":[self.tool]}, rootfs, {})

    def test_missing_or_corrupt_package_fails_before_registration(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            with self.assertRaisesRegex(ValueError, "Expected one installed|PACKAGE_MANIFEST_MISSING_OR_CHANGED"):
                installed_components(self.selection, rootfs, {})
            install_components(self.selection, rootfs)
            directory = rootfs / "packages" / self.agent["digest"].split(":")[1]
            wheel = next(directory.rglob("*.whl"))
            wheel.chmod(0o600)
            wheel.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                installed_components(self.selection, rootfs, {})

    def test_installation_refuses_source_identity_mismatch(self):
        selected = deepcopy(self.selection)
        selected["agents"][0]["version"] = "99.0.0"
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "PACKAGE_IDENTITY_MISMATCH"):
                install_components(selected, Path(temporary))

    def test_dataset_execution_index_cannot_be_changed(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components(self.selection, rootfs)
            path = next((rootfs / "datasets").rglob("dataset-release.json"))
            value = json.loads(path.read_text())
            value["execution_index"]["samples"][0]["task_digest"] = "sha256:" + "0" * 64
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                installed_components(self.selection, rootfs, {})

    def test_only_tool_exports_are_translated_to_package_owners(self):
        from uenv.sdk.component_registry import run_catalog
        requested = []
        class Source:
            def package(self, selected):
                requested.append(selected["id"])
                return {}
        run_catalog(Source(), {"agent":{"implementation":{"id":"agents/tools/helper", "version":"1.0.0"}},
            "tools":[{"implementation":{"id":"team/tools/package/tools/add", "version":"1.0.0"}}]}, [], {})
        self.assertEqual(requested, ["agents/tools/helper", "team/tools/package"])

    def test_startup_prepares_sources_and_reuses_cache_without_hub(self):
        from unittest.mock import patch
        from uenv.sdk.component_registry import prepare_components
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            result = prepare_components(self.selection, rootfs, {})
            self.assertEqual(len(result["packages"]), 3)
            with patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("unnecessary network")):
                cached = prepare_components(self.selection, rootfs, {}, {"endpoint":"https://unused"})
            self.assertEqual(cached, result)

    def test_startup_downloads_only_missing_declared_packages(self):
        from unittest.mock import patch, Mock
        from uenv.sdk.component_registry import prepare_components
        from uenv.sdk.package_release import install_release
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components({"agents":self.selection["agents"]}, rootfs)
            client = Mock()
            client.install_package.side_effect = lambda selected, cache: install_release(self.root / "tool", cache, selected)
            selected = {"agents":[self.agent], "tools":[self.tool]}
            with patch("uenv.sdk.hub.HubClient", return_value=client):
                loaded = prepare_components(selected, rootfs, {}, {"endpoint":"https://hub"})
            client.install_package.assert_called_once()
            self.assertEqual(client.install_package.call_args.args[0], self.tool)
            self.assertEqual(len(loaded["packages"]), 2)
            self.assertEqual(len(prepare_components({"agents":[self.agent]}, rootfs, {})["packages"]), 1)
            self.assertTrue((rootfs / "packages" / self.tool["digest"].split(":")[1]).is_dir())

    def test_startup_does_not_download_over_corrupt_cached_content(self):
        from unittest.mock import patch
        from uenv.sdk.component_registry import prepare_components
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components(self.selection, rootfs)
            wheel = next((rootfs / "packages" / self.agent["digest"].split(":")[1]).rglob("*.whl"))
            wheel.chmod(0o600); wheel.write_bytes(b"corrupt")
            with patch("uenv.sdk.hub.HubClient", side_effect=AssertionError("corruption must fail")):
                with self.assertRaises(ValueError):
                    prepare_components(self.selection, rootfs, {}, {"endpoint":"https://hub"})

    def test_hub_download_preserves_symlink_parent_path(self):
        from unittest.mock import patch
        import shutil
        from uenv.sdk.component_registry import prepare_components
        from uenv.sdk.hub import HubClient
        from uenv.sdk.package_release import _relative
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            generation = home / "generations/current"
            (generation / "config").mkdir(parents=True)
            (generation / "rootfs").mkdir()
            (home / "config").symlink_to(generation / "config", target_is_directory=True)
            manifest = json.loads((self.root / "tool/manifest.json").read_text())
            def download(client, query, destination):
                shutil.copyfile(self.root / "tool" / _relative(query["artifact"]["uri"]), destination)
            with patch.object(HubClient, "package", return_value=(manifest, self.tool)), \
                 patch.object(HubClient, "_download", download):
                HubClient("https://hub").install_package(self.tool, home / "config/../rootfs/packages")
            # Component installation also writes the dataset publication atomically.
            result = prepare_components(self.selection, home / "config/../rootfs", {})
            self.assertEqual(result["metadata"]["datasets"], [self.release])
            self.assertFalse((home / "rootfs").exists())
            self.assertTrue((generation / "rootfs/packages" / self.tool["digest"].split(":")[1]).is_dir())

    def test_startup_relative_source_uses_installation_root(self):
        from uenv.sdk.component_registry import prepare_components
        with tempfile.TemporaryDirectory() as temporary:
            selected = {"agents":[{**self.agent,"source":"agent"}]}
            result = prepare_components(selected, Path(temporary), {}, installation_root=self.root)
            self.assertEqual(len(result["packages"]), 1)
