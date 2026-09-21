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
from contextlib import ExitStack, contextmanager

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from deployment_cluster_config import load_cluster, effective_configs
from deployment_content import yaml
from deployment_tls import certificates
from deployment_ssh import password, sudo_command
import deploy_local as deploy
import deploy_cluster as cluster_entry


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
                "server": {"ssh": self.ssh, "address": "192.0.2.10", "roles": ["server"], "configs": {"server": self.configs["server"]}},
                "hub": {"ssh": self.ssh, "address": "192.0.2.20", "roles": ["hub"], "configs": {"hub": self.configs["hub"]}},
                **{
                    f"worker-{i}": {"ssh": self.ssh, "address": f"192.0.2.{30+i}", "roles": ["worker"], "configs": {"worker": self.configs["worker"]}}
                    for i in range(1, 6)
                },
            },
        }

    def load(self, raw=None):
        path = self.folder / "custom-topology.yaml"
        path.write_text(yaml.safe_dump(raw or self.raw), encoding="utf-8")
        return load_cluster(path, ROOT)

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
                "local": {"connection": "local", "roles": ["hub", "server", "worker"], "configs": self.configs}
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
                        "roles": ["hub", "server", "worker"],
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

    def test_invalid_topologies_fail_before_remote_operations(self):
        bad = []
        value = deepcopy(self.raw)
        value["hosts"]["server2"] = {"ssh": self.ssh, "address": "192.0.2.11", "roles": ["server"], "configs": {"server": self.configs["server"]}}
        bad.append(value)
        value = deepcopy(self.raw)
        value["hosts"]["hub"]["roles"] = ["typo"]
        bad.append(value)
        value = deepcopy(self.raw)
        value["tls"]["mode"] = "disabled"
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
            "deploy_cluster.connection", side_effect=AssertionError("No SSH in plan")
        ), patch(
            "deploy_cluster.certificates",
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
            "deployment_ssh.getpass.getpass", return_value="not-written"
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

    def execute_fixture(self, *, failure=None, check=False, raw=None):
        raw = raw or {
            "name": "test",
            "hosts": {
                "compute": {"ssh": self.ssh, "address": "192.0.2.1", "roles": ["hub", "worker"], "configs": {role: self.configs[role] for role in ("hub", "worker")}},
                "server": {"ssh": self.ssh, "address": "192.0.2.2", "roles": ["server"], "configs": {"server": self.configs["server"]}},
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
                elif "initialize_hub" in " ".join(command):
                    phase = "publish"
                else:
                    phase = "check"
                events.append((self.name, phase))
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

        with ExitStack() as stack:
            for name, replacement in {
                "connection": connect,
                "installed_node": installed,
                "file_digest": lambda *a: "test-release",
                "host_inventory": lambda client, node: (node.address, node.install_dir, 64, 128 * 2**30),
                "stage_path": lambda *a: "/stage",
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
                cluster_entry.execute(cluster, ROOT, self.folder, check=check)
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

    def test_partial_prepare_retains_node_guards_when_adding_worker(self):
        self.execute_fixture()
        raw = yaml.safe_load((self.folder / "custom-topology.yaml").read_text())
        raw["hosts"]["extra"] = {"ssh": self.ssh, "address":"192.0.2.3", "roles":["worker"], "configs":{"worker":self.configs["worker"]}}
        self.execute_fixture(raw=raw, failure=("extra", "prepare"))
        saved = json.loads((self.folder / "report.json").read_text())["nodes"]
        self.assertIn("compute", saved)
        self.assertIn("server", saved)
        changed = deepcopy(raw)
        changed["hosts"].pop("server")
        changed["hosts"]["extra"]["roles"].append("server")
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
        raw['hosts']['extra'] = {'ssh': self.ssh, 'address': '192.0.2.3', 'roles': ['worker'], 'configs': {'worker': self.configs['worker']}}
        events = self.execute_fixture(raw=raw)
        self.assertEqual([item for item in events if item[1] in ('preflight', 'prepare', 'worker', 'complete')],
                         [('extra', 'preflight'), ('extra', 'prepare'), ('extra', 'worker'), ('extra', 'complete')])
        self.assertIn(('compute', 'publish'), events)
        self.assertNotIn(('compute', 'hub'), events)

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
            cluster_entry.check_hosts(cluster, inventory)
        inventory['worker-2'] = ('worker-1', '/opt/second', 8, 32 * 2**30)
        second = next(n for n in cluster.nodes if n.name == 'worker-2')
        second.configs['worker']['listen'] = '127.0.0.1:19111'
        for n in cluster.nodes:
            if 'worker' in n.roles: n.configs['worker']['resource_capacity']['cpu_cores'] = 5
        with self.assertRaisesRegex(ValueError, 'Combined Worker CPU'):
            cluster_entry.check_hosts(cluster, inventory)
        for n in cluster.nodes:
            if 'worker' in n.roles:
                n.configs['worker']['resource_capacity']['cpu_cores'] = 1
                n.configs['worker']['resource_capacity']['memory_bytes'] = 20 * 2**30
        with self.assertRaisesRegex(ValueError, 'Combined Worker memory'):
            cluster_entry.check_hosts(cluster, inventory)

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
            "connection": "local", "roles": ["server", "worker", "hub"],
            "configs": self.configs, "ssh": self.ssh}}}
        with self.assertRaisesRegex(ValueError, "local connections do not use ssh"):
            self.load(raw)

    def test_node_passwords_are_independent_even_with_identical_login_settings(self):
        cluster = self.load()
        cache = {}
        with patch("deployment_ssh.getpass.getpass", side_effect=[f"secret-{n}" for n in range(7)]) as prompt:
            values = [password(node.ssh, "password", node.name, cache, interactive=True)
                      for node in cluster.nodes]
        self.assertEqual(prompt.call_count, 7)
        self.assertEqual(len(set(values)), 7)
        self.assertEqual([n.ssh["credential_group"] for n in cluster.nodes], [n.name for n in cluster.nodes])

    def test_node_configs_are_required_and_exactly_match_roles_before_execution(self):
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
            "local": {"connection": "local", "roles": ["server", "hub", "worker"],
                      "configs": self.configs.copy()}}}
        for role in self.configs:
            missing = deepcopy(raw)
            missing["hosts"]["local"]["configs"].pop(role)
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "must specify YAML for: " + role):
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
                    deploy.main(options)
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
                    deploy.main([*selection, "--action", action, "--plan", "--yes"])
                entry.assert_called_once_with(["--cluster", selected, "--action", action, "--yes", "--plan"])

    def test_public_check_uses_same_coordinator_for_both_profiles(self):
        for filename, count in (("cluster-local.yaml", 1), ("cluster-multihost.yaml", 7)):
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
                            deploy.main(command)
                        self.assertNotIn("UEnv 集群部署检查通过", output.getvalue())
                    else:
                        deploy.main(command)
                        self.assertIn("UEnv 集群部署检查通过", output.getvalue())
                    self.assertEqual(len(execute.call_args.args[0].nodes), count)
                    self.assertTrue(execute.call_args.kwargs["check"])

    def test_public_cli_keeps_help_available_without_a_yaml(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as exit:
            deploy.main(["--help"])
        self.assertEqual(exit.exception.code, 0)
        self.assertIn("--cluster", output.getvalue())
        self.assertNotIn("--roles", output.getvalue())

    def test_shipped_profiles_drive_the_public_plan(self):
        for filename, count in (("cluster-local.yaml", 1), ("cluster-multihost.yaml", 7)):
            with patch("sys.stdout", new_callable=io.StringIO) as output, \
                 patch.object(cluster_entry, "execute") as execute:
                deploy.main(["--cluster", str(ROOT / "deploy/config" / filename), "--plan"])
            plan = json.loads(output.getvalue())
            self.assertEqual(len(plan["nodes"]), count)
            self.assertEqual(plan["nodes"][0]["connection"], "local" if count == 1 else "ssh")
            execute.assert_not_called()

    def test_missing_or_empty_yaml_never_falls_back_to_a_profile(self):
        for value in ("", str(self.folder / "missing.yaml")):
            with patch.object(cluster_entry, "execute") as execute, self.assertRaises((OSError, ValueError)):
                deploy.main(["--cluster", value, "--plan"])
            execute.assert_not_called()

    def test_incomplete_internal_node_request_cannot_select_default_config(self):
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exit:
            deploy.main(["--cluster-node"])
        self.assertEqual(exit.exception.code, 2)

    def test_registration_checks_components_readiness_address_and_connectivity(self):
        from deployment_content import verify_workers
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


if __name__ == "__main__":
    unittest.main()
