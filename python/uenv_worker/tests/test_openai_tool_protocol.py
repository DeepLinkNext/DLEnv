"""Keep model endpoint protocol separate from text that resembles a tool call."""

from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from uenv.sdk import SchemaRegistry
from uenv.worker.openai_model_provider import OpenAIModelProvider
from uenv.worker.rpc import RpcError


ROOT = Path(__file__).resolve().parents[3]


class OpenAIToolProtocolTests(unittest.TestCase):
    def setUp(self):
        model = json.loads((ROOT / "tests/fixtures/contracts/episodes/gsm8k/run_spec.json").read_text())["model"]
        model["credential_ref"] = ""
        self.binding = dict(name="add", implementation=dict(
            id="tools/add", version="1.0.0", digest="sha256:" + "a" * 64))
        self.parameters = dict(type="object", properties={
            "left": {"type": "integer"}, "right": {"type": "integer"}},
            required=["left", "right"], additionalProperties=False)
        self.provider = OpenAIModelProvider({"add": SimpleNamespace(
            description="Add two integers", input_schema=self.parameters)})
        self.command = dict(model=model, generation_id="generation-1", seed=1,
            tools=[self.binding], remaining_timeout_ms=1000,
            messages=[dict(role="user", content=[dict(kind="text", text="Use add for 137 + 29")])])

    def invoke(self, message, reason="stop"):
        data = dict(model=self.command["model"]["model_id"],
            choices=[dict(message=message, finish_reason=reason)],
            usage=dict(completion_tokens=38))
        with patch("uenv.worker.openai_model_provider.urlopen",
                   return_value=io.BytesIO(json.dumps(data).encode())) as send:
            result = self.provider.generate(self.command)
        SchemaRegistry.bundled().validate("GenerationEvent", result)
        return result, json.loads(send.call_args.args[0].data)

    def test_markdown_and_xml_text_do_not_authorize_tool_execution(self):
        # The first response reproduces the real acceptance endpoint's output.
        call = '{"name":"add","arguments":{"left":137,"right":29}}'
        for content in ("```json\n" + call + "\n```", "<tool_call>" + call + "</tool_call>"):
            with self.subTest(content=content):
                result, body = self.invoke(dict(content=content, tool_calls=[]))
                self.assertEqual(result["response"], [dict(kind="text", text=content)])
                self.assertNotIn("tool_calls", result)
                self.assertEqual(body["tools"][0]["function"]["parameters"], self.parameters)

    def test_native_call_and_tool_result_round_trip_keeps_id_and_arguments(self):
        result, _ = self.invoke(dict(content=None, tool_calls=[dict(
            id="call-add-1", type="function", function=dict(name="add",
            arguments='{"left":137,"right":29}'))]), "tool_calls")
        call = result["tool_calls"][0]
        self.assertEqual(call["arguments"], dict(left=137, right=29))
        self.assertEqual(call["implementation"], self.binding["implementation"])
        self.assertEqual(call["tool_call_id"], "call-add-1")
        self.command["messages"].extend([
            dict(role="assistant", content=[], tool_calls=[deepcopy(call)]),
            dict(role="tool", tool_call_id=call["tool_call_id"],
                 content=[dict(kind="text", text="166")]),
        ])
        self.command["generation_id"] = "generation-2"
        final, body = self.invoke(dict(content="166"))
        wire_call = body["messages"][-2]["tool_calls"][0]
        self.assertEqual(wire_call["id"], "call-add-1")
        self.assertEqual(json.loads(wire_call["function"]["arguments"]), dict(left=137, right=29))
        self.assertEqual(body["messages"][-1]["tool_call_id"], "call-add-1")
        self.assertEqual(final["response"], [dict(kind="text", text="166")])

    def test_forced_native_call_with_stop_is_normalized_but_incomplete_calls_are_not_executable(self):
        # vLLM 0.9.0 uses stop for named/required calls, unlike its auto parser.
        message = dict(content="", tool_calls=[dict(
            id="forced-add-1", type="function", function=dict(name="add",
            arguments='{"left":137,"right":29}'))])
        result, _ = self.invoke(message, "stop")
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(result["tool_calls"][0]["arguments"], dict(left=137, right=29))
        self.assertEqual(result["tool_calls"][0]["tool_call_id"], "forced-add-1")
        for reason in ("length", "cancelled", "error"):
            with self.subTest(reason=reason):
                incomplete, _ = self.invoke(message, reason)
                self.assertEqual(incomplete["finish_reason"], reason)
                self.assertNotIn("tool_calls", incomplete)
                if reason == "length":
                    self.assertEqual(incomplete["raw_response"]["choices"][0]["message"], message)
                else:
                    self.assertNotIn("raw_response", incomplete)

    @unittest.skipUnless(shutil.which("openssl"), "real TLS test requires openssl")
    def test_deployment_ca_is_trusted_and_other_ca_is_rejected(self):
        # Exercise urllib and hostname/certificate verification, not a mocked
        # SSLContext: a trainer's private HTTPS gateway needs the same CA that
        # the SDK uses, while unrelated certificates must still be rejected.
        response = json.dumps(dict(model=self.command["model"]["model_id"],
            choices=[dict(message=dict(content="166"), finish_reason="stop")],
            usage=dict(completion_tokens=1))).encode()
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(response)
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("trusted", "other"):
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(root / (name + ".key")),
                    "-out", str(root / (name + ".crt"))], check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(root / "trusted.crt", root / "trusted.key")
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.command["model"]["endpoint"] = f"https://localhost:{server.server_port}/v1"
            try:
                with patch.dict(os.environ, UENV_CA_CERT=str(root / "trusted.crt")):
                    result = self.provider.generate(self.command)
                    self.assertEqual(result["response"], [dict(kind="text", text="166")])
                with patch.dict(os.environ, UENV_CA_CERT=str(root / "other.crt")):
                    with self.assertRaisesRegex(RpcError, "MODEL_TRANSPORT_ERROR"):
                        self.provider.generate(self.command)
                self.assertEqual(len(calls), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
