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
from urllib.error import HTTPError, URLError

from uenv.sdk import SchemaRegistry
from uenv.worker.openai_model_provider import OpenAIModelProvider, retry_after_ms
from uenv.worker.rpc import RpcError


ROOT = Path(__file__).resolve().parents[3]


class RetryAfterTests(unittest.TestCase):
    def test_delta_seconds_and_http_date_are_supported(self):
        self.assertEqual(retry_after_ms({"Retry-After": "3"}, now=0), 3000)
        self.assertEqual(
            retry_after_ms(
                {"Retry-After": "Thu, 01 Jan 1970 00:00:03 GMT"}, now=0
            ),
            3000,
        )

    def test_expired_dates_clamp_to_zero_and_invalid_values_fall_back(self):
        self.assertEqual(
            retry_after_ms(
                {"Retry-After": "Wed, 31 Dec 1969 23:59:59 GMT"}, now=0
            ),
            0,
        )
        for headers in (
            None,
            {},
            {"Retry-After": ""},
            {"Retry-After": "soon"},
            {"Retry-After": "-1"},
            {"Retry-After": "Thu, 01 Jan 1970 00:00:03"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(retry_after_ms(headers, now=0), 1000)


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
            tools=[self.binding], remaining_timeout_ms=5000,
            messages=[dict(role="user", content=[dict(kind="text", text="Use add for 137 + 29")])])

    def invoke(self, message, reason="stop"):
        data = dict(model=self.command["model"]["model_id"],
            choices=[dict(message=message, finish_reason=reason)],
            usage=dict(completion_tokens=38))
        with patch("uenv.worker.openai_model_provider.open_model_request",
                   return_value=io.BytesIO(json.dumps(data).encode())) as send:
            result = self.provider.generate(self.command)
        SchemaRegistry.bundled().validate("GenerationEvent", result)
        return result, json.loads(send.call_args.args[0].data)

    def tokenize_command(self):
        self.command["model"]["endpoint"] = "https://model.example/v1"
        self.command["model"]["generation"]["max_output_tokens"] = 10
        self.command["model"]["tokenization"] = {"provider":"vllm","endpoint":"https://model.example/tokenize"}

    def test_registered_model_requests_permit_and_releases_only_after_complete_response(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.provider.acquire_permit = lambda request: {"granted": True, "permit_id": "permit-1"}
        released = []
        self.provider.release_permit = released.append
        generated = {"model":self.command["model"]["model_id"],"choices":[{"message":{"content":"answer"},"finish_reason":"stop"}],"usage":{"completion_tokens":1}}
        with patch("uenv.worker.openai_model_provider.open_model_request", return_value=io.BytesIO(json.dumps(generated).encode())) as send:
            self.provider.generate(self.command)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(released, [{"service_id":"shared-models","request_id":"generation-1","permit_id":"permit-1","outcome":"completed"}])

    def test_registered_model_does_not_post_without_permit(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.command["remaining_timeout_ms"] = 1050
        self.provider.acquire_permit = lambda request: {"granted": False, "retry_after_ms": 1000}
        self.provider.release_permit = lambda request: self.fail("unknown outcome must retain permit until TTL")
        with patch("uenv.worker.openai_model_provider.open_model_request") as send:
            with self.assertRaisesRegex(RpcError, "^MODEL_ADMISSION_DEADLINE$"):
                self.provider.generate(self.command)
            send.assert_not_called()

    def test_unknown_transport_result_keeps_permit_for_ttl_recovery(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.provider.acquire_permit = lambda request: {"granted": True, "permit_id": "permit-1"}
        self.provider.release_permit = lambda request: self.fail("unknown result must retain permit")
        with patch("uenv.worker.openai_model_provider.open_model_request", side_effect=URLError("connection reset")):
            with self.assertRaisesRegex(RpcError, "^MODEL_TRANSPORT_ERROR$"):
                self.provider.generate(self.command)

    def test_model_http_timeout_keeps_permit_for_ttl_recovery(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.provider.acquire_permit = lambda request: {"granted": True, "permit_id": "permit-1"}
        self.provider.release_permit = lambda request: self.fail("timed out response has unknown outcome")
        with patch("uenv.worker.openai_model_provider.open_model_request", side_effect=TimeoutError()) as send:
            with self.assertRaisesRegex(RpcError, "^MODEL_REQUEST_TIMEOUT$"):
                self.provider.generate(self.command)
        timeout = send.call_args.kwargs["timeout"]
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 4.0)

    def test_complete_rate_limit_response_releases_permit_and_reports_cooldown(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.provider.acquire_permit = lambda request: {"granted": True, "permit_id": "permit-1"}
        released = []
        self.provider.release_permit = released.append
        response = HTTPError("https://model.example/v1/chat/completions", 429, "Too Many Requests", {"Retry-After":"3"}, io.BytesIO(b'{"error":"busy"}'))
        with patch("uenv.worker.openai_model_provider.open_model_request", side_effect=response):
            with self.assertRaisesRegex(RpcError, "^MODEL_HTTP_ERROR_429$"):
                self.provider.generate(self.command)
        self.assertEqual(released, [{"service_id":"shared-models","request_id":"generation-1","permit_id":"permit-1","outcome":"known_rejected","capacity_signal":"rate_limited","retry_after_ms":3000}])

    def test_real_tokenizer_body_shares_normalized_input_and_model_credentials(self):
        self.tokenize_command()
        self.command["model"]["credential_ref"]="test-reference"
        self.provider.resolve_credential=lambda ref:"test-credential"
        facts={"count":12,"max_model_len":32,"tokens":list(range(12))}
        generated={"model":self.command["model"]["model_id"],"choices":[{"message":{"content":"answer"},"finish_reason":"stop"}],"usage":{"completion_tokens":1,"prompt_tokens":12}}
        with patch("uenv.worker.openai_model_provider.open_model_request",side_effect=[io.BytesIO(json.dumps(facts).encode()),io.BytesIO(json.dumps(generated).encode())]) as send:
            result=self.provider.generate(self.command)
        self.assertEqual(send.call_count,2)
        first,second=[call.args[0] for call in send.call_args_list]
        self.assertEqual(first.full_url,"https://model.example/tokenize")
        self.assertEqual(second.full_url,"https://model.example/v1/chat/completions")
        tokenize,chat=json.loads(first.data),json.loads(second.data)
        for key in ("model","messages","tools"):self.assertEqual(tokenize[key],chat[key])
        self.assertFalse(tokenize["return_token_strs"])
        self.assertNotIn("max_tokens",tokenize)
        self.assertEqual(first.get_header("Authorization"),second.get_header("Authorization"))
        self.assertEqual(result["input_token_count"],12)
        self.assertLessEqual(send.call_args_list[1].kwargs["timeout"],send.call_args_list[0].kwargs["timeout"])

    def test_only_valid_preflight_overflow_is_typed_unstarted_and_never_generates(self):
        self.tokenize_command()
        for count in (23,32,33):
            with self.subTest(count=count),patch("uenv.worker.openai_model_provider.open_model_request",return_value=io.BytesIO(json.dumps({"count":count,"max_model_len":32,"tokens":list(range(count))}).encode())) as send:
                with self.assertRaisesRegex(RpcError,"^MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED$"):self.provider.generate(self.command)
                self.assertEqual(send.call_count,1)

    def test_tokenizer_does_not_estimate_usage_or_accept_invalid_token_facts(self):
        self.tokenize_command()
        for changes in ({"count":True},{"count":-1},{"count":1.5},{"count":3},{"max_model_len":True},{"max_model_len":0},{"tokens":[True,1]},{"tokens":[-1,1]},{"tokens":None}):
            facts={"count":2,"max_model_len":32,"tokens":[0,1],**changes}
            with self.subTest(changes=changes),patch("uenv.worker.openai_model_provider.open_model_request",return_value=io.BytesIO(json.dumps(facts).encode())) as send:
                with self.assertRaisesRegex(RpcError,"^MODEL_TOKENIZATION_RESPONSE_INVALID$"):self.provider.generate(self.command)
                self.assertEqual(send.call_count,1)

    def test_tokenizer_http_400_disconnect_and_malformed_body_are_not_context_refusals(self):
        from urllib.error import HTTPError,URLError
        self.tokenize_command()
        for cause,expected in [(HTTPError("https://model.example/tokenize",400,"bad",{},io.BytesIO(b'{"error":{"message":"maximum context exceeded"}}')),"MODEL_TOKENIZATION_HTTP_ERROR_400"),(URLError("lost response"),"MODEL_TOKENIZATION_TRANSPORT_ERROR"),(TimeoutError(),"MODEL_REQUEST_TIMEOUT")]:
            with self.subTest(expected=expected),patch("uenv.worker.openai_model_provider.open_model_request",side_effect=cause) as send:
                with self.assertRaisesRegex(RpcError,"^"+expected+"$"):self.provider.generate(self.command)
                self.assertEqual(send.call_count,1)
        with patch("uenv.worker.openai_model_provider.open_model_request",return_value=io.BytesIO(b"not-json")):
            with self.assertRaisesRegex(RpcError,"^MODEL_TOKENIZATION_RESPONSE_INVALID$"):self.provider.generate(self.command)

    def test_tokenization_rejects_another_origin_or_unsupported_protocol_before_any_http(self):
        self.tokenize_command()
        for config in ({"provider":"guess","endpoint":"https://model.example/tokenize"},{"provider":"vllm","endpoint":"https://other.example/tokenize"},{"provider":"vllm","endpoint":"http://model.example/tokenize"},{"provider":"vllm","endpoint":"https://credential@model.example/tokenize"},{"provider":"vllm","endpoint":"https://model.example/tokenize#fragment"}):
            self.command["model"]["tokenization"]=config
            with self.subTest(config=config),patch("uenv.worker.openai_model_provider.open_model_request") as send:
                with self.assertRaisesRegex(RpcError,"^MODEL_TOKENIZATION_CONFIG_INVALID$"):self.provider.generate(self.command)
                send.assert_not_called()

    def test_registered_model_deadline_shorter_than_admission_margin_never_acquires_or_posts(self):
        self.command["model"]["model_service_id"] = "shared-models"
        self.command["remaining_timeout_ms"] = 1000
        self.provider.acquire_permit = lambda request: self.fail("deadline must be checked before permit RPC")
        with patch("uenv.worker.openai_model_provider.open_model_request") as send:
            with self.assertRaisesRegex(RpcError, "^MODEL_REQUEST_TIMEOUT$"):
                self.provider.generate(self.command)
            send.assert_not_called()

    def test_summary_preflight_omits_tools_and_legacy_does_not_guess_tokenizer_endpoint(self):
        self.tokenize_command();self.command["tools"]=[];self.command["enable_tools"]=False
        facts={"count":12,"max_model_len":32,"tokens":list(range(12))}
        generated={"choices":[{"message":{"content":"summary"},"finish_reason":"stop"}],"usage":{"completion_tokens":1}}
        with patch("uenv.worker.openai_model_provider.open_model_request",side_effect=[io.BytesIO(json.dumps(facts).encode()),io.BytesIO(json.dumps(generated).encode())]) as send:
            result=self.provider.generate(self.command)
        self.assertNotIn("tools",json.loads(send.call_args_list[0].args[0].data))
        self.assertNotIn("input_token_count",result)
        del self.command["model"]["tokenization"]
        with patch("uenv.worker.openai_model_provider.open_model_request",return_value=io.BytesIO(json.dumps(generated).encode())) as send:self.provider.generate(self.command)
        self.assertEqual(send.call_count,1)

    def test_actual_prompt_usage_is_recorded_without_changing_token_trace(self):
        facts = dict(input_token_ids=[10, 11], output_token_ids=[12],
                     output_logprobs=[-0.5], loss_mask=[1])
        for count in (0, 137, 131072):
            with self.subTest(count=count):
                data = dict(model=self.command["model"]["model_id"],
                    choices=[dict(message=dict(content="answer"), finish_reason="stop")],
                    usage=dict(completion_tokens=1, prompt_tokens=count), **facts)
                with patch("uenv.worker.openai_model_provider.open_model_request",
                           return_value=io.BytesIO(json.dumps(data).encode())):
                    result = self.provider.generate(self.command)
                SchemaRegistry.bundled().validate("GenerationEvent", result)
                self.assertEqual(result["input_token_count"], count)
                self.assertEqual(result["output_token_count"], 1)
                for key, value in facts.items(): self.assertEqual(result[key], value)
        legacy, _ = self.invoke(dict(content="legacy"))
        self.assertNotIn("input_token_count", legacy)

    def test_invalid_prompt_usage_is_not_relabelled_as_measured_count(self):
        for value in (-1, True, 1.25, "137", None):
            with self.subTest(value=value):
                data = dict(model=self.command["model"]["model_id"],
                    choices=[dict(message=dict(content="answer"), finish_reason="stop")],
                    usage=dict(completion_tokens=1, prompt_tokens=value))
                with patch("uenv.worker.openai_model_provider.open_model_request",
                           return_value=io.BytesIO(json.dumps(data).encode())):
                    with self.assertRaisesRegex(RpcError, "MODEL_INPUT_USAGE_INVALID"):
                        self.provider.generate(self.command)

    def test_summary_request_has_no_tools_and_rejects_ambiguous_modes_before_http(self):
        self.command["tools"]=[]
        self.command["enable_tools"]=False
        event,body=self.invoke({"content":"summary"})
        self.assertNotIn("tools",body)
        self.assertFalse(event["tools_enabled"])
        for mode,bindings in [(False,[self.binding]),(0,[]),("none",[])]:
            with self.subTest(mode=mode),patch("uenv.worker.openai_model_provider.open_model_request") as send:
                self.command["enable_tools"],self.command["tools"]=mode,bindings
                with self.assertRaisesRegex(RpcError,"INVALID_GENERATION_REQUEST"):
                    self.provider.generate(self.command)
                send.assert_not_called()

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

    def test_unselected_proposal_preserves_tokens_and_can_be_followed_by_feedback(self):
        # A model suggestion is evidence, not authorization to execute it.
        calls = [dict(id="unknown-1", type="function", function=dict(
            name="not_selected", arguments='{"path":"ignored"}')),
            dict(id="known-1", type="function", function=dict(
            name="add", arguments='{"left":137,"right":29}'))]
        facts = dict(input_token_ids=[1, 2, 3], output_token_ids=[4, 5],
                     output_logprobs=[-0.1, -0.2], loss_mask=[1, 1], parameter_version=7)
        data = dict(model=self.command["model"]["model_id"],
                    choices=[dict(message=dict(content=None, tool_calls=calls), finish_reason="tool_calls")],
                    usage=dict(completion_tokens=2), **facts)
        stderr = io.StringIO()
        with patch("uenv.worker.openai_model_provider.open_model_request", return_value=io.BytesIO(json.dumps(data).encode())), \
                patch("sys.stderr", stderr):
            event = self.provider.generate(self.command)
        SchemaRegistry.bundled().validate("GenerationEvent", event)
        unknown, known = event["tool_calls"]
        self.assertEqual(unknown, dict(tool_call_id="unknown-1", generation_id="generation-1",
                                      name="not_selected", arguments=dict(path="ignored")))
        self.assertEqual(known["implementation"], self.binding["implementation"])
        for key, value in facts.items():
            self.assertEqual(event[key], value)
        self.assertEqual(event["output_token_count"], 2)
        self.assertIn("name_sha256=", stderr.getvalue())
        self.assertNotIn("not_selected", stderr.getvalue())
        self.assertNotIn("ignored", stderr.getvalue())
        self.command["messages"].extend([
            dict(role="assistant", content=[], tool_calls=event["tool_calls"]),
            dict(role="tool", tool_call_id="unknown-1", content=[dict(kind="text", text="Tool not found")]),
            dict(role="tool", tool_call_id="known-1", content=[dict(kind="text", text="166")]),
        ])
        self.command["generation_id"] = "generation-2"
        final, body = self.invoke(dict(content="166"))
        returned = body["messages"][-3]["tool_calls"]
        self.assertEqual([c["id"] for c in returned], ["unknown-1", "known-1"])
        self.assertEqual([c["function"]["name"] for c in returned], ["not_selected", "add"])
        self.assertEqual([json.loads(c["function"]["arguments"]) for c in returned],
                         [dict(path="ignored"), dict(left=137, right=29)])
        self.assertEqual(final["response"], [dict(kind="text", text="166")])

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
