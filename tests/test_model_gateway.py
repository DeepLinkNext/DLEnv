import asyncio
from copy import deepcopy
import json
from pathlib import Path
import unittest
from uenv.sdk.errors import RpcError
from aiohttp import ClientSession
from uenv.bridge.model_gateway import ModelGateway, ContinuationBudgetExhausted
from uenv.worker.openai_model_provider import OpenAIModelProvider

ROOT = Path(__file__).resolve().parents[1]


class ModelGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.command = dict(
            model=json.loads(
                (
                    ROOT / "tests/fixtures/contracts/episodes/gsm8k/run_spec.json"
                ).read_text()
            )["model"],
            generation_id="generation-test",
            messages=[dict(role="user", content=[dict(kind="text", text="2+3?")])],
            tools=[],
            seed=7,
            remaining_timeout_ms=5000,
            training=dict(

                require_token_trace=True,



            ),
        )
        self.command["model"]["credential_ref"] = ""
        self.response = dict(
            model=self.command["model"]["model_id"],
            choices=[
                dict(message=dict(role="assistant", content="5"), finish_reason="stop")
            ],
            usage=dict(completion_tokens=1),
            policy_version="policy-4",
            parameter_version=4,
            tokenizer=dict(
                id="tokenizers/test", version="1.0.0", digest="sha256:" + "1" * 64
            ),
            input_token_ids=[1, 2],
            output_token_ids=[3],
            output_logprobs=[-0.1],
            loss_mask=[1],
        )

        async def generate(request):
            self.calls.append(deepcopy(request))
            return deepcopy(self.response)

        self.gateway = ModelGateway(generate,  max_concurrent=1)
        self.command["model"]["endpoint"] = await self.gateway.start()
        self.provider = OpenAIModelProvider({})

    async def asyncTearDown(self):
        await self.gateway.close()

    async def invoke(self):
        return await asyncio.to_thread(self.provider.generate, self.command)

    async def _assert_transport_disconnect_is_not_retried(self, response):
        requests = []

        async def disconnected_peer(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                              if line.lower().startswith(b"content-length:"))
                await reader.readexactly(length)
                requests.append(True)
                if response is not None:
                    writer.write(response)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(disconnected_peer, "127.0.0.1", 0)
        self.command["model"]["endpoint"] = "http://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        try:
            with self.assertRaises(RpcError) as failure:
                await self.invoke()
            self.assertEqual(failure.exception.code, "MODEL_TRANSPORT_ERROR")
            self.assertEqual(requests, [True])
        finally:
            server.close()
            await server.wait_closed()

    async def test_peer_closes_after_request_without_a_response(self):
        await self._assert_transport_disconnect_is_not_retried(None)

    async def test_truncated_http_response_is_a_transport_failure(self):
        await self._assert_transport_disconnect_is_not_retried(
            b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nConnection: close\r\n\r\nprivate-partial"
        )

    async def test_failure_diagnostics_exclude_request_response_and_exception_payload(self):
        async def private_failure(request):
            raise ValueError("PRIVATE_MODEL_PAYLOAD_SHOULD_NOT_BE_LOGGED")
        self.gateway.generate = private_failure
        with self.assertLogs("uenv.bridge.model_gateway", level="ERROR") as captured:
            with self.assertRaises(RpcError):
                await self.invoke()
        message = " ".join(captured.output)
        self.assertIn("error_type=ValueError", message)
        self.assertIn("private_failure", message)
        self.assertNotIn("PRIVATE_MODEL_PAYLOAD", message)
        self.assertNotIn("2+3?", message)
        self.assertEqual(self.gateway.active, 0)

    async def test_worker_rejects_unknown_tool_with_private_safe_stderr(self):
        import hashlib
        import io
        from contextlib import redirect_stderr
        from types import SimpleNamespace
        name = "private-unknown-name\nnot-a-log-line"
        self.command["tools"] = [{"name": "selected"}]
        self.provider.definitions["selected"] = SimpleNamespace(
            description="selected tool", input_schema={"type": "object"})
        self.response["choices"][0].update(finish_reason="tool_calls", message={
            "role": "assistant", "content": "private model response", "tool_calls": [{
                "id": "private-call-id", "type": "function", "function": {
                    "name": name, "arguments": '{"private_argument":"do-not-log"}'}}]})
        diagnostic = io.StringIO()
        with redirect_stderr(diagnostic), self.assertRaises(RpcError) as failure:
            await self.invoke()
        self.assertEqual(failure.exception.code, "TOOL_NOT_SELECTED")
        self.assertEqual(diagnostic.getvalue(), "MODEL_UNSELECTED_TOOL_CALL name_sha256="
                         + hashlib.sha256(name.encode()).hexdigest() + " selected_count=1\n")
        for private in [name, "not-a-log-line", "private model response", "private_argument",
                        "do-not-log", "private-call-id"]:
            self.assertNotIn(private, diagnostic.getvalue())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.gateway.active, 0)

    async def test_unstarted_continuation_admission_is_typed_and_identity_bound(self):
        async def exhausted(request):
            self.calls.append(deepcopy(request))
            raise ContinuationBudgetExhausted()
        self.gateway.generate = exhausted
        with self.assertRaises(RpcError) as failure:
            await self.invoke()
        self.assertEqual(failure.exception.code, "MODEL_CONTINUATION_BUDGET_EXHAUSTED")
        self.assertEqual(self.gateway.active, 0)
        self.assertEqual(len(self.calls), 1)
        # Without the Worker request identity, the same exception cannot claim admission.
        async with ClientSession() as session:
            async with session.post(self.gateway.endpoint + "/chat/completions", json=self.calls[0]) as response:
                self.assertEqual(response.status, 502)

    async def test_forged_or_ambiguous_admission_stays_transport_failure(self):
        import io
        from unittest.mock import patch
        from urllib.error import HTTPError
        valid = {"code": "MODEL_CONTINUATION_BUDGET_EXHAUSTED",
                 "generation_id": self.command["generation_id"], "generation_started": False}
        for changed in ({"generation_id": "another-generation"}, {"generation_started": True},
                        {"generation_started": 0}, {"code": "OUTPUT_TOKEN_LIMIT"}, {"extra": "ignored"}):
            body = json.dumps({"error": dict(valid, **changed)}).encode()
            error = HTTPError("http://fixture", 409, "conflict", {}, io.BytesIO(body))
            with patch("uenv.worker.openai_model_provider.urlopen", side_effect=error):
                with self.assertRaises(RpcError) as failure:
                    self.provider.generate(self.command)
            self.assertEqual(failure.exception.code, "MODEL_HTTP_ERROR_409")

    async def test_worker_provider_gateway_preserves_config_and_actual_trace(self):
        result = await self.invoke()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.calls[0]["temperature"],
            self.command["model"]["generation"]["temperature"],
        )
        self.assertEqual(self.calls[0]["seed"], 7)
        self.assertEqual(self.calls[0]["training"], self.command["training"])
        self.assertEqual(result["policy_version"], "policy-4")
        self.assertEqual(result["output_token_ids"], [3])
        self.assertEqual(result["output_logprobs"], [-0.1])
        self.assertEqual(result["messages"], self.command["messages"])

    async def test_partial_rollout_range_and_completed_reason_reach_worker(self):
        self.response.pop("parameter_version")
        self.response.pop("policy_version")
        self.response["parameter_version_range"] = {"min":4,"max":5}
        self.response["choices"][0]["finish_reason"] = "completed"
        result = await self.invoke()
        self.assertEqual(result["parameter_version_range"], {"min":4,"max":5})
        self.assertEqual(result["finish_reason"], "completed")
        self.assertNotIn("parameter_version", result)
        self.response["parameter_version_range"] = {"min":5,"max":4}
        with self.assertRaises(RpcError):
            await self.invoke()

    async def test_missing_or_wrong_versions_are_not_filled_or_retried(self):
        for field, value in (
            ("parameter_version", None),
            ("parameter_version", -1),
            ("model", "wrong"),
            ("output_token_ids", None),
        ):
            original = deepcopy(self.response)
            if value is None:
                self.response.pop(field)
            else:
                self.response[field] = value
            before = len(self.calls)
            with self.assertRaises(RpcError) as failure:
                await self.invoke()
            self.assertEqual(failure.exception.code, "MODEL_HTTP_ERROR_502")
            self.assertEqual(len(self.calls), before + 1)
            self.response = original

    async def test_no_credentials_and_strict_fields_before_callback(self):
        await self.invoke()
        body = deepcopy(self.calls[-1])
        self.calls.clear()
        async with ClientSession() as session:
            url = self.gateway.endpoint + "/chat/completions"
            async with session.post(url, json=body) as response:
                self.assertEqual(response.status, 200)
            self.calls.clear()
            body["override_temperature"] = 0.2
            async with session.post(
                url, json=body
            ) as response:
                self.assertEqual(response.status, 400)
            del body["override_temperature"]
            body["training"]["max_policy_lag"] = -1
            async with session.post(
                url, json=body
            ) as response:
                self.assertEqual(response.status, 400)
        self.assertEqual(self.calls, [])

    async def test_capacity_and_client_disconnect_cancel_generation(self):
        await self.invoke()
        body = deepcopy(self.calls[-1])
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.gateway.generate = blocked
        async with ClientSession() as session:
            url = self.gateway.endpoint + "/chat/completions"
            first = asyncio.create_task(session.post(url, json=body))
            await asyncio.wait_for(entered.wait(), 2)
            async with session.post(url, json=body) as response:
                self.assertEqual(response.status, 503)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            await asyncio.wait_for(cancelled.wait(), 2)
            self.assertEqual(self.gateway.active, 0)
