"""Behavioral boundaries of release deployment; live systemd acceptance is opt-in."""
import hashlib
from contextlib import ExitStack, nullcontext
from copy import deepcopy
import json
import yaml
import os
import shutil
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deploy.installer.node as deploy


from deploy.installer import cli as installer_cli
from deploy.installer.topology import load_cluster, effective_configs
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
    def rollback_fixture(self, root, *, worker=True):
        home = root / "installation"
        units = {"worker" if worker else "server": "uenv-test.service"}
        settings = {"name": "test", "mode": "local", "hub_endpoint": "http://localhost:19120",
                    "roles": list(units), "publish_client_command": False}
        generations = []
        for name in ("current", "previous"):
            release, generation = home / "releases" / name, home / "generations" / name
            release.mkdir(parents=True)
            (generation / "config").mkdir(parents=True)
            (generation / "config/worker.yaml").write_text(name)
            deploy.write_json(release / "deployment.json", {"data_schema": 1, "compatible_data_schemas": [1]})
            if worker:
                deploy.write_json(generation / "probe.json", {"backend_isolation": "passed",
                    "role_imports": "passed", "components": [{"id": name}]})
            generations.append({"release": str(release), "generation": str(generation),
                                "settings": deepcopy(settings)})
        state = {"format": 1, "home": str(home), "settings": settings,
                 "active": generations[0], "previous": generations[1], "units": units,
                 "unit_hashes": {}, "current_step": "backup", "worker_prepared": False,
                 "completed": {"stale_failed_upgrade": True}, "failure": "interrupted upgrade"}
        deploy.write_json(home / "deployment-state.json", state)
        deploy.switch_link(home / "current", Path(state["active"]["release"]))
        deploy.switch_link(home / "config", Path(state["active"]["generation"]) / "config")
        return home, state

    def rollback_mocks(self, stack, *, health_error=None):
        stack.enter_context(patch.object(deploy.os, "geteuid", return_value=0))
        stop = stack.enter_context(patch.object(deploy, "quiesce"))
        start = stack.enter_context(patch.object(deploy, "start_services"))
        stack.enter_context(patch.object(deploy, "backup_state", return_value="database-backup"))
        stack.enter_context(patch.object(deploy, "reconcile_local_hub"))
        stack.enter_context(patch.object(deploy, "wait_for", side_effect=lambda check: check()))
        stack.enter_context(patch.object(deploy, "check_services", side_effect=health_error,
                                        return_value={"services": "passed"}))
        return stop, start

    def test_rollback_rebuilds_generation_progress_after_failed_upgrade(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home, before = self.rollback_fixture(Path(temporary))
            self.rollback_mocks(stack)
            installer_cli.main(["--prefix", str(home), "--action", "rollback", "--yes"])
            after = deploy.read(home / "deployment-state.json")
            self.assertEqual(after["active"], before["previous"])
            self.assertEqual(after["previous"], before["active"])
            self.assertEqual((home / "config").resolve(), Path(before["previous"]["generation"]) / "config")
            self.assertEqual(after["configuration_hashes"], deploy.configuration_hashes(Path(after["active"]["generation"])))
            self.assertEqual(after["current_step"], "complete")
            self.assertTrue(after["worker_prepared"])
            self.assertEqual(after["completed"], {"programs": True, "configuration": True,
                "runtime": True, "drain": True, "backup": True})
            self.assertNotIn("failure", after)
            self.assertEqual(deploy.read(home / "report.json")["components"], [{"id": "previous"}])

    def test_rollback_rejects_unprepared_target_before_stopping_services(self):
        for probe in (None, {}, {"components": []}, {"components": [],
                "backend_isolation": "failed", "role_imports": "passed"}):
            with self.subTest(probe=probe), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                home, before = self.rollback_fixture(Path(temporary))
                path = Path(before["previous"]["generation"]) / "probe.json"
                path.unlink()
                if probe is not None:
                    deploy.write_json(path, probe)
                stop, start = self.rollback_mocks(stack)
                with self.assertRaisesRegex(ValueError, "no completed Worker runtime probe"):
                    installer_cli.main(["--prefix", str(home), "--action", "rollback", "--yes"])
                self.assertEqual(deploy.read(home / "deployment-state.json"), before)
                self.assertEqual((home / "current").resolve(), Path(before["active"]["release"]))
                stop.assert_not_called()
                start.assert_not_called()

    def test_failed_rollback_health_never_advertises_completion(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home, before = self.rollback_fixture(Path(temporary))
            self.rollback_mocks(stack, health_error=ValueError("Worker registration failed"))
            with self.assertRaisesRegex(ValueError, "Worker registration failed"):
                installer_cli.main(["--prefix", str(home), "--action", "rollback", "--yes"])
            after = deploy.read(home / "deployment-state.json")
            self.assertEqual(after["current_step"], "rollback")
            self.assertTrue(after["worker_prepared"])
            self.assertEqual(after["active"], before["previous"])
            self.assertFalse((home / "report.json").exists())

    def test_server_only_rollback_does_not_require_worker_probe(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            home, _ = self.rollback_fixture(Path(temporary), worker=False)
            self.rollback_mocks(stack)
            installer_cli.main(["--prefix", str(home), "--action", "rollback", "--yes"])
            after = deploy.read(home / "deployment-state.json")
            self.assertEqual(after["current_step"], "complete")
            self.assertFalse(after["worker_prepared"])
            self.assertNotIn("runtime", after["completed"])

    def test_isolated_client_preserves_foreign_command_on_check_activation_and_removal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            commands = root / "commands"
            commands.mkdir()
            foreign = root / "business-cli"
            foreign.write_text("business")
            (commands / "uenv").symlink_to(foreign)
            home = root / "installation"
            home.mkdir()
            settings = {"client": {"server": "http://localhost:19100", "hub": "http://localhost:19120"},
                        "publish_client_command": False}
            state = {"settings": settings, "units": {}, "current_step": "prepared"}
            with patch.object(deploy, "COMMAND_DIRECTORY", commands), \
                 patch.object(deploy, "installed_client_homes", return_value=[]), \
                 patch.object(deploy, "validate_release"), \
                 patch.object(deploy, "read", return_value={}):
                # Preflight still checks the release; only global command publication is omitted.
                with self.assertRaisesRegex(ValueError, "Unsupported deployment resource"):
                    deploy.preflight(root, home, settings)
                with self.assertRaisesRegex(ValueError, "Existing command retained"):
                    deploy.preflight(root, home, {"client": settings["client"]})
                with patch.object(deploy, "check_units"), patch.object(deploy, "check_configuration"), \
                     patch.object(deploy, "check_services", return_value={"ready": True}):
                    deploy.activate_role(home, state, "complete")
                deploy.remove_client_command(home)
            self.assertEqual(state["current_step"], "complete")
            self.assertEqual((commands / "uenv").readlink(), foreign)
            self.assertEqual(foreign.read_text(), "business")

    def test_isolated_client_is_not_selected_as_global_command_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            units, release = home / "units", home / "release"
            units.mkdir()
            (release / "bin").mkdir(parents=True)
            (release / "venv").mkdir()
            (release / "bin/uenv").write_text("cli")
            (release / "venv/uenv-client.yaml").write_text("connection")
            (home / "current").symlink_to(release)
            unit = units / "uenv-isolated-server.service"
            unit.write_text(f"Environment=UENV_INSTALL_ROOT={home}\n")
            state = {"settings": {"client": {"server": "http://localhost"}, "publish_client_command": False},
                     "active": {"release": str(release)}, "units": {"server": unit.name},
                     "unit_hashes": {unit.name: deploy.file_digest(unit)}}
            with patch.object(deploy, "UNIT_DIRECTORY", units):
                deploy.write_json(home / "deployment-state.json", state)
                self.assertEqual(deploy.installed_client_homes(), [])
                del state["settings"]["publish_client_command"]
                deploy.write_json(home / "deployment-state.json", state)
                self.assertEqual(deploy.installed_client_homes(), [home])

    def test_generated_service_yaml_is_private_and_matches_units(self):
        # Exercise the real interpreter reader and preserve authored YAML bytes.
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            release, generation = home / "release", home / "generations/test"
            release.mkdir()
            (release / "venv").symlink_to(sys.prefix, target_is_directory=True)
            (release / "deploy/installer").mkdir(parents=True)
            shutil.copy2(ROOT / "deploy/installer/content.py", release / "deploy/installer")
            shutil.copytree(ROOT / "deploy/systemd", release / "deploy/systemd")
            shutil.copytree(ROOT / "deploy/config", release / "deploy/config")
            settings = {"name": "yaml", "hub_endpoint": None, "bubblewrap": "/usr/bin/bwrap",
                "ports": {"server": 19100, "worker": 19110, "hub": 19120, "metrics": 19130}}
            original = deploy.content
            def content(release, operation, request):
                return original(release, operation, request)
            identities = {role: (os.getuid(), os.getgid()) for role in ("server", "worker", "hub")}
            with patch.object(deploy, "content", content):
                deploy.build_configuration(home, release, generation, settings, identities)
            values = {}
            for role in identities:
                path = generation / "config" / (role + ".yaml")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertFalse(path.read_text().lstrip().startswith("{"))
                self.assertEqual(path.read_bytes(), (release / "deploy/config" / path.name).read_bytes())
                values[role] = yaml.safe_load(path.read_text())
            credential = home / values["worker"]["runtime"]["model_credentials_file"]
            self.assertEqual(json.loads(credential.read_text()), {})
            self.assertEqual(credential.stat().st_mode & 0o777, 0o600)
            self.assertEqual(credential.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual((credential.stat().st_uid, credential.stat().st_gid), identities["worker"])
            configuration_hashes = deploy.configuration_hashes(generation)
            credential.write_text('{"model": "test-key-after-install"}')
            # Model key changes are not service-configuration changes.
            self.assertEqual(deploy.configuration_hashes(generation), configuration_hashes)
            next_generation = home / "generations/next"
            deploy.build_configuration(home, release, next_generation, settings, identities)
            self.assertEqual(json.loads(credential.read_text()), {"model": "test-key-after-install"})
            self.assertEqual(
                {Path(path).relative_to(next_generation).as_posix(): digest for path, digest in deploy.configuration_hashes(next_generation).items()},
                {Path(path).relative_to(generation).as_posix(): digest for path, digest in configuration_hashes.items()},
            )
            self.assertEqual(values["worker"]["epoch"], 1)
            self.assertEqual(values["worker"]["resource_capacity"]["memory_bytes"], 4 * 2**30)
            self.assertIsNone(values["server"]["tls"])
            self.assertEqual(values["hub"]["server"]["port"], 19120)
            with patch.object(deploy, "control_resources", return_value={"cpu_cores": 1, "memory_bytes": 1073741824, "process_limit": 256}):
                units = deploy.render_units(home, release, generation, settings, identities)
            for role, unit in units.items():
                service = role.removeprefix("uenv-yaml-").removesuffix(".service")
                self.assertIn(str(home / "config" / (service + ".yaml")), unit)

    def test_model_credentials_initialization_is_worker_owned_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            identity = (os.getuid(), os.getgid())
            path = home / "credentials/model-credentials.json"
            worker = {"runtime": {"model_credentials_file": "credentials/model-credentials.json"}}
            deploy.prepare_model_credentials(home, worker, identity)
            self.assertEqual(path.read_bytes(), b"{}\n")
            original = b'{"model-a": "synthetic-a", "model-b": "synthetic-b"}\n'
            path.write_bytes(original)
            path.chmod(0o644)
            deploy.prepare_model_credentials(home, worker, identity)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual((path.stat().st_uid, path.stat().st_gid), identity)

    def test_model_credentials_do_not_take_over_external_or_unspecified_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "installation"
            home.mkdir()
            external = root / "admin-credentials.json"
            external.write_text('{"existing": "synthetic"}')
            external.chmod(0o640)
            before = external.stat()
            identity = (os.getuid(), os.getgid())
            for runtime in ({}, {"model_credentials_file": None}, {"model_credentials_file": str(external)}):
                deploy.prepare_model_credentials(home, {"runtime": runtime}, identity)
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(external.read_text(), '{"existing": "synthetic"}')
            self.assertEqual(external.stat().st_mode, before.st_mode)
            self.assertEqual(external.stat().st_uid, before.st_uid)

    def test_model_credentials_reject_symlinks_and_non_files_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            outside = home / "outside"
            outside.mkdir()
            target = outside / "key.json"
            target.write_text('retained')
            identity = (os.getuid(), os.getgid())
            worker = {"runtime": {"model_credentials_file": "credentials/key.json"}}
            credentials = home / "credentials"
            credentials.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                deploy.prepare_model_credentials(home, worker, identity)
            credentials.unlink()
            credentials.mkdir()
            (credentials / "key.json").symlink_to(target)
            with self.assertRaises(ValueError):
                deploy.prepare_model_credentials(home, worker, identity)
            (credentials / "key.json").unlink()
            (credentials / "key.json").mkdir()
            with self.assertRaisesRegex(ValueError, "regular file"):
                deploy.prepare_model_credentials(home, worker, identity)
            self.assertEqual(target.read_text(), 'retained')

    def test_yaml_is_the_only_source_of_ports_resources_and_changed_config_detection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copytree(ROOT / "deploy/config", root / "configs")
            cluster = load_cluster(root / "configs/cluster-local.yaml", ROOT)
            for role, config in effective_configs(cluster, cluster.nodes[0]).items():
                (root / "configs" / f"{role}.yaml").write_text(yaml.safe_dump(config))
            worker_path = root / "configs/worker.yaml"
            worker = yaml.safe_load(worker_path.read_text())
            worker["listen"], worker["endpoint"] = "127.0.0.1:19210", "http://127.0.0.1:19210"
            worker["resource_capacity"]["cpu_cores"] = 3
            worker_path.write_text(yaml.safe_dump(worker))
            settings = {"mode": "local", "config_dir": str(root / "configs"),
                        "cpu": 99, "memory_gib": 1, "disk_gib": 1, "process_limit": 10}
            deploy.configuration_settings(ROOT, root / "install", settings)
            self.assertEqual(settings["ports"]["worker"], 19210)
            self.assertEqual(settings["resource_capacity"], worker["resource_capacity"])
            self.assertTrue({"cpu", "memory_gib", "disk_gib", "process_limit"}.isdisjoint(settings))
            worker_path.write_text(worker_path.read_text() + "# changed after plan\n")
            with self.assertRaisesRegex(ValueError, "YAML changed"):
                deploy.load_configurations(ROOT, settings)
            worker["resource_capacity"]["cpu_cores"] = True
            worker_path.write_text(yaml.safe_dump(worker))
            with self.assertRaisesRegex(ValueError, "resource_capacity"):
                deploy.configuration_settings(ROOT, root / "install", settings)

    def test_instance_queue_budget_updates_preserve_server_migration_boundaries(self):
        initial = {"server": yaml.safe_load((ROOT / "deploy/config/server.yaml").read_text())}
        enabled = deepcopy(initial)
        enabled["server"]["instance_interaction_queue_capacity"] = 8
        resized = deepcopy(enabled)
        resized["server"]["instance_interaction_queue_capacity"] = 16
        for before, after in ((initial, enabled), (enabled, resized), (resized, initial)):
            with self.subTest(before=before["server"].get("instance_interaction_queue_capacity"),
                              after=after["server"].get("instance_interaction_queue_capacity")):
                original = deepcopy(before)
                self.assertEqual(deploy.configuration_changes(before, after), ["server"])
                self.assertEqual(before, original)
                self.assertEqual(deploy.configuration_changes(after, after), [])
        for field, value in (("database", "state/server/another.db"), ("listen", "127.0.0.1:29900"),
                             ("epoch", 2), ("tls", {"certificate": "different.pem", "private_key": "different.key"})):
            changed = deepcopy(enabled)
            changed["server"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "require migration"):
                deploy.configuration_changes(initial, changed)
        worker = {"worker": yaml.safe_load((ROOT / "deploy/config/worker.yaml").read_text())}
        changed = deepcopy(worker)
        changed["worker"]["runtime"]["python"] = "/different/python"
        with self.assertRaisesRegex(ValueError, "require migration"):
            deploy.configuration_changes(worker, changed)

    def test_prepared_paths_cannot_escape_through_symlink_ancestors(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / "outside").mkdir()
            (home / "credentials").symlink_to(home / "outside", target_is_directory=True)
            with self.assertRaises(ValueError):
                deploy.owned_path(home, "credentials/worker/tls.key", "credentials/worker")
            with self.assertRaises(ValueError):
                deploy.owned_path(home, "state/worker/../../outside/file", "state/worker")

    def test_backup_uses_database_paths_from_active_yaml(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / "config").mkdir()
            (home / "state/worker").mkdir(parents=True)
            (home / "config/worker.yaml").write_text("database: state/worker/custom.db\n")
            with sqlite3.connect(home / "state/worker/custom.db") as db:
                db.execute("create table marker (value text)")
                db.execute("insert into marker values ('retained')")
            backup = Path(deploy.backup_state(home, {"units": {"worker": "test"}}))
            with sqlite3.connect(backup / "worker.db") as db:
                self.assertEqual(db.execute("select value from marker").fetchone()[0], "retained")

    def test_health_check_uses_current_yaml(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            state = {"settings": {"mode":"worker"}, "units":{"worker":"test"},
                     "active":{"release":"/release", "generation":str(home)}}
            configs = {"worker":{"worker_id":"worker-1", "endpoint":"http://127.0.0.1:19110"}}
            with patch.object(deploy, "active", return_value=True), patch.object(deploy, "content", side_effect=lambda r,op,q: {"components": []} if op == "platform" else configs), patch.object(deploy, "run") as run:
                deploy.check_services(home, state)
            self.assertEqual(run.call_args.args[0][2], home / "config/worker.yaml")

    def test_both_entrypoints_use_the_same_registration_verifier(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            component = {"id":"backends/process", "version":"1.0.1", "digest":"sha256:" + "a"*64}
            # A stale installation probe must not decide current component identities.
            deploy.write_json(home / "probe.json", {"registration_components":[]})
            configs = {"server":{"metrics":{"listen":"127.0.0.1:19130"}},
                       "worker":{"worker_id":"worker-1", "endpoint":"http://127.0.0.1:19110"}}
            for settings in ({"mode":"local"}, {"roles":["server","worker"], "cluster":True}):
                state = {"settings":settings, "units":{"worker":"test","server":"test-server"},
                         "active":{"release":"/release","generation":str(home)}}
                checks = []
                def content(release, operation, request, **kw):
                    if operation == "platform":
                        return {"components": [{"component": component}]}
                    if operation == "workers":
                        checks.append(request)
                        raise ValueError("Registered Worker component identities differ from verified installation")
                    return configs
                with patch.object(deploy, "active", return_value=True), patch.object(deploy,"content",content), patch.object(deploy,"run",return_value=SimpleNamespace(stdout='{}')):
                    with self.assertRaisesRegex(ValueError, "identities differ"):
                        deploy.check_services(home, state)
                self.assertEqual(checks[0]["expected"]["worker-1"]["components"], [component])

    def test_external_hub_never_receives_reconciliation_or_publication(self):
        import deploy.installer.content as deployment_content
        from unittest.mock import Mock
        reader = Mock(cache=None)
        with patch("uenv.sdk.hub.HubClient", return_value=reader) as client, \
             patch("uenv.sdk.component_registry.selection_catalog", return_value={"datasets":[]}):
            deployment_content.initialize_hub(ROOT, "https://shared.invalid",
                publish=False, components={"datasets":[], "agents":[], "tools":[]})
        client.assert_called_once_with("https://shared.invalid")
        reader.publish_package.assert_not_called()

    def upgrade_fixture(self, root):
        source, home, units = root / "source", root / "home", root / "units"
        source.mkdir(); home.mkdir(); units.mkdir()
        (source / "SHA256SUMS").write_text("new bundle")
        identity = deploy.file_digest(source / "SHA256SUMS")
        settings = {"name": "test", "mode": "worker", "hub_endpoint": "https://hub.invalid", "ports": {}}
        extra = hashlib.sha256(json.dumps({"config_hashes": {}}, sort_keys=True).encode()).hexdigest()[:12]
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
        deploy.switch_link(home / "current", old_release)
        deploy.switch_link(home / "config", old_generation / "config")
        unit = "uenv-test-worker.service"
        (units / unit).write_text("old service")
        state = {"settings": settings, "active": {"release": str(old_release), "generation": str(old_generation), "settings": deepcopy(settings)},
                 "current_step": "complete", "units": {"worker": unit}, "unit_hashes": {unit: deploy.file_digest(units / unit)}, "completed": {}}
        deploy.write_json(home / "deployment-state.json", state)
        return source, home, units, settings, state, release

    def test_cluster_reinstall_from_formal_retired_journal_prepares_new_generation(self):
        for retired_step in ("complete", "prepared"):
            with self.subTest(retired_step=retired_step), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                source, home, units, settings, state, release = self.upgrade_fixture(Path(temporary))
                state.update(format=1, home=str(home), current_step=retired_step,
                             worker_prepared=True, completed={"runtime": True})
                deploy.write_json(home / "deployment-state.json", state)
                stack.enter_context(patch.object(deploy.os, "geteuid", return_value=0))
                stack.enter_context(patch.object(deploy, "UNIT_DIRECTORY", units))
                stack.enter_context(patch.object(deploy, "check_unit_origin"))
                stop = stack.enter_context(patch.object(deploy, "quiesce"))
                stack.enter_context(patch.object(deploy, "backup_state", return_value="retained-backup"))
                stack.enter_context(patch.object(deploy, "relocate_uninstaller"))
                def remove(home, current, *, inspect_only=False):
                    if not inspect_only:
                        (home / "current").unlink(missing_ok=True)
                stack.enter_context(patch.object(deploy, "remove_owned_programs", side_effect=remove))
                stack.enter_context(patch.object(deploy, "run", return_value=SimpleNamespace(stdout='{}')))
                installer_cli.main(["--prefix", str(home), "--action", "uninstall", "--yes"])
                retired = deploy.read(home / "deployment-state.json")
                self.assertIsNone(retired["active"])
                self.assertTrue(retired["uninstalled"])
                self.assertEqual(retired["unit_hashes"], {})
                self.assertEqual(retired["current_step"], retired_step)
                self.assertFalse((home / "current").exists())
                # A formally retired prefix can choose its new client paths;
                # the previous instance's settings must not make it installed.
                settings["registry_auth"] = {"docker_config": str(home / "new-registry-client")}
                stack.enter_context(patch.object(deploy, "build_configuration"))
                stack.enter_context(patch.object(deploy, "load_configurations", return_value=({"worker": {"components": {}, "runtime": {}}}, {})))
                stack.enter_context(patch.object(deploy, "render_units", return_value={"uenv-test-worker.service": "new owned service"}))
                deploy.deploy(source, home, settings, retired, "install", prepare_only=True)
                self.assertEqual(retired["active"]["release"], str(release))
                self.assertEqual(retired["current_step"], "prepared")
                self.assertFalse(retired["worker_prepared"])
                self.assertNotIn("uninstalled", retired)
                self.assertEqual(retired["settings"]["registry_auth"], settings["registry_auth"])
                self.assertEqual((home / "current").resolve(), release)
                prepared = stack.enter_context(patch.object(deploy, "prepare_worker"))
                stack.enter_context(patch.object(deploy, "content", return_value={"worker": {"components": {}}}))
                stack.enter_context(patch.object(deploy, "wait_for", side_effect=lambda check, **kw: check()))
                stack.enter_context(patch.object(deploy, "check_roles", return_value={}))
                stack.enter_context(patch.object(deploy, "check_services", return_value={"services": "passed"}))
                deploy.activate_role(home, retired, "worker")
                prepared.assert_called_once()
                self.assertEqual(prepared.call_args.args[3]["registry_auth"], settings["registry_auth"])
                deploy.activate_role(home, retired, "complete")
                self.assertEqual(retired["current_step"], "complete")
                self.assertTrue(retired["worker_prepared"])
                # The reinstalled instance must remain maintainable, rather than
                # being mistaken for the earlier already-uninstalled instance.
                installer_cli.main(["--prefix", str(home), "--action", "uninstall", "--yes"])
                again = deploy.read(home / "deployment-state.json")
                self.assertIsNone(again["active"])
                self.assertTrue(again["uninstalled"])
                self.assertEqual(stop.call_count, 2)

    def test_cluster_prepare_and_activation_keep_the_same_explicit_registry_paths(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            source, home, units, settings, state, release = self.upgrade_fixture(Path(temporary))
            auth = {"docker_config": str(home / 'registry client 100%'),
                    "podman_auth_file": str(home / 'registry client 100%' / 'auth.json')}
            settings["registry_auth"] = auth
            state["active"] = None
            template = release / "deploy/systemd/uenv-worker.service"
            template.parent.mkdir(parents=True)
            shutil.copy2(ROOT / "deploy/systemd/uenv-worker.service", template)
            worker = {"worker": {"components": {}, "runtime": {"session_directory": "state/worker/sessions"}}}
            stack.enter_context(patch.object(deploy, "UNIT_DIRECTORY", units))
            stack.enter_context(patch.object(deploy, "build_configuration"))
            stack.enter_context(patch.object(deploy, "load_configurations", return_value=(worker, {})))
            stack.enter_context(patch.object(deploy, "control_resources", return_value={}))
            stack.enter_context(patch.object(deploy, "probe_configuration", return_value="{}"))
            run = stack.enter_context(patch.object(deploy, "run", return_value=SimpleNamespace(stdout='{}')))
            stack.enter_context(patch.object(deploy, "content", return_value=worker))
            stack.enter_context(patch.object(deploy, "wait_for", side_effect=lambda check, **kw: check()))
            stack.enter_context(patch.object(deploy, "check_roles", return_value={}))
            deploy.deploy(source, home, settings, state, "install", prepare_only=True)
            owned_unit = (units / "uenv-test-worker.service").read_text()
            self.assertIn('Environment="DOCKER_CONFIG='+auth['docker_config'].replace('%', '%%')+'"', owned_unit)
            self.assertIn('Environment="REGISTRY_AUTH_FILE='+auth['podman_auth_file'].replace('%', '%%')+'"', owned_unit)
            self.assertEqual(deploy.read(home / "deployment-state.json")["settings"]["registry_auth"], auth)
            deploy.activate_role(home, state, "worker")
            probes = [call.args[0] for call in run.call_args_list if call.args[0][0] == "systemd-run"]
            self.assertEqual(len(probes), 1)
            self.assertIn("--setenv=DOCKER_CONFIG="+auth['docker_config'], probes[0])
            self.assertIn("--setenv=REGISTRY_AUTH_FILE="+auth['podman_auth_file'], probes[0])
            self.assertTrue(state["worker_prepared"])
            env = deploy.role_environment(home, state, "worker")
            self.assertEqual(env["DOCKER_CONFIG"], auth["docker_config"])
            self.assertEqual(env["REGISTRY_AUTH_FILE"], auth["podman_auth_file"])

    def test_registry_auth_preflight_checks_target_paths_without_reading_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            missing = home / "not-prepared"
            for auth in ({"docker_config": str(missing)}, {"podman_auth_file": str(home)}):
                with self.subTest(auth=auth), \
                     patch.object(deploy, "validate_release"), \
                     patch.object(deploy, "read", return_value={"format": 1, "default_backend": "process"}), \
                     self.assertRaisesRegex(ValueError, "registry_auth.*path does not exist"):
                    deploy.preflight(ROOT, home, {"roles": ["worker"], "registry_auth": auth})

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
        for failure in ("drain", "backup", "unit", "current", "config", "services", "registration", "disk-full", "external-edit", "schema-migrated"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                source, home, units, settings, state, release = self.upgrade_fixture(Path(temporary))
                old = deepcopy(state)
                if failure == "schema-migrated":
                    (release / "deployment.json").write_text(json.dumps({"data_schema": 2, "compatible_data_schemas": [1, 2]}))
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
                        self.assertEqual((home / "config").resolve(), Path(old["active"]["generation"]) / "config")
                        self.assertEqual(current["unit_hashes"], old["unit_hashes"])
                        restarted.append(True)
                def activate(home, current, role):
                    if role == "complete":
                        return check(home, current)
                    start(current)
                def check(*args):
                    if failure in {"registration", "schema-migrated"}: fail()
                    return {}
                def render(*args):
                    if failure == "external-edit":
                        (units / "uenv-test-worker.service").write_text("administrator edit")
                    return {"uenv-test-worker.service": "new service"}
                for name, replacement in {"UNIT_DIRECTORY": units, "quiesce": stop, "backup_state": backup,
                        "atomic": atomic, "switch_link": switch, "write_json": write, "start_services": start,
                        "check_services": check, "activate_role": activate, "wait_for": lambda function: function(), "run": lambda *a, **k: SimpleNamespace(stdout='{}'),
                        "content": lambda *a, **k: {}, "render_units": render, "build_configuration": lambda *a, **k: None,
                        "load_configurations": lambda *a: ({"worker": {"components": {}, "runtime": {"session_directory": "state/worker/sessions"}}}, {}),
                        "probe_configuration": lambda *a: "{}", "control_resources": lambda *a: {}}.items():
                    stack.enter_context(patch.object(deploy, name, replacement))
                if failure == "schema-migrated":
                    with self.assertRaisesRegex(RuntimeError, "Upgrade requires recovery"):
                        deploy.deploy(source, home, settings, state, "upgrade")
                    self.assertEqual(restarted, [])
                    self.assertEqual(state["active"]["release"], str(release))
                    self.assertEqual(state["last_backup"], "test-backup")
                    self.assertEqual(len(stopped), 2)
                    continue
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
                deploy.copy_secret(b"replace", link)
            self.assertEqual(target.read_text(), "original")

    def test_plan_does_not_create_prefix_or_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / "bundle"
            bundle.mkdir()
            prefix = root / "installation"
            config = root / "config"
            config.mkdir()
            (config / "node.json").write_text(json.dumps({"endpoints": {}, "client": {"server": "http://localhost:19100", "hub": "http://localhost:19120"}}))
            with patch.object(deploy, "preflight") as preflight, patch.object(deploy, "validate_release"), patch.object(deploy, "configuration_settings"), patch.object(deploy, "run") as run:
                installer_cli.main(["--cluster-node", "--roles", "hub,server,worker", "--config-dir", str(config),
                             "--bundle", str(bundle), "--prefix", str(prefix), "--plan"])
            preflight.assert_called_once()
            run.assert_not_called()
            self.assertFalse(prefix.exists())

    def test_program_only_requires_an_explicit_mode(self):
        with patch.object(deploy, "install_program") as install:
            installer_cli.main(["--mode", "program-only", "--bundle", "/tmp/archive", "--prefix", "/tmp/programs"])
        install.assert_called_once_with(["--bundle", "/tmp/archive", "--prefix", "/tmp/programs"])

    def test_unknown_nonempty_prefix_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "keep").write_text("data")
            with self.assertRaisesRegex(ValueError, "nonempty"):
                installer_cli.main(["--prefix", str(root), "--action", "check"])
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
        self.assertEqual(deploy.unit_names("second", roles=["worker"]), {"worker": "uenv-second-worker.service"})

    def test_changed_addon_cannot_reuse_a_live_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            publication = root / "manifest.json"
            publication.write_text("original publication")
            settings = {}
            components = {"agents": [{"source": str(root)}]}
            deploy.check_component_sources(components, root, settings)
            deploy.check_component_sources(components, root, settings)
            publication.write_text("changed publication")
            with self.assertRaisesRegex(ValueError, "publication changed"):
                deploy.check_component_sources(components, root, settings)

    def test_worker_install_only_prepares_empty_model_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = {"mode": "worker", "hub_endpoint": "https://hub.invalid",
                        "config_dir": str(ROOT / "deploy/config")}
            original = deploy.content
            def content(release, operation, request):
                return original(ROOT, operation, request)
            with patch.object(deploy, "content", side_effect=content):
                deploy.build_configuration(root / "owned", ROOT, root / "owned/generations/test", settings, {})
            credentials = root / "owned/credentials"
            self.assertEqual([path.name for path in credentials.iterdir()], ["model-credentials.json"])
            self.assertEqual(json.loads((credentials / "model-credentials.json").read_text()), {})

    def test_worker_install_copies_tls_without_server_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_dir = root / "selected"
            config_dir.mkdir()
            worker = yaml.safe_load((ROOT / "deploy/config/worker.yaml").read_text())
            worker["tls"] = {"certificate": "credentials/worker/tls.crt", "private_key": "credentials/worker/tls.key"}
            (config_dir / "worker.yaml").write_text(yaml.safe_dump(worker))
            certificate, private_key = root / "source.crt", root / "source.key"
            certificate.write_bytes(b"certificate fixture")
            private_key.write_bytes(b"private key fixture")
            settings = {"mode": "worker", "hub_endpoint": "https://hub.invalid",
                        "config_dir": str(config_dir), "tls_files": {"certificate": str(certificate), "private_key": str(private_key)}}
            original = deploy.content
            def content(release, operation, request):
                return original(ROOT, operation, request)
            with patch.object(deploy, "content", side_effect=content):
                deploy.build_configuration(root / "owned", ROOT, root / "owned/generations/test", settings, {})
            credentials = root / "owned/credentials/worker"
            self.assertEqual({p.name for p in credentials.iterdir()}, {"tls.crt", "tls.key"})
            self.assertEqual((credentials / "tls.crt").read_bytes(), certificate.read_bytes())
            self.assertEqual((credentials / "tls.key").read_bytes(), private_key.read_bytes())
            self.assertEqual((credentials / "tls.key").stat().st_mode & 0o777, 0o600)

    def test_modified_configuration_blocks_maintenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "worker.json"
            config.write_text("original")
            state = {"configuration_hashes": {str(config): deploy.file_digest(config)}}
            config.write_text("user configuration")
            with self.assertRaisesRegex(ValueError, "User-modified"):
                deploy.check_configuration(state)
            self.assertEqual(config.read_text(), "user configuration")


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


    def test_component_declaration_is_protected_like_other_service_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root / "config").mkdir()
            path = root / "config/worker.yaml"
            value = {"worker_id": "one", "components": {"agents": []}}
            path.write_text(yaml.safe_dump(value))
            state = {"configuration_hashes": deploy.configuration_hashes(root)}
            value["components"]["agents"].append({"id": "agents/plain", "version": "1.0.1"})
            path.write_text(yaml.safe_dump(value))
            with self.assertRaisesRegex(ValueError, "User-modified"):
                deploy.check_configuration(state)



@unittest.skipUnless(sys.platform == "linux", "Linux deployment command")
class RelocatedUninstallerTests(unittest.TestCase):
    def test_rejects_external_temporary_path_resolving_into_owned_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "installation"
            runtime = home / "releases/current/runtime/python"
            resolve = Path.resolve

            def resolve_path(path, *args, **kwargs):
                return runtime if str(path) == "/tmp" else resolve(path, *args, **kwargs)

            with patch.object(deploy.sys, "executable", str(runtime / "bin/python3")), \
                 patch.object(deploy.sys, "base_prefix", str(runtime)), \
                 patch.object(Path, "resolve", resolve_path), \
                 patch.object(deploy.tempfile, "mkdtemp") as create, \
                 patch.object(deploy.shutil, "copytree") as copy:
                with self.assertRaisesRegex(ValueError, "No safe external temporary"):
                    deploy.relocate_uninstaller(home)
                create.assert_not_called()
                copy.assert_not_called()

    def test_relocated_cli_has_complete_dependencies_and_cleans_temporary_runtime(self):
        import shlex
        import subprocess
        import zipfile

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "installation"
            release = home / "releases/current"
            runtime = release / "runtime/python"
            (runtime / "bin").mkdir(parents=True)
            python = runtime / "bin/python3"
            # Keep the fixture small; execute the copied installer in a fresh
            # interpreter without allowing source-tree imports to hide omissions.
            python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -S "$@"\n')
            python.chmod(0o755)
            shutil.copytree(ROOT / "deploy", release / "deploy",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (release / "wheels").mkdir()
            # Use real installed PyYAML sources as the offline wheel payload;
            # -S above ensures the new interpreter must import this copied wheel.
            yaml_source = Path(yaml.__file__).parent
            with zipfile.ZipFile(release / "wheels/PyYAML-0-py3-none-any.whl", "w") as wheel:
                for path in yaml_source.rglob("*.py"):
                    wheel.write(path, str(Path("yaml") / path.relative_to(yaml_source)))
            config = root / "config"
            config.mkdir()
            deploy.write_json(home / "deployment-state.json", {
                "format": 1, "home": str(home), "uninstalled": True,
                "settings": {"mode": "local", "hub_endpoint": ""},
            })
            handed_off = []
            copytree = shutil.copytree

            def copy_without_recursion(source, destination, *args, **kwargs):
                # Fail before copying if TMPDIR could make relocation copy the
                # interpreter into itself; do not exercise recursive growth.
                self.assertFalse(Path(destination).resolve().is_relative_to(Path(source).resolve()))
                return copytree(source, destination, *args, **kwargs)

            def execute(path, argv):
                relocated = Path(argv[4])
                self.assertEqual(argv[5:], ["--action", "uninstall", "--prefix",
                    str(home), "--yes", "--config-dir", str(config)])
                self.assertFalse(relocated.is_relative_to(home))
                environment = {key: value for key, value in os.environ.items()
                               if key not in {"PYTHONPATH", "PYTHONHOME"}}
                completed = subprocess.run([path, *argv[1:]], cwd=root,
                    env=environment, capture_output=True, text=True, timeout=30)
                handed_off.append((relocated, completed))

            with patch.object(deploy.sys, "executable", str(python)), \
                 patch.object(deploy.sys, "base_prefix", str(runtime)), \
                 patch.object(deploy, "ROOT", release), \
                 patch.object(deploy.tempfile, "tempdir", str(runtime)), \
                 patch.object(deploy.shutil, "copytree", side_effect=copy_without_recursion), \
                 patch.object(deploy.os, "chdir"), \
                 patch.object(deploy.os, "execv", side_effect=execute):
                deploy.relocate_uninstaller(home, config)
            self.assertEqual(len(handed_off), 1)
            relocated, completed = handed_off[0]
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("Already uninstalled", completed.stdout)
            self.assertFalse(relocated.exists())
            self.assertTrue(python.exists())


class ProbeLifecycleTests(unittest.TestCase):
    def test_container_probe_uses_staged_launcher_before_current_exists(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            release, generation = home / 'release', home / 'generation'
            for backend in ('docker', 'podman'):
                config = {'components': {}, 'runtime': {
                    'python': 'current/venv/bin/python', 'platform_rootfs': 'current/runtime/rootfs',
                    'process_profiles': {}, backend: {
                        'executable': '/usr/bin/' + backend, 'bubblewrap': 'current/runtime/bin/bwrap',
                        'cgroup_parent': '/sys/fs/cgroup/owned-engine'}}}
                with patch.object(deploy, 'load_configurations', return_value=({'worker': config}, {})):
                    probe = json.loads(deploy.probe_configuration(home, release, generation, {}))
                self.assertEqual(probe['runtime'][backend]['bubblewrap'], str(release / 'runtime/bin/bwrap'))
                self.assertEqual(probe['runtime'][backend]['executable'], '/usr/bin/' + backend)
                self.assertEqual(probe['runtime'][backend]['cgroup_parent'], '/sys/fs/cgroup/owned-engine')
                self.assertFalse((home / 'current').exists())

    def test_probe_and_worker_resume_allow_declared_preparation_budget(self):
        settings = {'name': 'test', 'worker_preparation_timeout_ms': 86_400_000}
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            generation = home / 'generation'
            generation.mkdir()
            worker = {'worker': {'runtime': {'session_directory': 'state/worker/sessions'}}}
            with patch.object(deploy, 'load_configurations', return_value=(worker, {})), \
                 patch.object(deploy, 'control_resources', return_value={}), \
                 patch.object(deploy, 'probe_configuration', return_value='{}'), \
                 patch.object(deploy, 'run', return_value=SimpleNamespace(stdout='{}')) as run:
                deploy.prepare_worker(home, home / 'release', generation, settings)
                self.assertEqual(run.call_args.kwargs['timeout'], 86_640)
            state = {'settings': settings, 'units': {'worker': 'owned-worker.service'}}
            with patch.object(deploy, 'deployment_lock', return_value=nullcontext()), \
                 patch.object(deploy, 'read', return_value=state), patch.object(deploy, 'check_units'), \
                 patch.object(deploy, 'check_configuration'), patch.object(deploy, 'run'), \
                 patch.object(deploy, 'wait_for', return_value={}) as wait:
                deploy.worker_maintenance(home, resume=True)
                self.assertEqual(wait.call_args.kwargs['timeout'], 86_640)

    def test_failed_probe_stops_owned_service_and_preserves_error(self):
        import subprocess
        for error in (subprocess.TimeoutExpired("systemd-run", 240, stderr=b"still preparing"),
                      subprocess.CalledProcessError(1, "systemd-run", stderr="import failed")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as temporary:
                home = Path(temporary)
                generation = home / "generation"
                generation.mkdir()
                calls = []
                def run(command, **kwargs):
                    calls.append((command, kwargs))
                    if command[0] == "systemd-run":
                        raise error
                    return SimpleNamespace(returncode=0)
                worker = {"worker": {"runtime": {"session_directory": "state/worker/sessions"}}}
                with patch.object(deploy, "load_configurations", return_value=(worker, {})), \
                     patch.object(deploy, "control_resources", return_value={}), \
                     patch.object(deploy, "probe_configuration", return_value="{}"), \
                     patch.object(deploy, "run", side_effect=run):
                    with self.assertRaises(type(error)) as caught:
                        deploy.prepare_worker(home, home / "release", generation, {"name": "test"})
                self.assertIs(caught.exception, error)
                probe_unit = calls[0][0][calls[0][0].index("--unit") + 1]
                self.assertEqual(calls[1][0], ["systemctl", "stop", probe_unit])
                self.assertEqual(calls[1][1]["timeout"], 30)
                self.assertFalse((generation / "probe.json").exists())
                expected = error.stderr.encode() if isinstance(error.stderr, str) else error.stderr
                self.assertEqual((generation / "probe.stderr").read_bytes(), expected)

if __name__ == "__main__":
    unittest.main()
