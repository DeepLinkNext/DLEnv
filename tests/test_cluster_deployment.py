"""Behavioral topology, role boundaries, credential and certificate regression."""

from copy import deepcopy
from pathlib import Path
import json
import os
import sys
import tempfile
import tarfile
import shutil
import io
import unittest
from unittest.mock import patch, Mock
from contextlib import ExitStack, contextmanager, nullcontext

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.installer.topology import load_cluster, effective_configs
from deploy.installer.content import yaml
from deploy.installer.tls import certificates
from deploy.installer.ssh import LocalConnection, password, sudo_command
from deploy.installer.release_files import verify_checksums, write_checksums
import deploy.installer.node as deploy


from deploy.installer import cli as installer_cli
import deploy.installer.cluster as cluster_entry


class ClusterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.ssh = {"user": "root", "port": 22, "auth": "password"}
        self.configs = {role: str(ROOT / "deploy/config" / f"{role}.yaml")
                        for role in ("server", "hub", "worker")}
        self.raw = {
            "name": "test",
            "tls": {"mode": "managed"},
            "hosts": {
                "server": {"ssh": self.ssh, "address": "192.0.2.10", "configs": {"server": self.configs["server"]}},
                "hub": {"ssh": self.ssh, "address": "192.0.2.20", "configs": {"hub": self.configs["hub"]}},
                **{
                    f"worker-{i}": {"ssh": self.ssh, "address": f"192.0.2.{30+i}", "configs": {"worker": self.configs["worker"]}}
                    for i in range(1, 6)
                },
            },
        }

    def load(self, raw=None):
        path = self.folder / "custom-topology.yaml"
        path.write_text(yaml.safe_dump(raw or self.raw), encoding="utf-8")
        return load_cluster(path, ROOT)

    def test_systemd_slice_is_node_scoped_and_transported(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        raw["hosts"]["server"]["systemd_slice"] = "benchmark.slice"
        cluster = self.load(raw)
        node = next(n for n in cluster.nodes if n.name == "server")
        self.assertEqual(node.systemd_slice, "benchmark.slice")
        self.assertIsNone(next(n for n in cluster.nodes if n.name == "hub").systemd_slice)
        archive = self.folder / "slice-release.tar.gz"
        archive.write_bytes(b"test archive")
        client = Mock()
        client.run.return_value = cluster_entry.file_digest(archive)
        cluster_entry.upload_node(client, node, "/stage", cluster, archive, self.folder)
        info = json.loads((self.folder / "node.json").read_text())
        self.assertEqual(info["systemd_slice"], "benchmark.slice")

    def test_registry_auth_paths_are_node_scoped_and_transported_without_bytes(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        auth = {"docker_config": '/data/registry client/100% "literal"',
                "podman_auth_file": "/data/podman/auth.json"}
        raw["hosts"]["worker-1"]["registry_auth"] = auth
        cluster = self.load(raw)
        node = next(n for n in cluster.nodes if n.name == "worker-1")
        self.assertEqual(node.registry_auth, auth)
        self.assertEqual(next(n for n in cluster.nodes if n.name == "worker-2").registry_auth, {})
        archive = self.folder / "auth-release.tar.gz"
        archive.write_bytes(b"test archive")
        client = Mock()
        client.run.return_value = cluster_entry.file_digest(archive)
        cluster_entry.upload_node(client, node, "/stage", cluster, archive, self.folder)
        info = json.loads((self.folder / "node.json").read_text())
        self.assertEqual(info["registry_auth"], auth)
        self.assertFalse(any("registry client" in str(c.args) or "auth.json" in str(c.args)
                             for c in client.upload.call_args_list))

    def test_registry_auth_rejects_inline_values_unknown_keys_and_unsafe_paths(self):
        bad = (None, "secret", {"auth": "inline-secret"}, {"docker_config": "relative"},
               {"docker_config": "/data/../root"}, {"podman_auth_file": 1},
               {"docker_config": "/data/auth\nEnvironment=SECRET=x"},
               {"docker_config": "/data/auth\0"}, {"docker_config": "/data/auth\t"})
        for value in bad:
            raw = deepcopy(self.raw)
            raw["hosts"]["worker-1"]["registry_auth"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "registry_auth"):
                self.load(raw)

    def test_registry_auth_units_quote_paths_and_do_not_change_other_roles_or_defaults(self):
        auth = {"docker_config": '/data/client 100% "quote" \\ $literal',
                "podman_auth_file": "/data/auth.json"}
        settings = {"name": "auth-test", "roles": ["hub", "server", "worker"], "registry_auth": auth}
        with patch.object(deploy, "control_resources", return_value={}):
            units = deploy.render_units(self.folder, ROOT, self.folder, settings, {})
            expected = 'Environment=' + json.dumps('DOCKER_CONFIG=' + auth['docker_config'].replace('%', '%%'))
            self.assertIn(expected + "\n", units["uenv-auth-test-worker.service"])
            self.assertIn('Environment="REGISTRY_AUTH_FILE=/data/auth.json"\n', units["uenv-auth-test-worker.service"])
            for role in ("hub", "server"):
                self.assertNotIn("DOCKER_CONFIG", units[f"uenv-auth-test-{role}.service"])
                self.assertNotIn("REGISTRY_AUTH_FILE", units[f"uenv-auth-test-{role}.service"])
            del settings["registry_auth"]
            default = deploy.render_units(self.folder, ROOT, self.folder, settings, {})
            self.assertTrue(all("DOCKER_CONFIG" not in text and "REGISTRY_AUTH_FILE" not in text for text in default.values()))

    def test_registry_auth_probe_and_worker_check_override_inherited_client_paths(self):
        auth = {"docker_config": "/data/test client/100%", "podman_auth_file": "/data/test/auth.json"}
        generation = self.folder / "auth-generation"
        generation.mkdir()
        settings = {"name": "auth-test", "registry_auth": auth}
        inherited = {"DOCKER_CONFIG": "/unrelated/client", "REGISTRY_AUTH_FILE": "/unrelated/auth.json"}
        with patch.dict(os.environ, inherited), \
             patch.object(deploy, "load_configurations", return_value=({"worker": {"runtime": {"session_directory": "state/worker/sessions"}}}, {})), \
             patch.object(deploy, "probe_configuration", return_value="{}"), \
             patch.object(deploy, "control_resources", return_value={}), \
             patch.object(deploy, "run", return_value=Mock(stdout="{}")) as run:
            deploy.prepare_worker(self.folder, ROOT, generation, settings)
            command = run.call_args.args[0]
            self.assertIn("--setenv=DOCKER_CONFIG="+auth['docker_config'], command)
            self.assertIn("--setenv=REGISTRY_AUTH_FILE="+auth['podman_auth_file'], command)
            state = {"settings": settings, "active": {"generation": str(generation)}}
            env = deploy.role_environment(self.folder, state, "worker")
            self.assertEqual(env['DOCKER_CONFIG'], auth['docker_config'])
            self.assertEqual(env['REGISTRY_AUTH_FILE'], auth['podman_auth_file'])
            self.assertEqual(deploy.role_environment(self.folder, state, "server")['DOCKER_CONFIG'], inherited['DOCKER_CONFIG'])
            state['units'] = {'worker': 'owned-worker.service'}
            state['active']['release'] = str(ROOT)
            worker = {'worker': {'worker_id': 'owned-worker', 'endpoint': 'http://127.0.0.1:19110'}}
            with patch.object(deploy, 'active', return_value=True), \
                 patch.object(deploy, 'content', side_effect=[worker, {'components': []}]):
                deploy.check_roles(self.folder, state, ['worker'])
            health_env = run.call_args.kwargs['env']
            self.assertEqual(health_env['DOCKER_CONFIG'], auth['docker_config'])
            self.assertEqual(health_env['REGISTRY_AUTH_FILE'], auth['podman_auth_file'])

    def test_installed_registry_auth_cannot_silently_change(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / "custom-topology.yaml").read_text())
        raw["hosts"]["compute"]["registry_auth"] = {"docker_config": "/data/isolated-client"}
        with self.assertRaisesRegex(ValueError, "registry_auth.*installation setting"):
            self.execute_fixture(raw=raw)

    def test_systemd_slice_rejects_paths_and_unit_directive_injection(self):
        for value in (None, 1, "", "/benchmark.slice", "../benchmark.slice",
                      "benchmark.service", "a.slice\nMemoryMax=infinity", "a.slice\0", "a"*250+".slice"):
            raw = deepcopy(self.raw)
            raw["hosts"]["server"]["systemd_slice"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "systemd_slice"):
                self.load(raw)

    def test_installed_systemd_slice_cannot_silently_change(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / "custom-topology.yaml").read_text())
        raw["hosts"]["server"]["systemd_slice"] = "benchmark.slice"
        with self.assertRaisesRegex(ValueError, "systemd_slice.*installation setting"):
            self.execute_fixture(raw=raw)

    def test_all_role_units_use_the_declared_slice_and_default_is_unchanged(self):
        settings = {"name": "slice-test", "roles": ["hub", "server", "worker"],
                    "systemd_slice": "benchmark.slice"}
        with patch.object(deploy, "control_resources", return_value={}):
            units = deploy.render_units(self.folder, ROOT, self.folder, settings, {})
            self.assertEqual(len(units), 3)
            for text in units.values():
                self.assertEqual(text.count("\nSlice=benchmark.slice\n"), 1)
            del settings["systemd_slice"]
            default = deploy.render_units(self.folder, ROOT, self.folder, settings, {})
            self.assertTrue(all("\nSlice=" not in text for text in default.values()))

    def test_worker_runtime_probe_uses_the_same_node_slice(self):
        for selected_slice in (None, "benchmark.slice"):
            generation = self.folder / (selected_slice or "default")
            generation.mkdir()
            settings = {"name": "slice-test"}
            if selected_slice:
                settings["systemd_slice"] = selected_slice
            with patch.object(deploy, "load_configurations", return_value=({"worker": {
                    "runtime": {"session_directory": "state/worker/sessions"}}}, {})), \
                 patch.object(deploy, "probe_configuration", return_value="{}"), \
                 patch.object(deploy, "control_resources", return_value={}), \
                 patch.object(deploy, "run", return_value=Mock(stdout="{}")) as run:
                deploy.prepare_worker(self.folder, ROOT, generation, settings)
            command = run.call_args.args[0]
            if selected_slice:
                self.assertEqual(command[command.index("--slice")+1], selected_slice)
            else:
                self.assertNotIn("--slice", command)

    def test_external_service_overrides_remain_rejected(self):
        unit = "uenv-test-server.service"
        result = Mock(stdout="FragmentPath="+str(deploy.UNIT_DIRECTORY/unit)+
                      "\nDropInPaths=/run/systemd/system/uenv-test-.service.d/isolation.conf\n")
        with patch.object(deploy.subprocess, "run", return_value=result), \
             self.assertRaisesRegex(ValueError, "external unit or override"):
            deploy.check_unit_origin(unit)

    def test_explicit_staging_directory_keeps_realpath_check(self):
        raw = deepcopy(self.raw)
        raw['hosts']['server']['staging_directory'] = '/data/yanziyi/staging'
        cluster = self.load(raw)
        node = next(n for n in cluster.nodes if n.name == 'server')
        target = '/data/yanziyi/staging/uenv-clusters/test/server'
        client = Mock()
        client.run.side_effect = ['', target + '\n', '']
        self.assertEqual(cluster_entry.stage_path(client, cluster, node), target)
        self.assertEqual(client.run.call_args_list[0].args[0], ['mkdir', '-p', '--', target])
        client.run.side_effect = ['', '/elsewhere\n']
        with self.assertRaisesRegex(ValueError, 'symlink'):
            cluster_entry.stage_path(client, cluster, node)

    def test_explicit_staging_directory_rejects_unsafe_values(self):
        for value in (None, 1, '', 'relative', '/', '/data', '/data/../tmp', '/data/user\n'):
            raw = deepcopy(self.raw)
            raw['hosts']['server']['staging_directory'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'staging directory'):
                self.load(raw)

    def test_release_staging_isolated_from_previous_and_legacy_payloads(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        raw["hosts"]["server"]["staging_directory"] = str(self.folder.resolve() / "staging")
        cluster = self.load(raw)
        node = next(n for n in cluster.nodes if n.name == "server")
        client = LocalConnection()
        archives, identities = [], []
        for version, wheel in [("old", "obsolete.whl"), ("new", "current.whl")]:
            source = self.folder / version
            (source / "wheels").mkdir(parents=True)
            (source / "install.sh").write_text(version)
            (source / "wheels" / wheel).write_text(version)
            write_checksums(source)
            archive = self.folder / (version + ".tar.gz")
            cluster_entry.pack_release(source, archive)
            archives.append(archive)
            identities.append(cluster_entry.file_digest(source / "SHA256SUMS"))
        old_stage = cluster_entry.stage_path(client, cluster, node, identities[0])
        legacy_stage = cluster_entry.stage_path(client, cluster, node)
        for stage in (old_stage, legacy_stage):
            cluster_entry.upload_node(client, node, stage, cluster, archives[0], self.folder)
        new_stage = cluster_entry.stage_path(client, cluster, node, identities[1])
        self.assertNotIn(new_stage, (old_stage, legacy_stage))
        for _ in range(2):
            self.assertEqual(cluster_entry.stage_path(client, cluster, node, identities[1]), new_stage)
            cluster_entry.upload_node(client, node, new_stage, cluster, archives[1], self.folder)
            payload = Path(new_stage) / "release"
            self.assertEqual(set(verify_checksums(payload)), {"install.sh", "wheels/current.whl"})
            self.assertFalse((payload / "wheels/obsolete.whl").exists())
        self.assertTrue((Path(old_stage) / "release/wheels/obsolete.whl").is_file())
        self.assertTrue((Path(legacy_stage) / "release/wheels/obsolete.whl").is_file())
        (payload / "wheels/unexpected.whl").write_text("unlisted")
        with self.assertRaisesRegex(ValueError, "file set"):
            verify_checksums(payload, allow_config_edits=True)

    def test_staging_uses_target_cache_and_retains_ownership_checks(self):
        cluster = self.load()
        node = cluster.nodes[0]
        for cache in ("/data/user/cache", "/home/user/.cache", "/data/cache with spaces/"):
            target = cache.rstrip("/") + f"/uenv-clusters/{cluster.name}/{node.name}"
            client = Mock()
            client.run.side_effect = [cache, "", target + "\n", ""]
            with self.subTest(cache=cache):
                self.assertEqual(cluster_entry.stage_path(client, cluster, node), target)
                self.assertEqual(client.run.call_args_list[-1].args[0], ["chmod", "700", "--", target])
        client = Mock()
        client.run.side_effect = ["/data/cache", "", "/elsewhere\n"]
        with self.assertRaisesRegex(ValueError, "symlink"):
            cluster_entry.stage_path(client, cluster, node)

    def test_staging_rejects_invalid_cache_before_creating_directories(self):
        cluster = self.load()
        for cache in ("relative", "", "/data/../other", "/data/cache\nother", "/data/cache\0"):
            client = Mock()
            client.run.return_value = cache
            with self.subTest(cache=cache), self.assertRaisesRegex(ValueError, "cache directory"):
                cluster_entry.stage_path(client, cluster, cluster.nodes[0])
            self.assertEqual(client.run.call_count, 1)

    def test_client_command_policy_is_validated_and_sent_with_connection_config(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        raw["hosts"]["server"]["publish_client_command"] = False
        cluster = self.load(raw)
        node = next(n for n in cluster.nodes if n.name == "server")
        self.assertFalse(node.publish_client_command)
        self.assertTrue(next(n for n in cluster.nodes if n.name == "hub").publish_client_command)
        archive = self.folder / "release.tar.gz"
        archive.write_bytes(b"test archive")
        client = Mock()
        client.run.return_value = cluster_entry.file_digest(archive)
        cluster_entry.upload_node(client, node, "/stage", cluster, archive, self.folder)
        info = json.loads((self.folder / "node.json").read_text())
        self.assertIs(info["publish_client_command"], False)
        self.assertEqual(info["client"], {role: cluster.endpoint(role) for role in ("server", "hub")})
        for invalid in ("false", 0, None, []):
            raw["hosts"]["server"]["publish_client_command"] = invalid
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "must be a boolean"):
                self.load(raw)

    def test_installed_command_policy_cannot_silently_change(self):
        self.execute_fixture()
        raw = self.folder / "custom-topology.yaml"
        value = yaml.safe_load(raw.read_text())
        value["hosts"]["server"]["publish_client_command"] = False
        with self.assertRaisesRegex(ValueError, "installation setting"):
            self.execute_fixture(raw=value)

    def test_seven_nodes_have_only_requested_roles_and_stable_connections(self):
        cluster = self.load()
        self.assertEqual(len(cluster.nodes), 7)
        for node in cluster.nodes:
            cfg = effective_configs(cluster, node)
            self.assertEqual(set(cfg), set(node.roles))
            if "worker" in cfg:
                self.assertEqual(cfg["worker"]["worker_id"], "test-" + node.name)
                self.assertEqual(
                    cfg["worker"]["server_endpoint"], "https://192.0.2.10:19100"
                )
            if "server" in cfg:
                self.assertEqual(
                    cfg["server"]["metadata"]["hub"]["endpoint"],
                    "https://192.0.2.20:19120",
                )
        again = self.load()
        self.assertEqual(
            [effective_configs(cluster, n) for n in cluster.nodes],
            [effective_configs(again, n) for n in again.nodes],
        )

    def test_single_host_needs_neither_ssh_nor_tls(self):
        raw = {
            "hosts": {
                "local": {"connection": "local", "configs": self.configs}
            },
            "tls": {"mode": "disabled"},
        }
        cluster = self.load(raw)
        self.assertEqual(cluster.nodes[0].connection, "local")
        self.assertEqual(cluster.endpoint("server"), "http://127.0.0.1:19100")
        self.assertIsNone(effective_configs(cluster, cluster.nodes[0])["server"]["tls"])

    def test_external_hub_does_not_create_local_hub(self):
        self.raw["hosts"].pop("hub")
        self.raw["external_hub"] = {"endpoint": "https://shared.example"}
        cluster = self.load()
        self.assertEqual(cluster.endpoint("hub"), "https://shared.example")
        self.assertFalse(any("hub" in n.roles for n in cluster.nodes))

    def test_ipv6_local_profile_keeps_every_listener_on_loopback(self):
        cluster = self.load(
            {
                "hosts": {
                    "local": {
                        "connection": "local",
                        "address": "::1",
                        "configs": self.configs,
                    }
                },
                "tls": {"mode": "disabled"},
            }
        )
        configs = effective_configs(cluster, cluster.nodes[0])
        self.assertEqual(configs["hub"]["server"]["host"], "::1")
        self.assertEqual(configs["server"]["listen"], "[::1]:19100")
        self.assertEqual(configs["worker"]["listen"], "[::1]:19110")
        self.assertEqual(cluster.endpoint("server"), "http://[::1]:19100")

    def test_http_multihost_has_reachable_listeners_and_no_certificates(self):
        for ipv6 in (False, True):
            raw = deepcopy(self.raw)
            raw["tls"]["mode"] = "disabled"
            if ipv6:
                for i, node in enumerate(raw["hosts"].values()):
                    node["address"] = f"fd00::{i+1}"
            cluster = self.load(raw)
            again = self.load(raw)
            for node, repeated in zip(cluster.nodes, again.nodes):
                configs = effective_configs(cluster, node)
                self.assertEqual(configs, effective_configs(again, repeated))
                for role, cfg in configs.items():
                    self.assertIsNone(cfg["tls"])
                    if role == "hub":
                        self.assertEqual(cfg["server"]["host"], "::" if ipv6 else "0.0.0.0")
                    else:
                        self.assertTrue(cfg["listen"].startswith("[::]:" if ipv6 else "0.0.0.0:"))
                    if role == "server":
                        self.assertEqual(cfg["metrics"]["listen"], "127.0.0.1:19130")
                        self.assertEqual(cfg["metadata"]["hub"]["endpoint"], cluster.endpoint("hub"))
                    if role == "worker":
                        self.assertEqual(cfg["server_endpoint"], cluster.endpoint("server"))
                        self.assertEqual(cfg["hub"]["endpoint"], cluster.endpoint("hub"))
                        address = f"[{node.address}]" if ipv6 else node.address
                        self.assertEqual(cfg["endpoint"], f"http://{address}:19110")
                command = cluster_entry.node_command(node, "/stage", cluster)
                self.assertNotIn("env", command)
                self.assertEqual(command[command.index("--hub-endpoint") + 1], cluster.endpoint("hub"))
            directory = self.folder / "no-certificates"
            certificates(cluster, directory)
            self.assertFalse(directory.exists())

    def test_local_address_keeps_listeners_private_in_both_modes(self):
        for mode in ("disabled", "managed"):
            for address, host in (("127.0.0.1", "127.0.0.1"), ("127.0.0.2", "127.0.0.2"),
                                  ("localhost", "127.0.0.1"), ("::1", "::1")):
                with self.subTest(mode=mode, address=address):
                    raw = {"tls": {"mode": mode}, "hosts": {"local": {
                        "connection": "local", "address": address, "configs": self.configs}}}
                    cluster = self.load(raw)
                    configs = effective_configs(cluster, cluster.nodes[0])
                    listener = f"[{host}]" if ":" in host else host
                    self.assertEqual(configs["server"]["listen"], f"{listener}:19100")
                    self.assertEqual(configs["hub"]["server"]["host"], host)
                    self.assertEqual(configs["worker"]["tls"] is None, mode == "disabled")

    def test_plaintext_external_hub_requires_explicit_disabled_mode(self):
        raw = deepcopy(self.raw)
        raw["hosts"].pop("hub")
        raw["external_hub"] = {"endpoint": "http://hub.internal:19120"}
        with self.assertRaisesRegex(ValueError, "tls.mode: disabled"):
            self.load(raw)
        raw["tls"]["mode"] = "disabled"
        self.assertEqual(self.load(raw).endpoint("hub"), "http://hub.internal:19120")
        raw["external_hub"]["endpoint"] = "https://hub.internal:19120"
        self.assertEqual(self.load(raw).endpoint("hub"), "https://hub.internal:19120")
        for endpoint in ("ftp://hub", "http://user:secret@hub", "http://hub/path", "http://hub?x=1"):
            raw["external_hub"]["endpoint"] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                self.load(raw)

    def test_http_multihost_install_retry_and_check_do_not_restart_ready_nodes(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        first = self.execute_fixture(raw=raw)
        self.assertTrue(any(phase == "worker" for _, phase in first))
        before = json.loads((self.folder / "report.json").read_text())["nodes"]
        for check in (False, True):
            events = self.execute_fixture(raw=raw, check=check)
            self.assertTrue(all(phase == "check" for _, phase in events))
            self.assertEqual(json.loads((self.folder / "report.json").read_text())["nodes"], before)

    def test_node_installer_accepts_coordinator_http_hub_before_preflight(self):
        raw = deepcopy(self.raw)
        raw["tls"]["mode"] = "disabled"
        cluster = self.load(raw)
        node = cluster.nodes[0]
        directory = self.folder / "node-config"
        directory.mkdir()
        auth = {"docker_config": "/data/formal-client", "podman_auth_file": "/data/formal-auth.json"}
        (directory / "node.json").write_text(json.dumps({"endpoints": {"server": cluster.endpoint("server")}, "client": {role: cluster.endpoint(role) for role in ("server", "hub")}, "publish_client_command": False, "systemd_slice": "benchmark.slice", "registry_auth": auth}))
        command = cluster_entry.node_command(node, "/stage", cluster, plan=True)
        args = command[2:]
        args[args.index("--prefix") + 1] = str(self.folder / "installed")
        args[args.index("--config-dir") + 1] = str(directory)
        class ReachedPreflight(Exception):
            pass
        with patch.object(deploy, "release_directory", return_value=nullcontext(ROOT)), \
             patch.object(deploy, "validate_release"), \
             patch.object(deploy, "configuration_settings", return_value=effective_configs(cluster, node)), \
             patch.object(deploy, "preflight", side_effect=ReachedPreflight) as preflight, \
             self.assertRaises(ReachedPreflight):
            installer_cli.main(args)
        preflight.assert_called_once()
        self.assertIs(preflight.call_args.args[2]["publish_client_command"], False)
        self.assertEqual(preflight.call_args.args[2]["systemd_slice"], "benchmark.slice")
        self.assertEqual(preflight.call_args.args[2]["registry_auth"], auth)

    def test_invalid_topologies_fail_before_remote_operations(self):
        bad = []
        value = deepcopy(self.raw)
        value["hosts"]["server2"] = {"ssh": self.ssh, "address": "192.0.2.11", "configs": {"server": self.configs["server"]}}
        bad.append(value)
        value = deepcopy(self.raw)
        value["hosts"]["hub"]["roles"] = ["typo"]
        bad.append(value)
        value = deepcopy(self.raw)
        value["tls"]["mode"] = "invalid"
        bad.append(value)
        value = deepcopy(self.raw)
        value["ssh"] = {"password": "must-not-be-stored"}
        bad.append(value)
        value = deepcopy(self.raw)
        value["hosts"]["worker-2"] = deepcopy(value["hosts"]["worker-1"])
        bad.append(value)
        value = deepcopy(self.raw)
        value["extra"] = "unknown"
        bad.append(value)
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.load(value)

    def test_plan_performs_no_ssh_or_certificate_creation(self):
        self.load()
        with patch(
            "deploy.installer.cluster.connection", side_effect=AssertionError("No SSH in plan")
        ), patch(
            "deploy.installer.cluster.certificates",
            side_effect=AssertionError("No certificate writes"),
        ):
            cluster_entry.main(
                ["--cluster", str(self.folder / "custom-topology.yaml"), "--plan"]
            )
        self.assertFalse((self.folder / ".uenv-clusters").exists())

    def test_ca_and_node_identity_survive_retry(self):
        cluster = self.load()
        directory = self.folder / "certificates"
        certificates(cluster, directory)
        before = {
            str(p.relative_to(directory)): p.read_bytes()
            for p in directory.rglob("*")
            if p.is_file()
        }
        certificates(cluster, directory)
        after = {
            str(p.relative_to(directory)): p.read_bytes()
            for p in directory.rglob("*")
            if p.is_file()
        }
        self.assertEqual(before, after)
        self.assertNotIn(
            "ca.key", [p.name for p in (directory / "worker-1").rglob("*")]
        )
        cluster.nodes[0].address = "192.0.2.99"
        with self.assertRaisesRegex(ValueError, "address changed"):
            certificates(cluster, directory)

    def test_credentials_prompt_once_only_for_explicit_shared_group(self):
        cache = {}
        shared = {"credential_group": "shared"}
        with patch(
            "deploy.installer.ssh.getpass.getpass", return_value="not-written"
        ) as prompt:
            self.assertEqual(
                password(shared, "password", "one", cache, interactive=True),
                "not-written",
            )
            password(shared, "password", "two", cache, interactive=True)
            self.assertEqual(prompt.call_count, 1)
            password(
                {"credential_group": "different"},
                "password",
                "three",
                cache,
                interactive=True,
            )
            self.assertEqual(prompt.call_count, 2)
        with self.assertRaises(ValueError):
            password({}, "password", "missing", {}, interactive=False)

    def test_role_units_have_no_implicit_worker(self):
        self.assertEqual(
            deploy.unit_names("test", roles=["hub"]), {"hub": "uenv-test-hub.service"}
        )
        self.assertEqual(
            deploy.unit_names("test", roles=["server"]),
            {"server": "uenv-test-server.service"},
        )

    def test_sudo_does_not_prepend_credentials_for_passwordless_commands(self):
        command, data = sudo_command(["python", "-"], b'{"value":1}', None)
        self.assertIn("-n", command)
        self.assertEqual(data, b'{"value":1}')
        command, data = sudo_command(["python", "-"], b'{"value":1}', "secret")
        self.assertIn("-k", command)
        self.assertNotIn("secret", command)
        self.assertEqual(data, b'secret\n{"value":1}')

    def execute_fixture(self, *, failure=None, check=False, raw=None, nodes=None, dependency_overrides=None, timeouts=None):
        raw = raw or {
            "name": "test",
            "hosts": {
                "compute": {"ssh": self.ssh, "address": "192.0.2.1", "configs": {role: self.configs[role] for role in ("hub", "worker")}},
                "server": {"ssh": self.ssh, "address": "192.0.2.2", "configs": {"server": self.configs["server"]}},
            },
        }
        cluster = self.load(raw)
        events = []

        class Client:
            def __init__(self, name):
                self.name = name

            def run(self, command, **kwargs):
                if "--phase" in command:
                    phase = command[command.index("--phase") + 1]
                    if "--plan" in command:
                        phase = "preflight"
                elif "publish" in command and any(str(arg).endswith("/deploy/installer/operations.py") for arg in command):
                    phase = "publish"
                else:
                    phase = "check"
                events.append((self.name, phase))
                if timeouts is not None and phase == 'worker':
                    timeouts.append(kwargs.get('timeout', 1800))
                if failure == (self.name, phase):
                    raise RuntimeError("fixture failure")
                node = next(n for n in cluster.nodes if n.name == self.name)
                if "worker" in node.roles:
                    cfg = effective_configs(cluster, node)["worker"]
                    return json.dumps({"verified_worker": {"worker_id":cfg["worker_id"], "endpoint":cfg["endpoint"], "components":[]}})
                return "{}"

        @contextmanager
        def connect(node, *args, **kwargs):
            yield Client(node.name)

        previous = json.loads((self.folder / 'report.json').read_text()).get('nodes', {}) if (self.folder / 'report.json').exists() else {}
        def installed(client, node):
            saved = previous.get(node.name, {})
            if not saved and not check:
                return None
            step = 'complete' if check or saved.get('state') == 'ready' else 'prepared'
            result = {'step': step, 'release': 'test-release', 'configs': effective_configs(cluster, node)}
            if step == 'complete':
                result['report'] = json.loads(client.run(['check']))
            return result

        def configuration(client, node):
            result = installed(client, node)
            if dependency_overrides and node.name in dependency_overrides:
                return dependency_overrides[node.name]
            return result

        with ExitStack() as stack:
            for name, replacement in {
                "connection": connect,
                "installed_node": installed,
                "installed_configuration": configuration,
                "file_digest": lambda *a: "test-release",
                "worker_control_budgets": lambda cluster,*a: {n.name: {"cpu_cores":1,"memory_bytes":2**30} for n in cluster.nodes if "worker" in n.roles},
                "host_inventory": lambda client, node: (node.address, node.install_dir, 64, 128 * 2**30),
                "stage_path": lambda client, cluster, node, release_identity: "/stage",
                "certificates": lambda *a: None,
                "pack_release": lambda *a: None,
                "upload_node": lambda *a: None,
                "report_workers": lambda *a: {"ready": ["test-compute"]},
            }.items():
                stack.enter_context(patch.object(cluster_entry, name, replacement))
            if check:
                stack.enter_context(
                    patch.object(
                        cluster_entry,
                        "certificates",
                        side_effect=AssertionError("check must not create a CA"),
                    )
                )
                stack.enter_context(
                    patch.object(
                        cluster_entry,
                        "upload_node",
                        side_effect=AssertionError("check must not upload"),
                    )
                )
            try:
                cluster_entry.execute(cluster, ROOT, self.folder, check=check, nodes=nodes)
            except RuntimeError:
                if not failure:
                    raise
        return events

    def test_colocated_hub_and_worker_wait_for_remote_server(self):
        events = self.execute_fixture()
        self.assertLess(
            events.index(("compute", "hub")), events.index(("server", "server"))
        )
        self.assertLess(
            events.index(("server", "server")), events.index(("compute", "worker"))
        )
        self.assertLess(
            events.index(("server", "preflight")), events.index(("compute", "prepare"))
        )

    def test_preflight_failure_does_not_prepare_or_start_any_node(self):
        self.assertEqual(
            self.execute_fixture(failure=("server", "preflight")),
            [("compute", "preflight"), ("server", "preflight")],
        )

    def test_server_failure_never_starts_dependent_worker(self):
        events = self.execute_fixture(failure=("server", "server"))
        self.assertIn(("compute", "hub"), events)
        self.assertNotIn(("compute", "worker"), events)

    def test_check_never_creates_certificates_or_uploads_payload(self):
        self.assertEqual(
            self.execute_fixture(check=True),
            [("compute", "check"), ("server", "check")],
        )

    def test_server_and_hub_configuration_do_not_require_worker(self):
        for role in ["server", "hub"]:
            node = next(n for n in self.load().nodes if role in n.roles)
            values = effective_configs(self.load(), node)
            settings = {
                "name": "test",
                "roles": [role],
                "hub_endpoint": "https://192.0.2.20:19120",
                "cluster": True,
            }
            with patch.object(
                deploy,
                "load_configurations",
                return_value=(values, {"config": "digest"}),
            ):
                result = deploy.configuration_settings(ROOT, self.folder, settings)
            self.assertEqual(list(result), [role])
            self.assertNotIn("bubblewrap", settings)
            self.assertNotIn("resource_capacity", settings)

    def test_failed_check_preserves_all_previously_installed_identities(self):
        self.execute_fixture()
        previous = json.loads((self.folder / "report.json").read_text())["nodes"]
        self.execute_fixture(check=True, failure=("server", "check"))
        failed = json.loads((self.folder / "report.json").read_text())
        self.assertEqual(failed["nodes"], previous)
        self.assertEqual(failed["state"], "failed")
        self.execute_fixture(check=True)
        self.assertEqual(json.loads((self.folder / "report.json").read_text())["state"], "ready")

    def test_container_only_worker_uses_container_role_launcher(self):
        for backend in ("docker", "podman"):
            with self.subTest(backend=backend):
                worker = yaml.safe_load(Path(self.configs["worker"]).read_text())
                worker["runtime"].update(process_profiles={}, default_process_profile=None)
                worker["runtime"][backend] = {"bubblewrap": "current/runtime/bin/bwrap"}
                settings = {"name": "test", "roles": ["worker"]}
                with patch.object(deploy, "load_configurations", return_value=({"worker": worker}, {})):
                    deploy.configuration_settings(ROOT, self.folder, settings)
                self.assertEqual(settings["bubblewrap"], str(self.folder / "current/runtime/bin/bwrap"))
                self.assertEqual(settings["resource_capacity"], worker["resource_capacity"])

    def test_container_backend_does_not_hide_invalid_process_profile(self):
        for profiles, selected, message in (({}, None, "execution backend"),
                                           ({}, "missing", "default_process_profile"),
                                           ({"native": {}}, None, "default_process_profile")):
            worker = yaml.safe_load(Path(self.configs["worker"]).read_text())
            worker["runtime"].update(process_profiles=profiles, default_process_profile=selected)
            if selected is not None or profiles:
                worker["runtime"]["docker"] = {"bubblewrap": "current/runtime/bin/bwrap"}
            settings = {"name": "test", "roles": ["worker"]}
            with patch.object(deploy, "load_configurations", return_value=({"worker": worker}, {})), \
                 self.assertRaisesRegex(ValueError, message):
                deploy.configuration_settings(ROOT, self.folder, settings)

    def test_worker_preparation_budget_is_validated_and_saved_from_yaml(self):
        worker = yaml.safe_load(Path(self.configs['worker']).read_text())
        worker['runtime']['preparation'] = {'total_timeout_ms': 86_400_000}
        settings = {'name': 'test', 'roles': ['worker']}
        with patch.object(deploy, 'load_configurations', return_value=({'worker': worker}, {})):
            deploy.configuration_settings(ROOT, self.folder, settings)
        self.assertEqual(settings['worker_preparation_timeout_ms'], 86_400_000)
        self.assertEqual(deploy.worker_startup_timeout(settings), 86_640)
        for invalid in (0, -1, True, '86400000'):
            worker['runtime']['preparation']['total_timeout_ms'] = invalid
            with self.subTest(invalid=invalid), \
                 patch.object(deploy, 'load_configurations', return_value=({'worker': worker}, {})), \
                 self.assertRaisesRegex(ValueError, 'preparation.total_timeout_ms'):
                deploy.configuration_settings(ROOT, self.folder, {'name': 'test', 'roles': ['worker']})

    def test_partial_prepare_retains_node_guards_when_adding_worker(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / "custom-topology.yaml").read_text())
        raw["hosts"]["extra"] = {"ssh": self.ssh, "address":"192.0.2.3", "configs":{"worker":self.configs["worker"]}}
        self.execute_fixture(raw=raw, failure=("extra", "prepare"))
        saved = json.loads((self.folder / "report.json").read_text())["nodes"]
        self.assertIn("compute", saved)
        self.assertIn("server", saved)
        changed = deepcopy(raw)
        changed["hosts"].pop("server")
        changed["hosts"]["extra"]["configs"]["server"] = self.configs["server"]
        with self.assertRaisesRegex(ValueError, "Removing nodes"):
            self.execute_fixture(raw=changed)
        changed = deepcopy(raw)
        changed["hosts"]["server"]["address"] = "192.0.2.99"
        with self.assertRaisesRegex(ValueError, "Changing installed node"):
            self.execute_fixture(raw=changed)

    def test_repeated_install_checks_existing_nodes_without_upload_or_activation(self):
        self.execute_fixture()
        with patch.object(cluster_entry, 'upload_node', side_effect=AssertionError('unexpected upload')):
            events = self.execute_fixture()
        self.assertEqual(events, [('compute', 'check'), ('server', 'check')])

    def test_added_worker_only_prepares_and_starts_new_node(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / 'custom-topology.yaml').read_text())
        raw['hosts']['extra'] = {'ssh': self.ssh, 'address': '192.0.2.3', 'configs': {'worker': self.configs['worker']}}
        events = self.execute_fixture(raw=raw)
        self.assertEqual([item for item in events if item[1] in ('preflight', 'prepare', 'worker', 'complete')],
                         [('extra', 'preflight'), ('extra', 'prepare'), ('extra', 'worker'), ('extra', 'complete')])
        self.assertIn(('compute', 'publish'), events)
        self.assertNotIn(('compute', 'hub'), events)

    def test_transport_does_not_expire_before_configured_worker_preparation(self):
        worker = yaml.safe_load(Path(self.configs['worker']).read_text())
        worker['runtime']['preparation'] = {'total_timeout_ms': 86_400_000}
        path = self.folder / 'slow-worker.yaml'
        path.write_text(yaml.safe_dump(worker))
        self.configs['worker'] = str(path)
        timeouts = []
        self.execute_fixture(timeouts=timeouts)
        self.assertEqual(timeouts, [173880])

    def test_scoped_worker_install_preserves_existing_dependency_services(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / 'custom-topology.yaml').read_text())
        raw['hosts']['extra'] = {'ssh': self.ssh, 'address': '192.0.2.3',
                                 'configs': {'worker': self.configs['worker']}}
        events = self.execute_fixture(raw=raw, nodes=['extra'])
        writes = [item for item in events if item[1] in ('preflight', 'prepare', 'hub', 'server', 'worker', 'complete')]
        self.assertEqual(writes, [('extra', 'preflight'), ('extra', 'prepare'),
                                  ('extra', 'worker'), ('extra', 'complete')])
        report = json.loads((self.folder / 'report.json').read_text())
        self.assertEqual(report['checked_nodes'], ['extra'])
        self.assertEqual(set(report['nodes']), {'compute', 'server', 'extra'})
        with patch.object(cluster_entry, 'upload_node', side_effect=AssertionError('check must not upload')):
            events = self.execute_fixture(raw=raw, nodes=['extra'], check=True)
        self.assertTrue(all(phase == 'check' for _, phase in events))

    def test_scoped_worker_requires_unchanged_complete_dependencies(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / 'custom-topology.yaml').read_text())
        raw['hosts']['extra'] = {'ssh': self.ssh, 'address': '192.0.2.3',
                                 'configs': {'worker': self.configs['worker']}}
        cluster = self.load(raw)
        server = next(n for n in cluster.nodes if n.name == 'server')
        baseline = {'step': 'complete', 'release': 'old-dependency-release',
                    'configs': effective_configs(cluster, server)}
        changed = deepcopy(baseline)
        changed['configs']['server']['queue_capacity'] += 1
        for value in (None, {**baseline, 'step': 'prepared'}, changed,
                      {**baseline, 'publish_client_command': False}):
            with self.subTest(value=value), patch.object(cluster_entry, 'upload_node',
                    side_effect=AssertionError('reject before upload')):
                with self.assertRaisesRegex(ValueError, 'outside --nodes'):
                    self.execute_fixture(raw=raw, nodes=['extra'],
                                         dependency_overrides={'server': value})
        # A selected new Worker may use a newer compatible release without
        # replacing the unchanged dependency programs.
        events = self.execute_fixture(raw=raw, nodes=['extra'], dependency_overrides={'server': baseline})
        self.assertIn(('extra', 'worker'), events)

    def test_scoped_worker_rejects_unknown_duplicate_and_nonworker_nodes(self):
        cluster = self.load()
        for names in ([], ['worker-1', 'worker-1'], ['missing'], ['server'], ['hub']):
            with self.subTest(names=names), self.assertRaises(ValueError):
                cluster_entry.selected_worker_nodes(cluster, names)
        self.assertEqual(cluster_entry.selected_worker_nodes(cluster, ['worker-1']), {'worker-1'})

    def test_cli_forwards_worker_scope_and_rejects_scope_without_cluster(self):
        with patch.object(cluster_entry, 'main') as main:
            installer_cli.main(['--cluster', '/cluster.yaml', '--nodes', 'worker-1', '--yes'])
            self.assertEqual(main.call_args.args[0][-2:], ['--nodes', 'worker-1'])
        with self.assertRaises(SystemExit):
            installer_cli.main(['--nodes', 'worker-1', '--mode', 'program-only'])

    def test_dependency_configuration_reader_checks_integrity_without_service_maintenance(self):
        cluster = self.load()
        node = cluster.nodes[0]
        home = Path(node.install_dir)
        state = {'format': 1, 'home': str(home), 'current_step': 'complete',
                 'settings': {}, 'units': {'server': 'owned-server.service'}}
        def read_remote(command, **kwargs):
            self.assertTrue(kwargs['root'])
            self.assertEqual(command[-2], str(home))
            output = io.StringIO()
            with patch.object(sys, 'argv', ['inspect', str(home)]), patch.object(sys, 'stdout', output), \
                 patch.object(deploy, 'safe_home', return_value=home), patch.object(deploy, 'read', return_value=state), \
                 patch.object(deploy, 'check_configuration') as configuration, \
                 patch.object(deploy, 'check_units', side_effect=AssertionError('untouched service units')), \
                 patch.object(deploy, 'content', return_value={'server': {'listen': '127.0.0.1:19100'}}), \
                 patch('deploy.installer.release_files.file_digest', return_value='original-release'):
                before = sys.path[:]
                try:
                    exec(compile(command[-1], '<remote metadata inspection>', 'exec'), {})
                finally:
                    sys.path[:] = before
                configuration.assert_called_once_with(state)
            return output.getvalue()
        client = Mock()
        client.run.side_effect = read_remote
        result = cluster_entry.installed_configuration(client, node)
        self.assertEqual(result['release'], 'original-release')
        self.assertNotIn('report', result)

    def test_stopped_existing_service_aborts_before_new_node_activation(self):
        self.execute_fixture()
        events = self.execute_fixture(failure=('server', 'check'))
        self.assertEqual(events, [('compute', 'check'), ('server', 'check')])

    def test_completed_node_phase_never_starts_a_stopped_service(self):
        state = {'current_step': 'complete'}
        with patch.object(deploy, 'check_units'), patch.object(deploy, 'check_configuration'), \
             patch.object(deploy, 'check_roles', side_effect=ValueError('Service is not active')), \
             patch.object(deploy, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'not active'):
                deploy.activate_role(self.folder, state, 'worker')
            run.assert_not_called()

    def test_same_host_ports_and_nested_roots_fail_during_parse(self):
        for root in ('/opt/uenv/child', '/opt/uenv-other'):
            raw = deepcopy(self.raw)
            raw['hosts']['worker-2']['address'] = raw['hosts']['worker-1']['address']
            raw['hosts']['worker-2']['install_dir'] = root
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, 'overlap|conflicts'):
                self.load(raw)

    def test_ssh_gateway_ports_can_reach_different_hosts(self):
        raw = deepcopy(self.raw)
        for index, row in enumerate(raw['hosts'].values()):
            row['ssh'] = {**self.ssh, 'host': 'gateway.example', 'port': 2200 + index}
        self.assertEqual(len(self.load(raw).nodes), 7)

    def test_physical_host_aliases_and_combined_capacity_are_checked(self):
        cluster = self.load()
        inventory = {n.name: (n.name, n.install_dir, 8, 32 * 2**30) for n in cluster.nodes}
        inventory['worker-2'] = inventory['worker-1']
        with self.assertRaisesRegex(ValueError, 'overlap'):
            cluster_entry.check_hosts(cluster, inventory, {n.name: {"cpu_cores": 1, "memory_bytes": 2**30} for n in cluster.nodes if "worker" in n.roles})
        inventory['worker-2'] = ('worker-1', '/opt/second', 8, 32 * 2**30)
        second = next(n for n in cluster.nodes if n.name == 'worker-2')
        second.configs['worker']['listen'] = '127.0.0.1:19111'
        for n in cluster.nodes:
            if 'worker' in n.roles: n.configs['worker']['resource_capacity']['cpu_cores'] = 5
        with self.assertRaisesRegex(ValueError, 'Combined Worker CPU'):
            cluster_entry.check_hosts(cluster, inventory, {n.name: {"cpu_cores": 1, "memory_bytes": 2**30} for n in cluster.nodes if "worker" in n.roles})
        for n in cluster.nodes:
            if 'worker' in n.roles:
                n.configs['worker']['resource_capacity']['cpu_cores'] = 1
                n.configs['worker']['resource_capacity']['memory_bytes'] = 20 * 2**30
        with self.assertRaisesRegex(ValueError, 'Combined Worker memory'):
            cluster_entry.check_hosts(cluster, inventory, {n.name: {"cpu_cores": 1, "memory_bytes": 2**30} for n in cluster.nodes if "worker" in n.roles})

    def test_explicit_node_paths_are_relative_to_cluster_yaml_not_release(self):
        bundle = self.folder / "selected"
        shutil.copytree(ROOT / "deploy/config", bundle / "deploy/config")
        server = yaml.safe_load((bundle / "deploy/config/server.yaml").read_text())
        server["listen"] = "127.0.0.1:19900"
        (bundle / "deploy/config/server.yaml").write_text(yaml.safe_dump(server))
        server["listen"] = "127.0.0.1:19800"
        (self.folder / "my-server.yaml").write_text(yaml.safe_dump(server))
        archive = self.folder / "selected.tar.gz"
        with tarfile.open(archive, "w:gz") as target:
            target.add(bundle, arcname="selected")
        for release in (bundle, archive):
            raw = deepcopy(self.raw)
            raw["release"] = str(release)
            raw["hosts"]["server"]["configs"]["server"] = "my-server.yaml"
            self.assertEqual(self.load(raw).endpoint("server"), "https://192.0.2.10:19800")

    def test_ssh_is_node_owned_and_missing_settings_fail_before_execution(self):
        cases = [None, {}, {"user": "root"}, {"auth": "password"},
                 {"user": "", "auth": "key"}, {"user": "root", "auth": "invalid"},
                 *[{"user": "root", "auth": "key", "port": port} for port in (True, 0, 65536)]]
        for settings in cases:
            raw = deepcopy(self.raw)
            if settings is None:
                raw["hosts"]["server"].pop("ssh")
            else:
                raw["hosts"]["server"]["ssh"] = settings
            path = self.folder / "invalid-ssh.yaml"
            path.write_text(yaml.safe_dump(raw))
            with self.subTest(settings=settings), patch.object(cluster_entry, "execute") as execute:
                with self.assertRaisesRegex(ValueError, "hosts.server.ssh"):
                    cluster_entry.main(["--cluster", str(path), "--yes"])
                execute.assert_not_called()
        raw = deepcopy(self.raw)
        raw["ssh"] = self.ssh
        with self.assertRaisesRegex(ValueError, "cluster"):
            self.load(raw)
        raw = {"tls": {"mode": "disabled"}, "hosts": {"local": {
            "connection": "local", "configs": self.configs, "ssh": self.ssh}}}
        with self.assertRaisesRegex(ValueError, "local connections do not use ssh"):
            self.load(raw)

    def test_node_passwords_are_independent_even_with_identical_login_settings(self):
        cluster = self.load()
        cache = {}
        with patch("deploy.installer.ssh.getpass.getpass", side_effect=[f"secret-{n}" for n in range(7)]) as prompt:
            values = [password(node.ssh, "password", node.name, cache, interactive=True)
                      for node in cluster.nodes]
        self.assertEqual(prompt.call_count, 7)
        self.assertEqual(len(set(values)), 7)
        self.assertEqual([n.ssh["credential_group"] for n in cluster.nodes], [n.name for n in cluster.nodes])

    def test_node_configs_are_required_and_validate_selected_services_before_execution(self):
        invalid = [None, {}, {"hub": self.configs["hub"]},
                   {"server": self.configs["server"], "hub": self.configs["hub"]},
                   *[{"server": path} for path in (None, "", "  ", 123, [], "missing.yaml")]]
        for selection in invalid:
            raw = deepcopy(self.raw)
            if selection is None:
                raw["hosts"]["server"].pop("configs")
            else:
                raw["hosts"]["server"]["configs"] = selection
            path = self.folder / "invalid.yaml"
            path.write_text(yaml.safe_dump(raw))
            with self.subTest(selection=selection), patch.object(cluster_entry, "execute") as execute:
                with self.assertRaises((ValueError, OSError)):
                    cluster_entry.main(["--cluster", str(path), "--yes"])
                execute.assert_not_called()
        raw = deepcopy(self.raw)
        raw["configs"] = self.configs
        with self.assertRaisesRegex(ValueError, "cluster"):
            self.load(raw)

    def test_colocated_roles_require_each_configuration(self):
        raw = {"tls": {"mode": "disabled"}, "hosts": {
            "local": {"connection": "local", "configs": self.configs.copy()}}}
        for role in self.configs:
            missing = deepcopy(raw)
            missing["hosts"]["local"]["configs"].pop(role)
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "Require exactly one Server"):
                self.load(missing)

    def test_workers_can_share_a_file_or_select_independent_files(self):
        raw = deepcopy(self.raw)
        shared = self.load(raw)
        worker = yaml.safe_load(Path(self.configs["worker"]).read_text())
        worker["capacity"] = 3
        worker["listen"] = "127.0.0.1:19111"
        (self.folder / "worker-large.yaml").write_text(yaml.safe_dump(worker))
        raw["hosts"]["worker-2"]["configs"]["worker"] = "worker-large.yaml"
        raw["hosts"]["worker-2"]["address"] = raw["hosts"]["worker-1"]["address"]
        raw["hosts"]["worker-2"]["install_dir"] = "/opt/uenv-worker-2"
        selected = self.load(raw)
        for node in selected.nodes:
            cfg = effective_configs(selected, node)
            if node.name == "worker-2":
                self.assertEqual(cfg["worker"]["capacity"], 3)
                self.assertEqual(cfg["worker"]["endpoint"], "https://192.0.2.31:19111")
                self.assertEqual(cfg["worker"]["worker_id"], "test-worker-2")
            else:
                old = next(n for n in shared.nodes if n.name == node.name)
                self.assertEqual(cfg, effective_configs(shared, old))

    def test_public_install_requires_yaml_before_any_deployment_operation(self):
        for complete_release in (False, True):
            if complete_release:
                (self.folder / "deployment.json").write_text("{}")
            for options in ([], ["--action", "install"], ["--plan"], ["--yes"],
                            ["--prefix", str(self.folder / "installation")],
                            ["--mode", "local"], ["--mode", "worker"],
                            ["--bundle", str(self.folder), "--prefix", str(self.folder / "installation")]):
                with self.subTest(complete_release=complete_release, options=options), \
                     patch.object(deploy, "ROOT", self.folder), \
                     patch.object(cluster_entry, "main") as entry, \
                     patch.object(deploy, "safe_home") as home, \
                     patch.object(deploy, "install_program") as install, \
                     patch("sys.stderr", new_callable=io.StringIO) as error, \
                     self.assertRaises(SystemExit) as exit:
                    installer_cli.main(options)
                self.assertEqual(exit.exception.code, 2)
                self.assertIn("--cluster is required", error.getvalue())
                entry.assert_not_called()
                home.assert_not_called()
                install.assert_not_called()

    def test_public_cli_passes_the_explicit_yaml_to_the_coordinator(self):
        selected = str(self.folder / "custom topology.yaml")
        for selection in (["--cluster", selected], ["--cluster=" + selected]):
            for action in ("install", "check"):
                with patch.object(cluster_entry, "main") as entry:
                    installer_cli.main([*selection, "--action", action, "--plan", "--yes"])
                entry.assert_called_once_with(["--cluster", selected, "--action", action, "--yes", "--plan"])

    def test_public_check_uses_same_coordinator_for_both_profiles(self):
        for filename, count in (("cluster-local.yaml", 1), ("cluster-multihost.yaml", 5)):
            for failure in (False, True):
                with self.subTest(filename=filename, failure=failure), \
                     patch.object(Path, "home", return_value=self.folder), \
                     patch.object(cluster_entry, "validate_release"), \
                     patch.object(cluster_entry, "execute", return_value={"state": "ready"},
                                  side_effect=RuntimeError("node check failed") if failure else None) as execute, \
                     patch("sys.stdout", new_callable=io.StringIO) as output:
                    command = ["--cluster", str(ROOT / "deploy/config" / filename),
                               "--action", "check", "--yes"]
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "node check failed"):
                            installer_cli.main(command)
                        self.assertNotIn("UEnv 集群部署检查通过", output.getvalue())
                    else:
                        installer_cli.main(command)
                        self.assertIn("UEnv 集群部署检查通过", output.getvalue())
                    self.assertEqual(len(execute.call_args.args[0].nodes), count)
                    self.assertTrue(execute.call_args.kwargs["check"])

    def test_public_cli_keeps_help_available_without_a_yaml(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as exit:
            installer_cli.main(["--help"])
        self.assertEqual(exit.exception.code, 0)
        self.assertIn("--cluster", output.getvalue())
        self.assertNotIn("--roles", output.getvalue())

    def test_shipped_profiles_drive_the_public_plan(self):
        for filename, count in (("cluster-local.yaml", 1), ("cluster-multihost.yaml", 5)):
            with patch("sys.stdout", new_callable=io.StringIO) as output, \
                 patch.object(cluster_entry, "execute") as execute:
                installer_cli.main(["--cluster", str(ROOT / "deploy/config" / filename), "--plan"])
            plan = json.loads(output.getvalue())
            self.assertEqual(len(plan["nodes"]), count)
            self.assertEqual(plan["nodes"][0]["connection"], "local" if count == 1 else "ssh")
            execute.assert_not_called()

    def test_missing_or_empty_yaml_never_falls_back_to_a_profile(self):
        for value in ("", str(self.folder / "missing.yaml")):
            with patch.object(cluster_entry, "execute") as execute, self.assertRaises((OSError, ValueError)):
                installer_cli.main(["--cluster", value, "--plan"])
            execute.assert_not_called()

    def test_incomplete_internal_node_request_cannot_select_default_config(self):
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exit:
            installer_cli.main(["--cluster-node"])
        self.assertEqual(exit.exception.code, 2)

    def test_registration_checks_components_readiness_address_and_connectivity(self):
        from deploy.installer.content import verify_workers
        verified = {"worker_id":"worker-1", "endpoint":"http://127.0.0.1:19110", "components":[{"id":"agent", "version":"1"}]}
        row = {"ready":True, "registration":deepcopy(verified)}
        from contextlib import nullcontext
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(json.dumps([row]).encode())), \
             patch("grpc.insecure_channel", return_value=nullcontext("channel")), \
             patch("grpc.channel_ready_future") as future:
            self.assertEqual(verify_workers("127.0.0.1:19130", {"worker-1":verified})["ready"], ["worker-1"])
            future.return_value.result.assert_called_with(timeout=10)
            row["registration"]["components"] = []
            with self.assertRaisesRegex(ValueError, "identities differ"):
                verify_workers("127.0.0.1:19130", {"worker-1":verified})
            row["registration"] = deepcopy(verified)
            row["registration"]["endpoint"] = "http://127.0.0.1:19210"
            with self.assertRaisesRegex(ValueError, "address differs"):
                verify_workers("127.0.0.1:19130", {"worker-1":verified})
            row["ready"] = False
            with self.assertRaisesRegex(ValueError, "no ready registration"):
                verify_workers("127.0.0.1:19130", {"worker-1":verified})
            row.update(ready=True, registration=deepcopy(verified))
            future.return_value.result.side_effect = TimeoutError("unreachable")
            with self.assertRaises(TimeoutError):
                verify_workers("127.0.0.1:19130", {"worker-1":verified})


    def test_interrupted_pause_is_only_resumed_by_install_not_check(self):
        self.execute_fixture()
        path=self.folder / "report.json"
        report=json.loads(path.read_text());report["paused_workers"]=["compute"]
        path.write_text(json.dumps(report))
        with patch.object(cluster_entry,"maintain_worker_node") as maintain:
            with self.assertRaisesRegex(ValueError,"interrupted"):
                self.execute_fixture(check=True)
            maintain.assert_not_called()
            self.execute_fixture()
            self.assertEqual(maintain.call_count,1)
            self.assertTrue(maintain.call_args.kwargs["resume"])
            self.assertEqual(json.loads(path.read_text())["paused_workers"],[])

    def test_configuration_updates_select_roles_and_coordinate_server_dependencies(self):
        for role, server_queue in (("worker", None), ("server", "queue_capacity"),
                                   ("server", "instance_interaction_queue_capacity"), ("hub", None)):
            with self.subTest(role=role, server_queue=server_queue):
                cluster = self.load()
                before = {n.name: effective_configs(cluster, n) for n in cluster.nodes}
                target = next(n for n in cluster.nodes if role in n.roles)
                if role == "worker":
                    target.configs[role]["components"]["tools"] = []
                    target.configs[role]["capacity"] = 2
                elif role == "server":
                    target.configs[role][server_queue] = 50
                else:
                    target.configs[role]["rate_limit"]["burst"] = 20
                installed_configs = deepcopy(before)
                clients = {n.name: Mock() for n in cluster.nodes}
                events = []
                @contextmanager
                def connect(node, *args, **kw):
                    yield clients[node.name]
                def report(node):
                    cfg = effective_configs(cluster, node).get("worker")
                    return {"verified_worker": {"worker_id": cfg["worker_id"], "endpoint": cfg["endpoint"], "components": []}} if cfg else {}
                def installed(client, node):
                    return {"step": "complete", "release": "release", "configs": installed_configs[node.name], "report": report(node)}
                def update(client, node, expected, desired, **kw):
                    events.append(("validate" if kw.get("check_only") else "update", node.name))
                    if not kw.get("check_only"):
                        installed_configs[node.name] = deepcopy(desired)
                def worker(client, node, **kw):
                    events.append(("resume" if kw.get("resume") else "pause", node.name))
                with patch.object(cluster_entry, "connection", connect), \
                     patch.object(cluster_entry, "installed_node", installed), \
                     patch.object(cluster_entry, "worker_control_budgets", lambda cluster,*a: {n.name:{"cpu_cores":1,"memory_bytes":2**30} for n in cluster.nodes if "worker" in n.roles}), \
                     patch.object(cluster_entry, "host_inventory", lambda c,n:(n.address,n.install_dir,64,128*2**30)), \
                     patch.object(cluster_entry, "file_digest", return_value="release"), \
                     patch.object(cluster_entry, "update_node_configuration", update), \
                     patch.object(cluster_entry, "maintain_worker_node", worker), \
                     patch.object(cluster_entry, "upload_node", side_effect=AssertionError("no reinstall")), \
                     patch.object(cluster_entry, "report_workers", return_value={}):
                    result = cluster_entry.execute(cluster, ROOT, self.folder)
                    self.assertEqual(result["state"], "ready")
                    self.assertEqual(events[0], ("validate", target.name))
                    self.assertEqual([e for e in events if e[0] == "update"], [("update", target.name)])
                    if role == "server":
                        workers = [n.name for n in cluster.nodes if "worker" in n.roles]
                        self.assertEqual([name for event, name in events if event == "pause"], workers)
                        self.assertEqual([name for event, name in events if event == "resume"], workers)
                        self.assertGreater(events.index(("update",target.name)), max(i for i,e in enumerate(events) if e[0] == "pause"))
                    else:
                        self.assertFalse([e for e in events if e[0] in {"pause", "resume"}])
                    events.clear()
                    cluster_entry.execute(cluster, ROOT, self.folder)
                    self.assertEqual(events, [])
                    installed_configs[target.name] = before[target.name]
                    with self.assertRaisesRegex(ValueError, "configuration"):
                        cluster_entry.execute(cluster, ROOT, self.folder, check=True)
                    self.assertEqual(events, [])

if __name__ == "__main__":
    unittest.main()
