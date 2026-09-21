"""Published package bytes remain the authority after installation."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from uenv.sdk.component_registry import identity, install_components, installed_components
from uenv.sdk.data_publication import build_dataset_release
from uenv.sdk.package_release import build_release

ROOT = Path(__file__).resolve().parents[1]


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

    def test_wrong_version_digest_and_role_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            install_components(self.selection, rootfs)
            for change in ({"version":"99.0.0"}, {"digest":"sha256:" + "0" * 64}):
                selected = deepcopy(self.selection)
                selected["agents"][0].update(change)
                with self.assertRaisesRegex(ValueError, "Expected one installed"):
                    installed_components(selected, rootfs, {})
            with self.assertRaisesRegex(ValueError, "PACKAGE_ROLE_MISMATCH"):
                installed_components({"agents":[self.tool]}, rootfs, {})

    def test_missing_or_corrupt_package_fails_before_registration(self):
        with tempfile.TemporaryDirectory() as temporary:
            rootfs = Path(temporary)
            with self.assertRaisesRegex(ValueError, "Expected one installed"):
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
