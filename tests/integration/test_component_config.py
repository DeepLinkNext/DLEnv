"""Real Hub and Server resolve publications before any Worker is running."""
from copy import deepcopy
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest

import yaml
from uenv.bridge import UEnvClient
from uenv.sdk.package_release import build_release
from . import test_unified_hub as hub_tests
ROOT = hub_tests.ROOT


@unittest.skipUnless(os.environ.get("UENV_HUB_TEST"), "Requires isolated service binaries")
class ComponentConfigIntegrationTests(unittest.TestCase):
    def test_hub_metadata_zero_workers_restart_and_rejected_selection(self):
        fixture = hub_tests.HubIntegrationTests
        fixture.setUpClass()
        process = None
        log = None
        try:
            root, hub = fixture.directory, fixture.hub
            bundle = root / "agent"
            agent = build_release(ROOT / "packages/agents/plain_agent", bundle)
            hub.publish_package(bundle, agent)
            ports = []
            for _ in range(2):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    ports.append(sock.getsockname()[1])
            config = yaml.safe_load((ROOT / "deploy/config/server.yaml").read_text())
            binaries = Path(os.environ["UENV_SERVICE_BIN_DIR"])
            config.update(listen=f"127.0.0.1:{ports[0]}", database=str(root / "server.db"),
                          files=str(root / "server-files"))
            config["metrics"] = {"listen": f"127.0.0.1:{ports[1]}"}
            config["metadata"] = {"python":sys.executable, "worker_program":str(binaries / "uenv-worker"),
                                  "hub":{"endpoint":hub.origin.geturl(), "cache":str(root / "metadata")}}
            path = root / "server.yaml"
            path.write_text(yaml.safe_dump(config))
            run = yaml.safe_load((ROOT / "tests/fixtures/deployment/run.yaml").read_text())
            run["dataset"] = {**fixture.dataset, "sample_ids":["a"]}
            run["agent"]["implementation"] = agent
            with UEnvClient(f"http://127.0.0.1:{ports[0]}") as client:
                # Client preparation also needs no local index or Worker binary.
                prepared = client.prepare_hub(run, hub=hub)
                self.assertEqual(len(prepared["episodes"]), 1)
                for restart in range(2):
                    log = (root / f"server-{restart}.log").open("w+")
                    process = subprocess.Popen([str(binaries / "uenv-server"), "--config", str(path)],
                                               stdout=log, stderr=log)
                    deadline = time.monotonic() + 20
                    while True:
                        try:
                            client.list_runs()
                            break
                        except Exception:
                            if process.poll() is not None or time.monotonic() > deadline:
                                self.fail(Path(log.name).read_text())
                            time.sleep(.1)
                    receipt = client.submit_prepared(prepared)
                    self.assertIsNotNone(receipt)
                    status = client.run_status(prepared["run_spec"]["run_id"])
                    self.assertIsInstance(status, dict)
                    if restart == 0:
                        process.terminate(); process.wait(timeout=15); process = None
                        log.close()
                bad = deepcopy(run)
                bad["agent"]["implementation"] = {"id":"agents/missing", "version":"1.0.0"}
                with self.assertRaises(ValueError):
                    client.prepare_hub(bad, hub=hub)
            self.assertFalse(list(root.rglob("catalog.json")))
            self.assertFalse(list(root.rglob("locations.json")))
        finally:
            if process is not None:
                process.terminate(); process.wait(timeout=15)
            if log is not None:
                log.close()
            fixture.tearDownClass()
