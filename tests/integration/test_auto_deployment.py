"""Installed deployment acceptance using real Hub/Server/Worker; only LLM is scripted."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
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
        index = json.loads((home / "experiments/config/catalog.json").read_text())
        run = json.loads((home / "experiments/config/run.yaml").read_text())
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
            hub = HubClient(f"http://127.0.0.1:{settings['ports']['hub']}",
                            token=(home / "credentials/client/hub.token").read_text().strip())
            with UEnvClient(f"http://127.0.0.1:{settings['ports']['server']}",
                    token=(home / "credentials/client/server.token").read_text().strip(), index=index) as client:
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

    def test_two_default_samples_have_answers_scores_and_trajectories(self):
        self.exercise(False)

    def test_arithmetic_files_terminal_and_export_use_the_installed_worker(self):
        self.exercise(True)


if __name__ == "__main__":
    unittest.main()
