"""Real service startup, registration and drain from installed relative YAML.

Uses an empty component catalog: this verifies service config/lifecycle,
not task execution or sandbox readiness. No system services are installed.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import deploy_local as deploy


def http_json(url):
    import urllib.request
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


@unittest.skipUnless(os.environ.get("UENV_SERVICE_BIN_DIR"), "Requires built service binaries")
class InstallationConfigurationTests(unittest.TestCase):
    def test_three_services_read_installed_yaml_from_unrelated_cwd(self):
        binaries = Path(os.environ["UENV_SERVICE_BIN_DIR"])
        with tempfile.TemporaryDirectory(prefix="uenv-config-services-") as temporary, ExitStack() as stack:
            base = Path(temporary)
            home, generation = base / "installation", base / "installation/generations/test"
            configs = base / "authored"
            shutil.copytree(ROOT / "deploy/config", configs)
            listeners = [stack.enter_context(socket.socket()) for _ in range(4)]
            for listener in listeners:
                listener.bind(("127.0.0.1", 0))
            ports = dict(zip(("server", "worker", "hub", "metrics"), (s.getsockname()[1] for s in listeners)))
            values = {role: yaml.safe_load((configs / (role + ".yaml")).read_text()) for role in ("server", "worker", "hub")}
            values["server"]["listen"] = f"127.0.0.1:{ports['server']}"
            values["server"]["metrics"]["listen"] = f"127.0.0.1:{ports['metrics']}"
            values["worker"].update(listen=f"127.0.0.1:{ports['worker']}", endpoint=f"http://127.0.0.1:{ports['worker']}",
                                    server_endpoint=f"http://127.0.0.1:{ports['server']}")
            values["hub"]["server"]["port"] = ports["hub"]
            # This catalog advertises no execution backend; no task drivers are installed.
            values["worker"]["runtime"]["process_profiles"] = {}
            values["worker"]["components"] = {}
            values["worker"]["runtime"]["python"] = sys.executable
            values["server"]["metadata"]["python"] = sys.executable
            values["server"]["metadata"]["worker_program"] = str(binaries / "uenv-worker")
            values["server"]["metadata"]["hub"]["endpoint"] = f"http://127.0.0.1:{ports['hub']}"
            for role, config in values.items():
                (configs / (role + ".yaml")).write_text("# Preserved installation input\n" + yaml.safe_dump(config, sort_keys=False))
            settings = {"mode": "local", "hub_endpoint": "", "config_dir": str(configs)}
            actual_content = deploy.content
            def content(release, operation, request):
                if operation == "assemble":
                    return {"components": []}
                return actual_content(release, operation, request)
            identities = {role: (os.getuid(), os.getgid()) for role in values}
            with patch.object(deploy, "content", side_effect=content):
                deploy.build_configuration(home, ROOT, generation, settings, identities)
            (generation / "rootfs").mkdir()
            deploy.switch_link(home / "config", generation / "config")
            deploy.switch_link(home / "current", ROOT)
            env = {k: v for k, v in os.environ.items() if not k.startswith("UENV_HUB_")}
            env["UENV_INSTALL_ROOT"] = str(home)
            processes, logs = [], []
            try:
                for listener in listeners:
                    listener.close()
                for role in ("hub", "server", "worker"):
                    path = home / "config" / (role + ".yaml")
                    self.assertEqual(path.read_bytes(), (configs / path.name).read_bytes())
                    log = stack.enter_context((base / (role + ".log")).open("w+"))
                    logs.append(log)
                    command = [str(binaries / ("uenv-" + role)), "--config", str(path)]
                    # The pre-activation probe uses stdin through the same typed loader.
                    if role == "worker":
                        command[-1] = "-"
                    process = subprocess.Popen(command, cwd="/", env=env, stdout=log, stderr=log,
                                               stdin=subprocess.PIPE if role == "worker" else subprocess.DEVNULL)
                    processes.append(process)
                    if role == "worker":
                        process.stdin.write(path.read_bytes())
                        process.stdin.close()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    try:
                        rows = http_json(f"http://127.0.0.1:{ports['metrics']}/workers")
                        if rows and rows[0].get("heartbeat"):
                            break
                    except OSError:
                        pass
                    if any(p.poll() is not None for p in processes):
                        self.fail("Service exited: " + "\n".join(Path(log.name).read_text() for log in logs))
                    time.sleep(0.1)
                else:
                    self.fail("Worker did not register")
                subprocess.run([str(binaries / "uenv-worker"), "--config", str(home / "config/worker.yaml"), "--check-health"],
                               cwd="/", env=env, check=True, timeout=10, capture_output=True)
                self.assertTrue(http_json(f"http://127.0.0.1:{ports['hub']}/healthz"))
                actual_content(ROOT, "drain", {"config": str(home / "config/worker.yaml"), "installation_root": str(home), "timeout": 10})
                for role in values:
                    self.assertTrue((home / "state" / role / (role + ".db")).is_file())
                self.assertFalse((base / "server.db").exists())
            finally:
                for process in reversed(processes):
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
