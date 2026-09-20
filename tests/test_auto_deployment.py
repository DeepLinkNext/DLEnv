"""Behavioral boundaries of release deployment; live systemd acceptance is opt-in."""
import hashlib
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_local as deploy
from uenv.sdk.package_release import merge_catalogs


class CatalogMergeTests(unittest.TestCase):
    def component(self, digest="a"):
        return {"component": {"id": "backends/process", "version": "1.0.0", "digest": "sha256:" + digest*64},
                "roles": ["backend"]}

    def test_identical_identity_reused_without_aliasing(self):
        item = self.component()
        result = merge_catalogs({"components": [item]}, {"components": [item]})
        self.assertEqual(len(result["components"]), 1)
        result["components"][0]["roles"].append("other")
        self.assertEqual(item["roles"], ["backend"])

    def test_same_version_different_bytes_is_conflict(self):
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            merge_catalogs({"components": [self.component()]}, {"components": [self.component("b")]})

    def test_schema_conflict_not_last_writer_wins(self):
        first = {"$id": "uenv://schemas/test/Config", "type": "object"}
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            merge_catalogs({"schemas": [first]}, {"schemas": [{**first, "type": "string"}]})

    def test_unknown_section_not_silently_dropped(self):
        with self.assertRaises(ValueError):
            merge_catalogs({"credentials": []})


@unittest.skipUnless(sys.platform == "linux", "Linux deployment filesystem semantics")
class DeploymentBoundaries(unittest.TestCase):
    def upgrade_fixture(self, root):
        source, home, units = root / "source", root / "home", root / "units"
        source.mkdir(); home.mkdir(); units.mkdir()
        (source / "SHA256SUMS").write_text("new bundle")
        identity = deploy.file_digest(source / "SHA256SUMS")
        settings = {"name": "test", "mode": "worker", "hub_endpoint": "https://hub.invalid", "ports": {}}
        extra = hashlib.sha256(json.dumps({"additions": [], "optional_components": []}, sort_keys=True).encode()).hexdigest()[:12]
        release = home / "releases" / identity[:20]
        generation = home / "generations" / (identity[:20] + "-" + extra)
        old_release, old_generation = home / "releases/old", home / "generations/old"
        for directory in (release, old_release):
            directory.mkdir(parents=True)
            (directory / "deployment.json").write_text(json.dumps({"data_schema": 1, "compatible_data_schemas": [1]}))
        (release / "INSTALLATION_COMPLETE").touch()
        (release / ".INSTALL_SOURCE").write_text(identity)
        for directory in (generation, old_generation):
            (directory / "config").mkdir(parents=True)
            (directory / "config/worker.json").write_text("{}")
            (directory / "rootfs").mkdir()
            (directory / "components.json").write_text("[]")
        deploy.switch_link(home / "current", old_release)
        deploy.switch_link(home / "configuration", old_generation / "config")
        unit = "uenv-test-worker.service"
        (units / unit).write_text("old service")
        state = {"settings": settings, "active": {"release": str(old_release), "generation": str(old_generation), "settings": deepcopy(settings)},
                 "current_step": "complete", "units": {"worker": unit}, "unit_hashes": {unit: deploy.file_digest(units / unit)}, "completed": {}}
        deploy.write_json(home / "deployment-state.json", state)
        return source, home, units, settings, state, release

    def test_rejected_install_never_mutates_state_or_installs_on_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, home, units, settings, state, release = self.upgrade_fixture(Path(temporary))
            before = deepcopy(state)
            journal = (home / "deployment-state.json").read_bytes()
            with patch.object(deploy, "install_program") as install, patch.object(deploy, "run") as run:
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "explicit upgrade"):
                        deploy.deploy(source, home, settings, state, "install")
                    self.assertEqual(state, before)
                    self.assertEqual((home / "deployment-state.json").read_bytes(), journal)
                # A failed earlier attempt's step must not authorize a different version either.
                state["current_step"] = "programs"
                with self.assertRaisesRegex(ValueError, "explicit upgrade"):
                    deploy.deploy(source, home, settings, state, "install")
            install.assert_not_called(); run.assert_not_called()

    def test_maintenance_failures_restore_old_units_links_and_services(self):
        for failure in ("drain", "backup", "unit", "current", "configuration", "services", "registration", "disk-full", "external-edit"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                source, home, units, settings, state, release = self.upgrade_fixture(Path(temporary))
                old = deepcopy(state)
                state["previous"] = {"release": "older retained release"}
                old["previous"] = deepcopy(state["previous"])
                stopped, restarted = [], []
                original_atomic, original_switch, original_write = deploy.atomic, deploy.switch_link, deploy.write_json
                fired = []
                def fail():
                    if not fired:
                        fired.append(True)
                        raise OSError("injected maintenance failure")
                def stop(*args):
                    stopped.append(True)
                    if failure == "drain": fail()
                def backup(*args):
                    if failure in {"backup", "disk-full"}: fail()
                    return "test-backup"
                def atomic(path, payload, mode=0o600):
                    original_atomic(path, payload, mode)
                    if Path(path).parent == units and payload == "new service" and failure == "unit": fail()
                def switch(path, target):
                    original_switch(path, target)
                    if Path(path).name == failure and str(target) not in (old["active"]["release"], old["active"]["generation"] + "/config"): fail()
                def write(path, value, mode=0o600):
                    if failure == "disk-full" and fired:
                        raise OSError("disk remains full")
                    original_write(path, value, mode)
                def start(current):
                    if current["active"]["release"] == str(release):
                        if failure == "services": fail()
                    else:
                        self.assertEqual((units / "uenv-test-worker.service").read_text(), "old service")
                        self.assertEqual((home / "current").resolve(), Path(old["active"]["release"]))
                        self.assertEqual((home / "configuration").resolve(), Path(old["active"]["generation"]) / "config")
                        self.assertEqual(current["unit_hashes"], old["unit_hashes"])
                        restarted.append(True)
                def check(*args):
                    if failure == "registration": fail()
                    return {}
                def render(*args):
                    if failure == "external-edit":
                        (units / "uenv-test-worker.service").write_text("administrator edit")
                    return {"uenv-test-worker.service": "new service"}
                for name, replacement in {"UNIT_DIRECTORY": units, "quiesce": stop, "backup_state": backup,
                        "atomic": atomic, "switch_link": switch, "write_json": write, "start_services": start,
                        "check_services": check, "wait_for": lambda function: function(), "run": lambda *a, **k: None,
                        "content": lambda *a, **k: {}, "render_units": render}.items():
                    stack.enter_context(patch.object(deploy, name, replacement))
                if failure == "external-edit":
                    with self.assertRaisesRegex(ValueError, "modified during maintenance"):
                        deploy.deploy(source, home, settings, state, "upgrade")
                    self.assertEqual((units / "uenv-test-worker.service").read_text(), "administrator edit")
                    self.assertEqual(restarted, [])
                    continue
                with self.assertRaisesRegex(OSError, "maintenance failure|disk remains full"):
                    deploy.deploy(source, home, settings, state, "upgrade")
                self.assertTrue(stopped)
                self.assertEqual(restarted, [True])
                self.assertEqual(state["active"], old["active"])
                self.assertEqual(state["previous"], old["previous"])

    def test_credentials_reused_and_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "token"
            first = deploy.secret(path)
            self.assertEqual(first, deploy.secret(path))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "0600"):
                deploy.secret(path)
            self.assertEqual(path.read_text().strip(), first)

    def test_symlinks_cannot_redirect_writes_or_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "keep"
            target.write_text("original")
            link = root / "link"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                deploy.atomic(link, "replace")
            with self.assertRaises(ValueError):
                deploy.secret(link)
            self.assertEqual(target.read_text(), "original")

    def test_plan_does_not_create_prefix_or_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / "bundle"
            bundle.mkdir()
            prefix = root / "installation"
            with patch.object(deploy, "preflight") as preflight, patch.object(deploy, "run") as run:
                deploy.main(["--mode", "local", "--bundle", str(bundle), "--prefix", str(prefix), "--plan"])
            preflight.assert_called_once()
            run.assert_not_called()
            self.assertFalse(prefix.exists())

    def test_legacy_entrypoint_stays_program_only(self):
        with patch.object(deploy, "install_program") as install:
            deploy.main(["--bundle", "/tmp/archive", "--prefix", "/tmp/programs"])
        install.assert_called_once_with(["--bundle", "/tmp/archive", "--prefix", "/tmp/programs"])

    def test_unknown_nonempty_prefix_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "keep").write_text("data")
            with self.assertRaisesRegex(ValueError, "nonempty"):
                deploy.main(["--mode", "local", "--prefix", str(root), "--yes"])
            self.assertEqual((root / "keep").read_text(), "data")

    def test_replacing_real_current_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            current = root / "current"
            current.mkdir()
            with self.assertRaises(ValueError):
                deploy.switch_link(current, root / "elsewhere")
            self.assertTrue(current.is_dir())

    def test_service_unit_modification_blocks_maintenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "uenv-test.service"
            path.write_text("owned")
            state = {"unit_hashes": {path.name: hashlib.sha256(b"owned").hexdigest()}}
            with patch.object(deploy, "UNIT_DIRECTORY", root), patch.object(deploy, "check_unit_origin"):
                deploy.check_units(state)
                path.write_text("user changed")
                with self.assertRaises(ValueError):
                    deploy.check_units(state)
            self.assertEqual(path.read_text(), "user changed")

    def test_worker_only_has_no_server_or_hub_unit(self):
        self.assertEqual(deploy.unit_names("second", True, True), {"worker": "uenv-second-worker.service"})

    def test_changed_addon_cannot_reuse_a_live_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            publication = root / "manifest.json"
            publication.write_text("original publication")
            settings = {"additions": [str(root)]}
            deploy.check_additions(settings)
            deploy.check_additions(settings)
            publication.write_text("changed publication")
            with self.assertRaisesRegex(ValueError, "publication changed"):
                deploy.check_additions(settings)

    def test_worker_join_preserves_binary_dispatch_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            key = root / "dispatch.key"
            key.write_bytes(b"\x00" * 31 + b" ")
            token = root / "token"
            token.write_text("a" * 32)
            join = {"worker_id": "worker-1", "server_endpoint": "http://127.0.0.1:19281",
                "endpoint": "http://127.0.0.1:19282", "listen": "127.0.0.1:19282", "tls": None,
                "token_file": str(token), "dispatch_key_file": str(key)}
            settings = {"join": join, "hub_token_file": str(token)}
            assembled = {"catalog": {}, "locations": [], "components": []}
            with patch.object(deploy, "content", return_value=assembled), patch.object(deploy, "worker_configuration", return_value={}):
                deploy.build_join_configuration(root / "owned", root / "release", root / "owned/generation", settings)
            self.assertEqual((root / "owned/credentials/worker/dispatch.key").read_bytes(), key.read_bytes())

    def test_modified_configuration_blocks_maintenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "worker.json"
            config.write_text("original")
            state = {"configuration_hashes": {str(config): deploy.file_digest(config)}}
            config.write_text("user configuration")
            with self.assertRaisesRegex(ValueError, "User-modified"):
                deploy.check_configuration(state)
            self.assertEqual(config.read_text(), "user configuration")

    def test_user_settings_are_preserved_on_regeneration(self):
        from deployment_content import write_user_files
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request = {"directory": str(root), "home": str(root / "owned"),
                "server": "http://127.0.0.1:19100", "hub": "http://127.0.0.1:19120",
                "generated": {name: {"version": 1} for name in ("run", "collect", "train")},
                "catalog": {}, "evaluate": "# script\n"}
            write_user_files(request)
            run = root / "config/run.yaml"
            run.write_text("my model configuration")
            (root / "results/task.json").write_text("result")
            write_user_files(request)
            self.assertEqual(run.read_text(), "my model configuration")
            self.assertEqual((root / "results/task.json").read_text(), "result")
            self.assertEqual(json.loads((root / "config/run.generated.yaml").read_text()), {"version": 1})
            self.assertFalse((root / "config/selection.yaml").exists())

    def test_uninstall_rejects_non_owned_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / "data").mkdir()
            with self.assertRaisesRegex(ValueError, "outside owned"):
                deploy.remove_owned_programs(home, {"owned_releases": [str(home / "data")]})
            self.assertTrue((home / "data").is_dir())

    def test_path_rejects_systemd_and_shell_substitution(self):
        for path in ("/", "/opt", "/opt/uenv%N", "/opt/uenv$HOME", "/opt/../etc", "/opt/uenv new"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                deploy.safe_home(path)


if __name__ == "__main__":
    unittest.main()
