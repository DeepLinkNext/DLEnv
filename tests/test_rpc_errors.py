"""Third-party exceptions must not corrupt the private RPC error contract."""
import contextlib
import asyncio
import io
import json
import socket
import unittest
import tempfile
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from unittest.mock import patch
from uenv.sdk import AgentRuntimeError
from uenv.sdk.errors import RpcError
from uenv.worker.agent_context import WorkerAgentContext
from uenv.worker.rpc import RpcPeer
from uenv.worker.openai_model_provider import OpenAIModelProvider
from pathlib import Path
from uenv.worker.task_host import check_workspace, main as task_host_main


class StartupProbeTests(unittest.TestCase):
    def test_actual_workspace_identity_must_match(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / ".uenv-mount-owner"
            for content in (None, b"another-task", b"attempt-1-extra"):
                if content is not None:
                    marker.write_bytes(content)
                with self.assertRaises(RpcError) as failure:
                    check_workspace("attempt-1", directory)
                self.assertEqual(failure.exception.code, "BACKEND_WORKSPACE_NOT_VISIBLE")
            marker.write_bytes(b"attempt-1")
            self.assertEqual(check_workspace("attempt-1", directory), "attempt-1")

    def test_startup_uses_existing_framing_and_rejects_wrong_request(self):
        for message in ([1], {"jsonrpc": "2.0", "id": "1", "method": "agent.run"}):
            with self.subTest(message=message):
                peer = RpcPeer(io.BytesIO((json.dumps(message) + "\n").encode()), io.BytesIO(), start=False)
                try:
                    with self.assertRaises(RpcError):
                        peer.serve_startup("host.workspace_probe", lambda _: self.fail("unexpected dispatch"))
                    self.assertFalse(peer.handlers)
                finally:
                    peer.close()

    def test_package_loading_occurs_only_after_workspace_check_succeeds(self):
        request = {"jsonrpc": "2.0", "id": "rust:1", "method": "host.workspace_probe", "params": {}}
        for valid in (False, True):
            output = io.BytesIO()
            events = []
            def check(expected):
                self.assertEqual(expected, "attempt-1")
                events.append("checked")
                if not valid:
                    raise RpcError("BACKEND_WORKSPACE_NOT_VISIBLE")
                return expected
            def factory():
                self.assertEqual(json.loads(output.getvalue())["result"], "attempt-1")
                events.append("loaded")
                return SimpleNamespace(bind=lambda peer: {}, close=lambda: events.append("closed"))
            with self.subTest(valid=valid), patch("sys.argv", ["task_host", "uenv.worker.bootstrap:create_agent"]), \
                 patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO((json.dumps(request)+"\n").encode()))), \
                 patch("sys.stdout", SimpleNamespace(buffer=output)), \
                 patch.dict("os.environ", {"UENV_BOOTSTRAP": json.dumps({"workspace_session_id": "attempt-1"})}), \
                 patch("uenv.worker.task_host.check_workspace", side_effect=check), \
                 patch("uenv.worker.task_host.importlib.import_module", return_value=SimpleNamespace(create_agent=factory)) as imports, \
                 contextlib.redirect_stderr(io.StringIO()):
                if valid:
                    task_host_main()
                    self.assertEqual(events, ["checked", "loaded", "closed"])
                else:
                    with self.assertRaises(RpcError):
                        task_host_main()
                    imports.assert_not_called()
                    self.assertEqual(json.loads(output.getvalue())["error"]["data"]["code"], "BACKEND_WORKSPACE_NOT_VISIBLE")


class RpcErrorTests(unittest.TestCase):
    def test_exception_code_is_a_safe_string_and_channel_remains_usable(self):
        errors = [
            (HTTPError("https://private", 502, "secret", {}, None), "COMPONENT_CALL_FAILED"),
            (RpcError("MODEL_HTTP_ERROR_502"), "MODEL_HTTP_ERROR_502"),
            (RpcError(502), "COMPONENT_CALL_FAILED"),
            (ValueError("secret"), "COMPONENT_CALL_FAILED"),
            (AgentRuntimeError({"code": "TOOL_NOT_SELECTED", "message": "secret"}), "TOOL_NOT_SELECTED"),
            (AgentRuntimeError({"code": 502}), "COMPONENT_CALL_FAILED"),
            (AgentRuntimeError({"code": ""}), "COMPONENT_CALL_FAILED"),
        ]
        for error, expected in errors:
            with self.subTest(error=type(error).__name__):
                output = io.BytesIO()
                def fail(params):
                    raise error
                peer = RpcPeer(io.BytesIO(), output, {"fail": fail, "ok": lambda _: 7}, start=False)
                try:
                    diagnostic = io.StringIO()
                    with contextlib.redirect_stderr(diagnostic):
                        peer._dispatch({"id": "1", "method": "fail"})
                    peer._dispatch({"id": "2", "method": "ok"})
                    failure, success = map(json.loads, output.getvalue().splitlines())
                    self.assertEqual(failure["error"]["data"]["code"], expected)
                    self.assertEqual(success["result"], 7)
                    self.assertNotIn("secret", output.getvalue().decode() + diagnostic.getvalue())
                    self.assertNotIn("private", output.getvalue().decode())
                finally:
                    peer.close()

    def test_nested_agent_callback_preserves_worker_error_code(self):
        with contextlib.ExitStack() as stack:
            worker_socket, agent_socket = socket.socketpair()
            for connection in (worker_socket, agent_socket):
                stack.enter_context(connection)
            worker_stream = stack.enter_context(worker_socket.makefile("rwb", buffering=0))
            agent_stream = stack.enter_context(agent_socket.makefile("rwb", buffering=0))
            worker = RpcPeer(worker_stream, worker_stream, start=False)
            agent = RpcPeer(agent_stream, agent_stream, start=False)
            context = WorkerAgentContext(agent, None, [])

            def generate(_):
                raise RpcError("TOOL_NOT_SELECTED")

            worker.handlers["generate"] = generate
            agent.handlers.update({
                "agent.run": lambda _: asyncio.run(context.generate([])),
                "ok": lambda _: 7,
            })
            worker.start()
            agent.start()
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(RpcError) as failure:
                        worker.request("agent.run", {}, timeout=5)
                self.assertEqual(failure.exception.code, "TOOL_NOT_SELECTED")
                self.assertEqual(worker.request("ok", {}, timeout=5), 7)
            finally:
                worker.close()
                agent.close()
                worker_socket.shutdown(socket.SHUT_RDWR)
                agent_socket.shutdown(socket.SHUT_RDWR)
                worker.wait()
                agent.wait()

    def test_model_transport_errors_are_classified_without_retries(self):
        root = Path(__file__).resolve().parents[1]
        model = json.loads((root / "tests/fixtures/contracts/episodes/gsm8k/run_spec.json").read_text())["model"]
        model["credential_ref"] = ""
        command = dict(model=model, generation_id="g", messages=[dict(role="user", content=[dict(kind="text", text="test")])], tools=[], seed=1, remaining_timeout_ms=1000)
        for error, code in [(HTTPError("https://private", 429, "secret", {}, None), "MODEL_HTTP_ERROR_429"),
                            (URLError("secret"), "MODEL_TRANSPORT_ERROR"), (TimeoutError("secret"), "MODEL_REQUEST_TIMEOUT")]:
            with self.subTest(code=code), patch("uenv.worker.openai_model_provider.urlopen", side_effect=error) as call:
                with self.assertRaises(RpcError) as failure:
                    OpenAIModelProvider({}).generate(command)
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(call.call_count, 1)
