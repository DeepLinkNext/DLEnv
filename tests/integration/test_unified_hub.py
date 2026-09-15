"""Real unified Hub process, original authentication, actual wheels and JSONL data."""

from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from uenv.sdk import SchemaRegistry
from uenv.sdk.data_preparation import normalize_rows
from uenv.sdk.hub import HubClient, package_catalog
from uenv.sdk.package_loader import load_package
from uenv.sdk.package_release import build_release
from uenv.sdk.schema_registry import canonical_bytes

ROOT = Path(__file__).resolve().parents[2]
HUB_BINARY = (
    Path(os.environ.get("UENV_SERVICE_BIN_DIR", ROOT / "target/debug"))
    / "uenv-hub"
)


@unittest.skipUnless(
    os.environ.get("UENV_HUB_TEST"), "Requires built isolated Hub binary"
)
class HubIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="uenv-hub-test-")
        cls.directory = Path(cls.temp.name)
        cls.process = None
        try:
            secret = cls.directory / "admin.token"
            secret.write_text(secrets.token_hex(32))
            secret.chmod(0o600)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                cls.port = sock.getsockname()[1]
            cfg = cls.directory / "hub.toml"
            cls.config_path = cfg
            cfg.write_text(f'''[server]
host = "127.0.0.1"
port = {cls.port}
[database]
url = "sqlite://{cls.directory}/hub.db"
[auth]
require_token = true
bootstrap_admin_token_file = "{secret}"
[packages]
artifact_dir = "{cls.directory}/files"
[rate_limit]
enabled = false
''')
            cls.log = (cls.directory / "hub.log").open("w+")
            cls.process = subprocess.Popen(
                [
                    str(HUB_BINARY),
                    "--config",
                    str(cfg),
                ],
                stdout=cls.log,
                stderr=cls.log,
                cwd=cls.directory,
                env={
                    k: v for k, v in os.environ.items() if not k.startswith("UENV_HUB_")
                },
            )
            cls.hub = HubClient(
                f"http://127.0.0.1:{cls.port}", token=secret.read_text(), timeout=30
            )
            deadline = time.monotonic() + 20
            while True:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=1)
                    conn.request("GET", "/healthz")
                    status = conn.getresponse().status
                    conn.close()
                    if status == 200:
                        break
                except OSError:
                    pass
                if cls.process.poll() is not None or time.monotonic() > deadline:
                    cls.log.flush()
                    raise RuntimeError((cls.directory / "hub.log").read_text()[-3000:])
                time.sleep(0.05)
            cls.bundle = cls.directory / "release"
            cls.component = build_release(ROOT / "packages/datasets/gsm8k", cls.bundle)
            cls.hub.publish_package(cls.bundle, cls.component)
            cls.dataset = {
                "id": "datasets/hub-test",
                "revision": "fixed-1",
                "split": "test",
                "subset": "",
            }
            # Reuse the actual package's Adapter and models.
            cls.package = load_package(ROOT / "packages/datasets/gsm8k")
            cls.rows = list(
                normalize_rows(
                    cls.package,
                    cls.dataset,
                    [
                        {"id": "a", "question": "2 + 3?", "answer": "#### 5"},
                        {"id": "b", "question": "3 + 4?", "answer": "#### 7"},
                    ],
                )
            )
            cls.samples_path = cls.directory / "samples.jsonl"
            cls.samples_path.write_bytes(
                b"".join(canonical_bytes(r) + b"\n" for r in cls.rows)
            )
            manifest = json.loads((cls.bundle / "manifest.json").read_bytes())
            cls.schemas = [cls.bundle / r["uri"] for r in manifest["schemas"]]
            cls.data_manifest = cls.hub.publish_data(
                cls.dataset, [cls.samples_path], schemas=cls.schemas
            )
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.process is not None and cls.process.poll() is None:
            cls.process.terminate()
            try:
                cls.process.wait(10)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait()
        if hasattr(cls, "log"):
            cls.log.close()
        cls.temp.cleanup()

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires prepared isolated runtime"
    )
    def test_hub_repository_attachments_use_the_same_worker_scoring_path(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(cancel=False, repository=True, hub=self.hub)

    def test_package_download_integrity_catalog_and_cache_reuse(self):
        installed, identity = self.hub.install_package(
            self.component, self.directory / "cache"
        )
        self.assertEqual(identity, self.component)
        self.assertFalse((installed / "dataset.yaml").exists())
        index = package_catalog(
            installed, identity
        )
        self.assertEqual(index["components"][0]["component"], identity)
        self.assertEqual(index["components"][0]["roles"], ["environment", "scorer"])
        self.assertEqual(
            self.hub.install_package(identity, self.directory / "cache")[0], installed
        )

    def test_worker_startup_installer_downloads_pinned_wheel_and_reuses_verified_cache(self):
        # The same CLI is invoked by RuntimeSettings.prepare_packages for both
        # systemd and Kubernetes Workers. No test-specific package loader.
        with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
            rootfs = Path(temporary)
            digest = self.component["digest"].removeprefix("sha256:")
            locations = [{"component": self.component, "directory": f"/packages/{digest}"}]
            secret = self.directory / "admin.token"

            def start(endpoint):
                return subprocess.run(
                    [sys.executable, "-I", "-m", "uenv.sdk.installation",
                     "--rootfs", str(rootfs), "--hub", endpoint,
                     "--token-file", str(secret)],
                    input=json.dumps(locations), text=True, capture_output=True, timeout=60,
                )

            first = start(f"http://127.0.0.1:{self.port}")
            self.assertEqual(first.returncode, 0, first.stderr)
            directory = rootfs / "packages" / digest
            from uenv.sdk.package_release import verify_release
            manifest, _, wheel, _ = verify_release(directory, self.component)
            self.assertEqual(manifest["version"], self.component["version"])
            self.assertTrue(wheel.is_file())
            # A restart can use the exact same cache with the Hub unreachable.
            cached = start("http://127.0.0.1:1")
            self.assertEqual(cached.returncode, 0, cached.stderr)
            # Existing but corrupted bytes must not count as an installed package.
            wheel.chmod(0o600)
            wheel.write_bytes(wheel.read_bytes() + b"corruption")
            corrupt = start("http://127.0.0.1:1")
            self.assertNotEqual(corrupt.returncode, 0)

    def test_data_selection_order_pagination_and_bridge_preparation(self):
        registry = SchemaRegistry.bundled()
        self.assertEqual(
            self.hub.samples(self.dataset, sample_ids=["b", "a"], registry=registry),
            self.rows[::-1],
        )
        self.assertEqual(
            self.hub.samples(self.dataset, offset=1, limit=1), self.rows[1:]
        )
        import grpc
        from uenv.bridge import UEnvClient

        run = json.loads(
            (
                ROOT / "tests/fixtures/contracts/episodes/gsm8k/batch_request.json"
            ).read_bytes()
        )["run_spec"]
        with UEnvClient(
            registry=registry, channel=grpc.insecure_channel("127.0.0.1:1")
        ) as bridge:
            prepared = bridge.prepare_hub(
                run, hub=self.hub, dataset=self.dataset, sample_ids=["b"]
            )
        self.assertEqual(prepared["episodes"][0]["task"], self.rows[1]["task"])
        self.assertEqual(
            prepared["episodes"][0]["private_data"], self.rows[1]["private_data"]
        )

    def test_immutable_publication_retries_and_conflicts(self):
        self.assertEqual(
            self.hub.publish_package(self.bundle, self.component), self.component
        )
        self.assertEqual(
            self.hub.publish_data(
                self.dataset, [self.samples_path], schemas=self.schemas
            ),
            self.data_manifest,
        )
        changed = deepcopy(self.data_manifest)
        changed["files"] = changed["files"] * 2
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_"):
            self.hub._json("/data/publish", changed)
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        manifest["internet_access"] = not manifest["internet_access"]
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_409"):
            self.hub._json("/packages/publish", manifest)

    def test_restart_keeps_fixed_versions_indices_and_token_permissions(self):
        cls = type(self)
        cls.process.terminate()
        cls.process.wait(10)
        cls.process = subprocess.Popen(
            [
                str(HUB_BINARY),
                "--config",
                str(cls.config_path),
            ],
            stdout=cls.log,
            stderr=cls.log,
            cwd=cls.directory,
            env={k: v for k, v in os.environ.items() if not k.startswith("UENV_HUB_")},
        )
        deadline = time.monotonic() + 15
        while True:
            try:
                self.assertEqual(self.hub.package(self.component)[1], self.component)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(
            self.hub.samples(self.dataset, sample_ids=["b"]), self.rows[1:]
        )
        import sqlite3

        with sqlite3.connect(self.directory / "hub.db") as db:
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != '_sqlx_migrations'"
                )
            }
            self.assertEqual(tables, {
                "api_tokens", "audit_log", "unified_uploads",
                "unified_releases", "unified_samples",
            })
        self.assertFalse((self.directory / "import").exists())

    def test_scoped_tokens_cannot_read_other_namespace_or_publish(self):
        info = self.hub._json(
            "/admin/tokens",
            {
                "name": "reader",
                "owner": "test",
                "role": "reader",
                "namespaces": ["other"],
                "expires_at": None,
            },
        )
        reader = HubClient(f"http://127.0.0.1:{self.port}", token=info["token"])
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_403"):
            reader.samples(self.dataset)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_403"):
            reader.package(self.component)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_403"):
            reader.upload(self.samples_path)

    def test_missing_selection_tampering_and_legacy_route_rejected(self):
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub.samples(self.dataset, sample_ids=["missing"])
        with self.assertRaises(Exception):
            self.hub.samples(self.dataset, sample_ids=["a"], offset=0)
        forged = deepcopy(self.component)
        forged["digest"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.hub.package(forged)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub._json("/swe/verified/instances", {})
        ref = deepcopy(self.data_manifest["files"][0])
        ref["uri"] = "forged"
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_403"):
            self.hub._download(
                {"dataset": self.dataset, "artifact": ref}, self.directory / "forged"
            )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_hub_downloaded_package_and_rows_execute_through_real_server_worker(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(cancel=False, hub=self.hub, hub_dataset=self.dataset)

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_hub_selection_cli_uses_the_same_execution_path(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False, cli=True, hub=self.hub, hub_dataset=self.dataset
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_independent_agent_and_tool_wheels_execute_with_hub_dataset(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False, hub=self.hub, hub_dataset=self.dataset, packaged=True
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT")
        and os.environ.get("UENV_OPENHANDS_TEST"),
        "Requires pinned OpenHands in isolated runtime",
    )
    def test_published_openhands_native_and_independent_tools_share_worker_step(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            openhands=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated Worker runtime"
    )
    def test_worker_downloads_missing_fixed_packages_before_registration(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            auto_sync=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT"), "Requires isolated runtime"
    )
    def test_plain_agent_uses_published_workspace_tool(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            workspace_tools=True,
        )

    @unittest.skipUnless(
        os.environ.get("UENV_SERVICE_TEST_ROOT")
        and os.environ.get("UENV_OPENHANDS_TEST")
        and os.environ.get("UENV_DOCKER_TEST_IMAGE"),
        "Requires isolated OpenHands and dedicated Docker",
    )
    def test_openhands_mcp_uses_same_workspace_tool_in_docker(self):
        from tests.integration.test_unified_services import UnifiedServices

        UnifiedServices().run_case(
            cancel=False,
            hub=self.hub,
            hub_dataset=self.dataset,
            packaged=True,
            workspace_tools=True,
            openhands=True,
            docker=True,
        )

    def test_package_and_data_cli_use_the_same_client_contracts(self):
        import sys

        component_path = self.directory / "component.json"
        component_path.write_bytes(canonical_bytes(self.component))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uenv.bridge.commands",
                "package",
                "fetch",
                "--component",
                str(component_path),
                "--hub",
                self.hub.origin.geturl(),
                "--cache",
                str(self.directory / "cli-cache"),
            ],
            env={**os.environ, "UENV_HUB_TOKEN": self.hub.token},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(json.loads(result.stdout)["component"], self.component)
        selection = self.directory / "selection.json"
        selection.write_bytes(
            canonical_bytes({"dataset": self.dataset, "sample_ids": ["a"], "limit": 1})
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uenv.bridge.commands",
                "data",
                "fetch",
                "--selection",
                str(selection),
                "--hub",
                self.hub.origin.geturl(),
            ],
            env={**os.environ, "UENV_HUB_TOKEN": self.hub.token},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(json.loads(result.stdout), self.rows[0])

    def test_unregistered_package_schema_and_missing_revision_are_rejected(self):
        manifest = json.loads((self.bundle / "manifest.json").read_bytes())
        manifest["version"] = "2.0.0"
        manifest["task_schema"] = "uenv://missing/schema"
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._json("/packages/publish", manifest)
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_404"):
            self.hub.package({"id": manifest["id"], "version": "2.0.0"})
        data = deepcopy(self.data_manifest)
        data["dataset"]["revision"] = ""
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._json("/data/publish", data)

    def test_corrupt_published_file_is_not_returned_as_a_valid_sample(self):
        ref = self.data_manifest["files"][0]
        path = self.directory / "files/unified" / ref["digest"].removeprefix("sha256:")
        original = path.read_bytes()
        try:
            path.write_bytes(b"x" * len(original))
            with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
                self.hub.samples(self.dataset, limit=1)
        finally:
            path.write_bytes(original)

    def test_publication_audit_is_atomic_and_retries_do_not_duplicate_it(self):
        import sqlite3

        with sqlite3.connect(self.directory / "hub.db") as db:
            before = db.execute(
                "SELECT count(*) FROM audit_log WHERE action='PUBLISH'"
            ).fetchone()[0]
        self.hub.publish_package(self.bundle, self.component)
        with sqlite3.connect(self.directory / "hub.db") as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_log WHERE action='PUBLISH'"
                ).fetchone()[0],
                before,
            )
            self.assertGreaterEqual(before, 2)

    def test_upload_digest_mismatch_does_not_publish_bytes(self):
        with self.assertRaisesRegex(ValueError, "HUB_HTTP_422"):
            self.hub._open(
                "PUT",
                "/files/sha256:" + "0" * 64,
                b"wrong",
                {"Content-Type": "application/octet-stream"},
            )
        self.assertFalse((self.directory / "files/unified" / ("0" * 64)).exists())


if __name__ == "__main__":
    unittest.main()
