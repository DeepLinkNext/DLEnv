"""Unified configuration updates preserve ownership, tasks and failure recovery."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deploy.installer.node as deploy


from deploy.installer.content import yaml


class ConfigurationUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        (self.home / "config").mkdir()
        self.before = {role: yaml.safe_load((ROOT / "deploy/config" / (role + ".yaml")).read_text()) for role in ("hub", "server", "worker")}
        self.before["worker"].update(worker_id="test-worker", endpoint="http://127.0.0.1:19110", server_endpoint="http://127.0.0.1:19100")
        self.before["server"]["metadata"]["hub"]["endpoint"] = "http://127.0.0.1:19120"
        for role, value in self.before.items():
            (self.home / "config" / (role + ".yaml")).write_text(yaml.safe_dump(value))
        self.state = {"home": str(self.home), "unit_hashes": dict.fromkeys(self.before, "owned"), "units": {r: r for r in self.before}, "settings": {"roles": list(self.before), "cluster": True},
            "active": {"release": str(ROOT), "generation": str(self.home)}, "configuration_hashes": deploy.configuration_hashes(self.home)}
        deploy.write_json(self.home / "deployment-state.json", self.state)
        self.events = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, replacement in {"check_units": lambda s: None, "active": lambda u: True, "configuration_settings": lambda release, home, settings: settings.update(worker_preparation_timeout_ms=21600000),
                                  "check_roles": lambda *a: {"ready": True}, "role_environment": lambda *a: {},
                                  "run": lambda command, **kw: self.events.append(list(map(str,command)))}.items():
            self.stack.enter_context(patch.object(deploy, name, replacement))
        def content(release, operation, request):
            return {r: yaml.safe_load((Path(request["directory"]) / (r + ".yaml")).read_text()) for r in request["roles"]}
        self.stack.enter_context(patch.object(deploy, "content", content))

    def update(self, desired, **kw):
        return deploy.update_configuration(self.home, self.before, desired, **kw)

    def test_worker_capacity_and_components_share_one_graceful_stop(self):
        desired = deepcopy(self.before)
        desired["worker"]["capacity"] = 2
        desired["worker"]["components"]["tools"] = []
        self.update(desired)
        self.assertEqual([e for e in self.events if e[0] == "systemctl"], [["systemctl","stop","worker"],["systemctl","start","worker"]])
        self.assertEqual(yaml.safe_load((self.home / "config/worker.yaml").read_text()), desired["worker"])
        state = deploy.read(self.home / "deployment-state.json")
        deploy.check_configuration(state)
        self.assertNotIn("configuration_update", state)
        self.assertTrue((self.home / "credentials/model-credentials.json").is_file())

    def test_image_preparation_tuning_uses_existing_configuration_transaction(self):
        desired = deepcopy(self.before)
        desired["worker"]["runtime"]["preparation"] = {"concurrency":16, "image_timeout_ms":600000, "total_timeout_ms":21600000}
        self.update(desired)
        self.assertEqual([e for e in self.events if e[0] == "systemctl"], [["systemctl","stop","worker"],["systemctl","start","worker"]])
        self.assertEqual(yaml.safe_load((self.home / "config/worker.yaml").read_text()), desired["worker"])
        deploy.check_configuration(deploy.read(self.home / "deployment-state.json"))

    def test_hub_change_keeps_other_services_running(self):
        desired = deepcopy(self.before); desired["hub"]["database"]["max_connections"] = 32
        self.update(desired)
        self.assertEqual([e for e in self.events if e[0] == "systemctl"], [["systemctl","stop","hub"],["systemctl","start","hub"]])

    def test_boolean_and_integer_are_not_treated_as_unchanged_yaml(self):
        desired=deepcopy(self.before);desired["worker"]["capacity"]=True
        self.assertEqual(deploy.configuration_changes(self.before,desired),["worker"])
        desired=deepcopy(self.before);desired["worker"]["epoch"]=True
        with self.assertRaisesRegex(ValueError,"migration"):
            deploy.configuration_changes(self.before,desired)

    def test_candidate_parser_failure_never_stops_or_writes(self):
        desired = deepcopy(self.before); desired["worker"]["capacity"] = "bad"
        with patch.object(deploy,"run",side_effect=ValueError("invalid native config")):
            with self.assertRaisesRegex(ValueError,"invalid native"):
                self.update(desired)
        self.assertEqual(yaml.safe_load((self.home / "config/worker.yaml").read_text()), self.before["worker"])
        self.assertFalse((self.home / "backups").exists())

    def test_start_failure_restores_config_and_restarts_only_affected_service(self):
        desired = deepcopy(self.before); desired["hub"]["rate_limit"]["burst"] = 30
        checks = iter([RuntimeError("new service failed"), {"ready": True}])
        def health(*args):
            result = next(checks)
            if isinstance(result, Exception): raise result
            return result
        with patch.object(deploy,"wait_for",side_effect=lambda f, **k:f()), patch.object(deploy,"check_roles",health):
            with self.assertRaisesRegex(RuntimeError,"new service failed"):
                self.update(desired)
        self.assertEqual(yaml.safe_load((self.home / "config/hub.yaml").read_text()), self.before["hub"])
        self.assertNotIn("configuration_update", deploy.read(self.home / "deployment-state.json"))
        self.assertEqual({e[-1] for e in self.events if e[0] == "systemctl"}, {"hub"})

    def test_migration_and_concurrent_edit_are_rejected_before_stop(self):
        for role, field, value in [("worker","database","other.db"),("server","listen","127.0.0.1:19101"),("hub","tls",{})]:
            desired = deepcopy(self.before); desired[role][field] = value
            with self.assertRaisesRegex(ValueError,"migration"):self.update(desired)
        desired = deepcopy(self.before); desired["worker"]["capacity"] = 2
        expected = deepcopy(self.before); expected["worker"]["capacity"] = 3
        with self.assertRaisesRegex(ValueError,"during planning"):
            deploy.update_configuration(self.home,expected,desired)
        self.assertEqual(self.events,[])

    def test_unchanged_and_validation_only_do_not_restart(self):
        self.assertEqual(self.update(deepcopy(self.before)), {"changed": []})
        desired=deepcopy(self.before);desired["server"]["queue_capacity"] = 25
        self.assertEqual(self.update(desired,check_only=True), {"changed":["server"]})
        self.assertFalse([e for e in self.events if e[0] == "systemctl"])
        with self.assertRaisesRegex(ValueError,"coordinated"):
            self.update(desired)
        self.update(desired,worker_paused=True)
        self.assertEqual([e for e in self.events if e[0]=="systemctl"], [["systemctl","stop","server"],["systemctl","start","server"]])

    def test_interrupted_update_recovery_uses_verified_backup_and_preserves_conflicts(self):
        desired=deepcopy(self.before);desired["hub"]["rate_limit"]["burst"] = 30
        with patch.object(deploy,"wait_for",side_effect=lambda f,**kw:f()), \
             patch.object(deploy,"check_roles",side_effect=RuntimeError("unavailable")), \
             self.assertRaisesRegex(RuntimeError,"unavailable"):
            self.update(desired)
        pending=deploy.read(self.home / "deployment-state.json")
        self.assertIn("configuration_update",pending)
        path=self.home / "config/hub.yaml"
        original=path.read_bytes()
        path.write_text("external modification")
        with self.assertRaisesRegex(ValueError,"outside maintenance"):
            deploy.recover_configuration(self.home,pending)
        self.assertEqual(path.read_text(),"external modification")
        path.write_bytes(original)
        restored=deploy.recover_configuration(self.home,pending)
        self.assertNotIn("configuration_update",restored)
        deploy.check_configuration(restored)
        self.assertEqual(yaml.safe_load(path.read_text()),self.before["hub"])

    def test_reject_inactive_service_and_unresolved_transaction(self):
        desired=deepcopy(self.before);desired["hub"]["rate_limit"]["burst"] = 1
        with patch.object(deploy,"active",return_value=False), self.assertRaisesRegex(ValueError,"inactive"):
            self.update(desired)
        self.state["configuration_update"]={"backup":"recorded-backup"}
        deploy.write_json(self.home / "deployment-state.json",self.state)
        with self.assertRaisesRegex(ValueError,"recorded-backup"):self.update(desired)
        self.assertFalse([e for e in self.events if e[0] == "systemctl"])

if __name__ == "__main__": unittest.main()
