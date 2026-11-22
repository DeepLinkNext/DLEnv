"""Installed deployment acceptance using real Hub/Server/Worker; only LLM is scripted."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import yaml
import os
from pathlib import Path
import tempfile
import threading
import unittest

from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient
from uenv.sdk.data_preparation import artifact_references


@unittest.skipUnless(os.environ.get("UENV_DEPLOYMENT_TEST_HOME"), "Requires a separately installed test deployment")
class InstalledDeploymentTests(unittest.TestCase):
    def test_installed_entry_uses_owned_python_and_needs_no_client_environment(self):
        import subprocess
        home = Path(os.environ["UENV_DEPLOYMENT_TEST_HOME"])
        release = (home / "current").resolve()
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("UENV_") and key not in {"PYTHONPATH", "PYTHONHOME"}}
        base = subprocess.check_output([str(release / "venv/bin/python"), "-I", "-c",
            "import sys; print(sys.base_prefix)"], env=environment, text=True).strip()
        self.assertEqual(Path(base).resolve(), release / "runtime/python")
        # Exercise the installed node checker used by the cluster coordinator.
        result = subprocess.run(["bash", str(home / "current/install.sh"),
            "--prefix", str(home), "--action", "check", "--json"],
            env=environment, capture_output=True, text=True, timeout=120, check=True)
        self.assertEqual(json.loads(result.stdout)["worker_registration"], "passed")

    def test_worker_probe_rejects_a_verified_package_that_cannot_load_in_sandbox(self):
        import shutil
        import subprocess
        import sys
        from uenv.sdk.component_registry import install_components, installed_components
        from uenv.sdk.package_release import build_release
        root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root))
        from deploy.installer.node import control_resources, probe_configuration
        home = Path(os.environ["UENV_DEPLOYMENT_TEST_HOME"])
        state = json.loads((home / "deployment-state.json").read_text())
        release = Path(state["active"]["release"])
        with tempfile.TemporaryDirectory(prefix="uenv-probe-invalid-") as temporary:
            directory = Path(temporary)
            source = directory / "agent"
            shutil.copytree(root / "packages/agents/plain_agent", source)
            declaration = yaml.safe_load((source / "agent.yaml").read_text())
            old_version = declaration["version"]
            declaration["version"] = "1.0.999"
            (source / "agent.yaml").write_text(yaml.safe_dump(declaration))
            project = source / "pyproject.toml"
            project.write_text(project.read_text().replace(f'version = "{old_version}"', 'version = "1.0.999"'))
            # Valid wheel and manifest; fail only in the role interpreter.
            (source / "src/uenv_plain_agent/__init__.py").write_text(
                "import sys\nif sys.executable.startswith('/opt/uenv/runtime/'):\n"
                "    raise ImportError('probe-fixture-role-unavailable')\n")
            bundle = directory / "release"
            component = build_release(source, bundle)
            config = json.loads(probe_configuration(home, release,
                Path(state["active"]["generation"]), {**state["settings"], "config_dir":str(home / "config")}))
            config["components"] = {"agents":[{**component, "source":str(bundle)}], "tools":[], "datasets":[]}
            install_components(config["components"], config["runtime"]["platform_rootfs"])
            rootfs = Path(config["runtime"]["platform_rootfs"]).resolve()
            prepared = installed_components(config["components"], rootfs, {})
            installed = rootfs / prepared["packages"][0]["directory"].lstrip("/")
            self.assertTrue(installed.resolve().is_relative_to(rootfs / "packages"))
            try:
                result = subprocess.run(["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                    "--property=Delegate=cpu memory pids io", "--setenv=UENV_INSTALL_ROOT=" + str(home),
                    str(release / "bin/uenv-worker"), "--config", "-", "--delegate-cgroup",
                    json.dumps(control_resources(release, {"worker_capacity": config["capacity"],
                                                         "resource_capacity": config["resource_capacity"]})), "--probe-runtime"], input=json.dumps(config),
                    text=True, capture_output=True, timeout=240)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("COMPONENT_ROLE_LOAD_FAILED", result.stderr)
                self.assertIn("probe-fixture-role-unavailable", result.stderr)
            finally:
                shutil.rmtree(installed)

    @unittest.skipIf(os.environ.get("UENV_DEPLOYMENT_TEST_RUN"), "Task components already prepared")
    def test_services_ready_without_task_data(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from deploy.installer.node import check_services
        home = Path(os.environ["UENV_DEPLOYMENT_TEST_HOME"])
        state = json.loads((home / "deployment-state.json").read_text())
        self.assertEqual(check_services(home, state)["worker_registration"], "passed")
        self.assertFalse((home / "experiments").exists())
        worker = yaml.safe_load((home / "config/worker.yaml").read_text())
        self.assertEqual(worker["components"]["datasets"], [])
        rootfs = home / worker["runtime"]["platform_rootfs"]
        self.assertFalse(any((rootfs / "datasets").glob("*/dataset-release.json")))
        release = Path(state["active"]["release"])
        self.assertEqual({p.name for p in (release / "defaults").iterdir()},
                         {"plain", "arithmetic", "workspace"})
        hub = HubClient(f"http://127.0.0.1:{state['settings']['ports']['hub']}")
        self.assertEqual(hub.list_datasets()["datasets"], [])

    def assert_tool_results(self, events):
        calls = {event["payload"]["tool_call_id"]: event["payload"]["name"]
                 for event in events if event["kind"] == "tool_call"}
        results = {calls[event["payload"]["tool_call_id"]]: event["payload"]
                   for event in events if event["kind"] == "tool_result"}
        self.assertEqual(set(results), {"add", "write_file", "read_file", "terminal", "export_file"})
        self.assertTrue(all(value["status"] == "ok" and not value["output_truncated"] for value in results.values()))
        for name in ("add", "read_file"):
            self.assertEqual(results[name]["observation"]["content"], [{"kind": "text", "text": "5"}])
        terminal = json.loads(results["terminal"]["observation"]["content"][0]["text"])
        self.assertEqual(terminal, {"exit_code": 0, "stdout": "5", "stderr": ""})

    def exercise(self, tools):
        home = Path(os.environ["UENV_DEPLOYMENT_TEST_HOME"])
        state = json.loads((home / "deployment-state.json").read_text())
        settings = state["settings"]
        from uenv.sdk.component_registry import Publications, selection_catalog
        hub = HubClient(f"http://127.0.0.1:{settings['ports']['hub']}")
        worker = yaml.safe_load((home / "config/worker.yaml").read_text())
        index = selection_catalog(Publications(hub), worker["components"], {})
        run = yaml.safe_load((Path(os.environ["UENV_DEPLOYMENT_TEST_RUN"])).read_text())
        # Integration hosts can have expensive namespace setup; preserve the
        # same isolation/resource constraints while allowing an explicit budget.
        timeout = int(os.environ.get("UENV_DEPLOYMENT_TEST_TIMEOUT", "600"))
        run["limits"]["total_timeout_ms"] = timeout * 1000
        calls = [
            ("add", {"left": 2, "right": 3}),
            ("write_file", {"path": "answer.txt", "content": "5"}),
            ("read_file", {"path": "answer.txt"}),
            ("terminal", {"argv": ["/bin/sh", "-c", "cat answer.txt"], "cwd": "."}),
            ("export_file", {"path": "answer.txt", "media_type": "text/plain"}),
        ]
        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                completed = sum(message["role"] == "tool" for message in request["messages"])
                answer = "3" if "7 - 4" in json.dumps(request["messages"], ensure_ascii=False) else "5"
                message = {"role": "assistant", "content": "#### " + answer}
                reason = "stop"
                if tools and completed < len(calls):
                    name, arguments = calls[completed]
                    message = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "call-" + str(completed), "type": "function",
                         "function": {"name": name, "arguments": json.dumps(arguments)}}]}
                    reason = "tool_calls"
                body = json.dumps({"id": "scripted-deployment-check", "model": request["model"],
                    "choices": [{"index": 0, "message": message, "finish_reason": reason}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run["model"].update(endpoint=f"http://127.0.0.1:{server.server_port}/v1", model_id="scripted-protocol-check")
            if tools:
                run["tools"] = [{"name": name, "implementation": next(c["component"] for c in index["components"]
                    if "tool" in c["roles"] and c["component"]["id"].endswith('/' + name)), "config": {}}
                    for name, _ in calls]
                run["limits"].update(max_generations=6, max_tool_calls=5, max_total_output_tokens=6144)
                run["dataset"]["sample_ids"] = ["demo-1"]
            else:
                self.assertEqual(run["tools"], [])
            hub = HubClient(f"http://127.0.0.1:{settings['ports']['hub']}")
            with UEnvClient(f"http://127.0.0.1:{settings['ports']['server']}") as client:
                prepared = client.prepare_hub(deepcopy(run), hub=hub, seed=0)
                reports = home / "acceptance"
                reports.mkdir(exist_ok=True)
                directory = Path(tempfile.mkdtemp(prefix="tools-" if tools else "default-", dir=reports))
                output = directory / "results.jsonl"
                summary = client.evaluate_prepared(prepared, batch_size=1, output=output, timeout=timeout + 30)
                (directory / "summary.json").write_text(json.dumps(summary, indent=2))
                results = [json.loads(line) for line in output.read_text().splitlines()]
                self.assertEqual(summary["exit_code"], 0, results)
                self.assertEqual(len(results), 1 if tools else 2)
                self.assertEqual(summary["mean_reward"], 1.0, results)
                for result in results:
                    self.assertEqual(result["score"]["status"], "ok")
                    manifest, events = client.load_trajectory(result)
                    (directory / (result["episode_id"] + ".trajectory.json")).write_text(json.dumps({"manifest": manifest, "events": events}))
                    self.assertEqual(manifest["trajectory_status"], "final_complete")
                    self.assertTrue(events)
                    self.assertEqual(result["usage"]["tool_call_count"], 5 if tools else 0)
                    if tools:
                        self.assert_tool_results(events)
                        references = list(artifact_references(events))
                        self.assertTrue(any(client.read_result_file(result, ref) == b"5" for ref in references))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @unittest.skipUnless(os.environ.get("UENV_DEPLOYMENT_TEST_RUN"), "Prepare test data and component explicitly")
    def test_two_fixture_samples_have_answers_scores_and_trajectories(self):
        self.exercise(False)

    @unittest.skipUnless(os.environ.get("UENV_DEPLOYMENT_TEST_RUN"), "Prepare test data and component explicitly")
    def test_arithmetic_files_terminal_and_export_use_the_installed_worker(self):
        self.exercise(True)


if __name__ == "__main__":
    unittest.main()
