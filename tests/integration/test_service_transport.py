"""Opt-in HTTP/HTTPS startup and registration using isolated real services.

Set UENV_SERVICE_BIN_DIR and UENV_TRANSPORT_TEST_ADDRESS to a local non-loopback
interface address. No task, model request, systemd service or shared data is used.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import grpc
import yaml
from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deploy.installer.topology import load_cluster, effective_configs
from deploy.installer.tls import certificates
from deploy.installer.content import health, drain


@unittest.skipUnless(os.environ.get("UENV_TRANSPORT_TEST_ADDRESS") and
                     os.environ.get("UENV_SERVICE_BIN_DIR"), "Requires isolated service binaries and interface")
class ServiceTransportIntegration(unittest.TestCase):
    def test_http_and_https_services_register_and_serve_clients(self):
        address = os.environ["UENV_TRANSPORT_TEST_ADDRESS"]
        binaries = Path(os.environ["UENV_SERVICE_BIN_DIR"])
        for mode in ("disabled", "managed"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="uenv-transport-") as temp, ExitStack() as stack:
                directory = Path(temp)
                reservations = []
                for _ in range(4):
                    sock = stack.enter_context(socket.socket())
                    sock.bind((address, 0))
                    reservations.append(sock)
                ports = [s.getsockname()[1] for s in reservations]
                configs = {}
                for role, port in zip(("hub", "server", "worker"), ports):
                    cfg = yaml.safe_load((ROOT / f"deploy/config/{role}.yaml").read_text())
                    role_dir = directory / role
                    role_dir.mkdir()
                    if role == "hub":
                        cfg["server"]["port"] = port
                        cfg["database"]["url"] = f"sqlite://{role_dir}/hub.db"
                        cfg["packages"]["artifact_dir"] = str(role_dir / "artifacts")
                    else:
                        cfg["listen"] = f"127.0.0.1:{port}"
                        cfg["database"] = str(role_dir / "state.db")
                        cfg["files"] = str(role_dir / "files")
                    if role == "server":
                        cfg["metrics"]["listen"] = f"127.0.0.1:{ports[3]}"
                        cfg["metadata"]["python"] = sys.executable
                        cfg["metadata"]["hub"]["cache"] = str(role_dir / "cache")
                    if role == "worker":
                        cfg["components"] = {"datasets": [], "agents": [], "tools": []}
                        cfg["capabilities"] = []
                        cfg["runtime"].update(python=sys.executable, platform_rootfs=str(role_dir / "rootfs"),
                                              session_directory=str(role_dir / "sessions"), process_profiles={})
                        (role_dir / "rootfs").mkdir()
                    path = role_dir / "input.yaml"
                    path.write_text(yaml.safe_dump(cfg))
                    configs[role] = str(path)
                topology = directory / "cluster.yaml"
                topology.write_text(yaml.safe_dump({"name": "smoke", "tls": {"mode": mode}, "hosts": {
                    "node": {"connection": "local", "address": address, "configs": configs}}}))
                cluster = load_cluster(topology, ROOT)
                certificates(cluster, directory / "certificates")
                values = effective_configs(cluster, cluster.nodes[0])
                env = {k: v for k, v in os.environ.items() if not k.startswith(("UENV_HUB_", "UENV_CA_CERT", "UENV_INSTALL_ROOT"))}
                if mode == "managed":
                    env["UENV_CA_CERT"] = str(directory / "certificates/ca.crt")
                processes = []
                def stop():
                    for process in reversed(processes):
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=15)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                stack.callback(stop)
                for role, reservation in zip(("hub", "server", "worker"), reservations):
                    cfg = values[role]
                    if cfg["tls"]:
                        cfg["tls"] = {"certificate": str(directory / f"certificates/node/{role}/certificate.pem"),
                                      "private_key": str(directory / f"certificates/node/{role}/private-key.pem")}
                    path = directory / role / "effective.yaml"
                    path.write_text(yaml.safe_dump(cfg))
                    reservation.close()
                    if role == "server":
                        reservations[3].close()
                    log = stack.enter_context((directory / f"{role}.log").open("w+"))
                    process = subprocess.Popen([str(binaries / f"uenv-{role}"), "--config", str(path)],
                                               stdout=log, stderr=log, env=env, cwd=directory)
                    processes.append(process)
                    endpoint = cfg["endpoint"] if role == "worker" else cluster.endpoint(role)
                    deadline = time.monotonic() + 30
                    while True:
                        if process.poll() is not None:
                            log.seek(0)
                            self.fail(f"{role} exited: {log.read()}")
                        try:
                            with patch.dict(os.environ, env, clear=True):
                                if role == "hub":
                                    HubClient(endpoint, timeout=1).list_datasets()
                                else:
                                    client = UEnvClient(endpoint)
                                    try:
                                        service = "uenv.v1.WorkerService" if role == "worker" else ""
                                        request = b"\x0a" + bytes([len(service)]) + service.encode() if service else b""
                                        response = client.channel.unary_unary("/grpc.health.v1.Health/Check")(request, timeout=1)
                                        self.assertEqual(response, b"\x08\x01")
                                    finally:
                                        client.channel.close()
                            break
                        except (OSError, grpc.RpcError, AssertionError):
                            if time.monotonic() >= deadline:
                                log.seek(0)
                                self.fail(f"{role} did not become ready: {log.read()}")
                            time.sleep(.1)
                self.assertTrue(all(process.poll() is None for process in processes))
                with patch.dict(os.environ, env, clear=True):
                    for role in ("hub", "server"):
                        health(role, {**values[role], "health_endpoint": cluster.endpoint(role)})
                    self.assertEqual(drain(values["worker"], timeout=5), {"drain": "passed"})
