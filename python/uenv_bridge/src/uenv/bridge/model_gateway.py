"""Trainer-owned model endpoint; forwards sampling requests without overrides.

The injected async generate(request) must return its actual OpenAI-compatible
response and UEnv token/version fields. It must pin/read the real loaded weights
inside the Trainer's own generation operation. This gateway never loads weights
or labels a response with the requested policy version.
"""

import asyncio
from copy import deepcopy
import hmac
import json
from aiohttp import web
from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry


class ModelGateway:
    def __init__(self, generate, *, token, max_concurrent=64, registry=None):
        if not callable(generate) or not isinstance(token, str) or len(token) < 16:
            raise ValueError(
                "Async generation callback and nontrivial access token required"
            )
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be positive")
        self.generate = generate
        self.token = token
        self.max_concurrent = max_concurrent
        self.registry = registry or SchemaRegistry.bundled()
        self.active = 0
        self.runner = None
        self.endpoint = None

    async def _complete(self, request):
        if not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(),
            ("Bearer " + self.token).encode(),
        ):
            raise web.HTTPUnauthorized(text="MODEL_GATEWAY_UNAUTHORIZED")
        if self.active >= self.max_concurrent:
            raise web.HTTPServiceUnavailable(text="MODEL_GATEWAY_CAPACITY")
        self.active += 1
        try:
            try:
                payload = await request.json(
                    loads=lambda text: json.loads(
                        text,
                        parse_constant=lambda value: (_ for _ in ()).throw(
                            ValueError("Nonfinite JSON")
                        ),
                    )
                )
                if not isinstance(payload, dict):
                    raise ValueError("Object required")
                required = {
                    "model",
                    "messages",
                    "temperature",
                    "top_p",
                    "max_tokens",
                    "seed",
                    "training",
                }
                if not required <= payload.keys() or payload.keys() - required - {
                    "stop",
                    "tools",
                }:
                    raise ValueError("Unsupported model request fields")
                self.registry.validate("TrainingSpec", payload["training"])
                self.registry.validate(
                    "GenerationConfig",
                    {
                        "temperature": payload["temperature"],
                        "top_p": payload["top_p"],
                        "max_output_tokens": payload["max_tokens"],
                        "stop": payload.get("stop", []),
                    },
                )
                if not isinstance(payload["model"], str) or not payload["model"]:
                    raise ValueError("Missing model")
                if not isinstance(payload["messages"], list) or not payload["messages"]:
                    raise ValueError("Missing messages")
            except (ValueError, TypeError, KeyError, ValidationError):
                raise web.HTTPBadRequest(text="MODEL_GATEWAY_INVALID_REQUEST") from None
            # There is exactly one invocation and no retry after an uncertain
            # generation. Cancellation propagates to the Trainer callback.
            try:
                response = await self.generate(deepcopy(payload))
                if (
                    not isinstance(response, dict)
                    or response.get("model") != payload["model"]
                ):
                    raise ValueError("Actual model identity missing")
                training = payload["training"]
                if (
                    not isinstance(response.get("policy_version"), str)
                    or not response["policy_version"]
                ):
                    raise ValueError("Actual policy version missing")
                if (
                    type(response.get("parameter_version")) is not int
                    or response["parameter_version"] < 0
                ):
                    raise ValueError("Actual parameter version missing")
                if (
                    training["version_policy"] == "fixed_episode"
                    and response["policy_version"]
                    != training["requested_policy_version"]
                ):
                    raise ValueError("Actual policy differs from request")
                if training["require_token_trace"]:
                    for field in (
                        "tokenizer",
                        "input_token_ids",
                        "output_token_ids",
                        "output_logprobs",
                        "loss_mask",
                    ):
                        if field not in response:
                            raise ValueError("Actual token trace missing")
                content = json.dumps(response, allow_nan=False).encode()
                if len(content) > 8 * 1024 * 1024:
                    raise ValueError("Model response exceeds limit")
            except asyncio.CancelledError:
                raise
            except Exception:
                raise web.HTTPBadGateway(
                    text="MODEL_GATEWAY_GENERATION_FAILED"
                ) from None
            return web.Response(body=content, content_type="application/json")
        finally:
            self.active -= 1

    async def start(self, *, host="127.0.0.1", port=0, ssl_context=None):
        if self.runner is not None:
            raise ValueError("Gateway already started")
        if ssl_context is None and host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("Remote model gateway listeners require TLS")
        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.router.add_post("/v1/chat/completions", self._complete)
        runner = web.AppRunner(
            app, access_log=None, handler_cancellation=True, shutdown_timeout=5
        )
        await runner.setup()
        try:
            site = web.TCPSite(runner, host, port, ssl_context=ssl_context)
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self.runner = runner
        address = runner.addresses[0]
        hostname = "[" + address[0] + "]" if ":" in address[0] else address[0]
        self.endpoint = (
            f"{'https' if ssl_context else 'http'}://{hostname}:{address[1]}/v1"
        )
        return self.endpoint

    async def close(self):
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.endpoint = None
