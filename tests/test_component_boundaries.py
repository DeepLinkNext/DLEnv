"""Keep ownership boundaries enforceable as the code grows."""

import ast
import unittest
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]


class ComponentBoundaries(unittest.TestCase):
    def test_rust_dependencies_follow_execution_ownership(self):
        forbidden = {
            "uenv-server": {"uenv-runtime", "uenv-worker"},
            "uenv-runtime": {"uenv-server", "uenv-worker", "uenv-hub"},
            "uenv-common": {"uenv-runtime", "uenv-server", "uenv-worker", "uenv-hub"},
            "uenv-contracts": {
                "uenv-common",
                "uenv-runtime",
                "uenv-server",
                "uenv-worker",
                "uenv-hub",
            },
        }
        for name, denied in forbidden.items():
            with self.subTest(crate=name):
                manifest = tomllib.loads(
                    (ROOT / "crates" / name / "Cargo.toml").read_text()
                )
                # Cross-service integration tests may link multiple service crates.
                sections = [manifest, *manifest.get("target", {}).values()]
                for section in sections:
                    self.assertFalse(denied & section.get("dependencies", {}).keys())
                    self.assertFalse(
                        denied & section.get("build-dependencies", {}).keys()
                    )
                for path in (ROOT / "crates" / name / "src").rglob("*.rs"):
                    text = path.read_text()
                    for dependency in denied:
                        self.assertNotIn(
                            dependency.replace("-", "_") + "::", text, str(path)
                        )

    def test_server_has_no_task_image_execution_or_resolution(self):
        server = ROOT / "crates/uenv-server/src"
        self.assertFalse((server / "infrastructure/image_resolver.rs").exists())
        for path in server.rglob("*.rs"):
            production = path.read_text().split("#[cfg(test)]", 1)[0]
            for forbidden in ('image_resolver', 'ready_images', 'image_source',
                              'uenv_common::process', '["image"]', 'RuntimeKind::'):
                self.assertNotIn(forbidden, production, str(path))

    def test_common_excludes_service_lifecycle_and_execution_settings(self):
        common = ROOT / "crates/uenv-common/src"
        for old in ("installation.rs", "worker_cgroup.rs", "process.rs"):
            self.assertFalse((common / old).exists())
        for path in common.rglob("*.rs"):
            if path.name == "test_support.rs":
                continue
            source = path.read_text().split("#[cfg(test)]", 1)[0]
            for name in ("clear_acknowledged_spool", "spool_root", "bind_server",
                         "verify_actual_tools", "native_profiles", "default_runtime",
                         "RuntimeKind", "MemoryFileStore"):
                self.assertNotIn(name, source, str(path))
        launcher = (ROOT / "crates/uenv-server/src/infrastructure/deployment/systemd_host.rs").read_text()
        self.assertIn('"--delegate-cgroup"', launcher)
        self.assertNotIn("worker_cgroup", launcher)
        self.assertNotIn("cgroup.subtree_control", launcher)

    def test_sdk_and_components_do_not_import_worker_or_bridge(self):
        roots = [ROOT / "python/uenv_sdk/src", ROOT / "packages"]
        for root in roots:
            for path in root.rglob("*.py"):
                if "build" in path.parts or "tests" in path.parts:
                    continue
                for node in ast.walk(ast.parse(path.read_text())):
                    modules = (
                        [node.module or ""]
                        if isinstance(node, ast.ImportFrom)
                        else [n.name for n in node.names]
                        if isinstance(node, ast.Import)
                        else []
                    )
                    for module in modules:
                        self.assertFalse(
                            module.startswith(("uenv.worker", "uenv.bridge")), str(path)
                        )

    def test_one_hub_and_no_runtime_hosts_in_sdk(self):
        manifest = tomllib.loads((ROOT / "Cargo.toml").read_text())
        hubs = [p for p in manifest["workspace"]["members"] if "/uenv-hub" in p]
        self.assertEqual(hubs, ["crates/uenv-hub"])
        sdk = ROOT / "python/uenv_sdk/src/uenv/sdk"
        self.assertFalse(list(sdk.glob("*_host.py")))
        for name in (
            "rpc.py",
            "bootstrap.py",
            "openai_model_provider.py",
            "agents.py",
            "cli.py",
        ):
            self.assertFalse((sdk / name).exists(), name)

    def test_cli_has_one_owner(self):
        sdk = tomllib.loads((ROOT / "python/uenv_sdk/pyproject.toml").read_text())
        bridge = tomllib.loads((ROOT / "python/uenv_bridge/pyproject.toml").read_text())
        self.assertNotIn("scripts", sdk["project"])
        self.assertEqual(
            bridge["project"]["scripts"]["uenv"], "uenv.bridge.commands:main"
        )


if __name__ == "__main__":
    unittest.main()
