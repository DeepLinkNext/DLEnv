"""Worker-invoked OpenAI-compatible model transport.

All execution configuration is read from the Worker command. Framework LLM
objects never choose an endpoint, sampling parameters, credentials or retries.
"""

import hashlib
import json
import sys
import time
from copy import deepcopy
from urllib.request import Request, build_opener, ProxyHandler, HTTPSHandler, HTTPRedirectHandler
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from http.client import HTTPException

from uenv.sdk.content import text_content
from uenv.sdk.tls import context as tls_context

from .rpc import RpcError
from .model_content import model_content, normalize_tool_images


class _NoModelRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_model_request(request, *, timeout, context):
    """Keep credentials on the selected service; no ambient proxy or redirects."""
    return build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoModelRedirect()).open(request, timeout=timeout)


class OpenAIModelProvider:
    def __init__(
        self, definitions, resolve_credential=lambda ref: "", read_artifact=None
    ):
        self.definitions = definitions
        self.read_artifact = read_artifact
        self.resolve_credential = resolve_credential

    def _check_input_admission(self, model, body, headers, deadline):
        tokenization = model.get("tokenization")
        if tokenization is None:
            return
        if (not isinstance(tokenization, dict)
                or set(tokenization) != {"provider", "endpoint"}
                or tokenization["provider"] != "vllm"
                or not isinstance(tokenization["endpoint"], str)):
            raise RpcError("MODEL_TOKENIZATION_CONFIG_INVALID")
        try:
            model_url = urlsplit(model["endpoint"])
            tokenizer_url = urlsplit(tokenization["endpoint"])
            def origin(url):
                if url.scheme not in {"https", "http"} or not url.hostname or url.username or url.password:
                    raise ValueError("invalid service URL")
                return (url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80))
            if origin(model_url) != origin(tokenizer_url) or tokenizer_url.fragment:
                raise ValueError("tokenizer must be on the selected model service")
        except ValueError:
            raise RpcError("MODEL_TOKENIZATION_CONFIG_INVALID") from None
        # The body is the exact normalized model input, including selected tools.
        # vLLM applies its actual server template and tokenizer, not an estimate.
        input_body = {key: body[key] for key in ("model", "messages", "tools") if key in body}
        input_body["return_token_strs"] = False
        request = Request(tokenization["endpoint"], data=json.dumps(input_body, allow_nan=False).encode(), headers=headers)
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise RpcError("MODEL_REQUEST_TIMEOUT")
        try:
            with open_model_request(request, timeout=timeout, context=tls_context()) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                remaining = getattr(response, "length", None)
                if len(raw) > 8 * 1024 * 1024:
                    raise RpcError("MODEL_TOKENIZATION_RESPONSE_LIMIT")
                if type(remaining) is int and remaining > 0:
                    raise RpcError("MODEL_TOKENIZATION_TRANSPORT_ERROR")
        except HTTPError as error:
            status = error.code
            error.close()
            raise RpcError(f"MODEL_TOKENIZATION_HTTP_ERROR_{status}") from None
        except TimeoutError:
            raise RpcError("MODEL_REQUEST_TIMEOUT") from None
        except (URLError, HTTPException):
            raise RpcError("MODEL_TOKENIZATION_TRANSPORT_ERROR") from None
        try:
            facts = json.loads(raw)
        except (ValueError, UnicodeError):
            raise RpcError("MODEL_TOKENIZATION_RESPONSE_INVALID") from None
        if (not isinstance(facts, dict) or type(facts.get("count")) is not int
                or facts["count"] < 0 or type(facts.get("max_model_len")) is not int
                or facts["max_model_len"] <= 0 or not isinstance(facts.get("tokens"), list)
                or len(facts["tokens"]) != facts["count"]
                or any(type(token) is not int or token < 0 for token in facts["tokens"])):
            raise RpcError("MODEL_TOKENIZATION_RESPONSE_INVALID")
        if (facts["count"] >= facts["max_model_len"]
                or facts["count"] + body["max_tokens"] > facts["max_model_len"]):
            # No chat/completions request has been sent. This code is never
            # inferred from an HTTP 400 body, a timeout or a lost response.
            raise RpcError("MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED")

    def generate(self, command):
        model = command["model"]
        enable_tools = command.get("enable_tools", True)
        if type(enable_tools) is not bool or (not enable_tools and command["tools"]):
            raise RpcError("INVALID_GENERATION_REQUEST")
        messages = []
        for message in command["messages"]:
            value = {
                "role": message["role"],
                "content": model_content(message["content"], self.read_artifact, tool_result=message["role"] == "tool"),
            }
            if "tool_call_id" in message:
                value["tool_call_id"] = message["tool_call_id"]
            if message.get("tool_calls"):
                value["tool_calls"] = [
                    {
                        "id": call["tool_call_id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["arguments"]),
                        },
                    }
                    for call in message["tool_calls"]
                ]
            if "reasoning_content" in message:
                value["reasoning_content"] = message["reasoning_content"]
            messages.append(value)
        generation = model["generation"]
        body = {
            "model": model["model_id"],
            "messages": normalize_tool_images(messages),
            "temperature": generation["temperature"],
            "top_p": generation["top_p"],
            "max_tokens": generation["max_output_tokens"],
            "seed": command["seed"],
        }
        if generation["stop"]:
            body["stop"] = generation["stop"]
        if "training" in command:
            # Trainer-owned endpoint uses this same request to enforce its
            # actual weight version and return token/version facts.
            body["training"] = deepcopy(command["training"])
        bindings = {item["name"]: item for item in command["tools"]}
        if bindings:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": self.definitions[name].description,
                        "parameters": self.definitions[name].input_schema,
                    },
                }
                for name in bindings
            ]
        headers = {"Content-Type": "application/json"}
        if command.get("training", {}).get("require_token_trace") is True:
            headers["X-UEnv-Generation-ID"] = command["generation_id"]
        credential = self.resolve_credential(model["credential_ref"])
        if model["credential_ref"] and not credential:
            raise RpcError("MODEL_CREDENTIAL_NOT_FOUND")
        if credential:
            headers["Authorization"] = "Bearer " + credential
        request = Request(
            model["endpoint"].rstrip("/") + "/chat/completions",
            data=json.dumps(body, allow_nan=False).encode(),
            headers=headers,
        )
        started = time.monotonic()
        deadline = started + command["remaining_timeout_ms"] / 1000
        # POST is not retried after an uncertain failure: it could generate twice.
        if model["max_transport_retries"] != 0:
            raise RpcError("MODEL_RETRIES_NOT_SUPPORTED")
        self._check_input_admission(model, body, headers, deadline)
        remaining_timeout = deadline - time.monotonic()
        if remaining_timeout <= 0:
            raise RpcError("MODEL_REQUEST_TIMEOUT")
        try:
            with open_model_request(
                request, timeout=remaining_timeout,
                context=tls_context(),
            ) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                # A bounded HTTPResponse.read can return a truncated body
                # without raising IncompleteRead. Check framing before JSON.
                remaining = getattr(response, "length", None)
                if type(remaining) is int and remaining > 0 and len(raw) <= 8 * 1024 * 1024:
                    raise RpcError("MODEL_TRANSPORT_ERROR") from None
        except HTTPError as error:
            status = error.code
            try:
                if status == 409 and command.get("training", {}).get("require_token_trace") is True:
                    raw = error.read(4097)
                    denial = json.loads(raw) if len(raw) <= 4096 else None
                    admission = denial.get("error") if isinstance(denial, dict) else None
                    if (isinstance(admission, dict) and set(denial) == {"error"}
                            and set(admission) == {"code", "generation_id", "generation_started"}
                            and admission["code"] == "MODEL_CONTINUATION_BUDGET_EXHAUSTED"
                            and admission["generation_id"] == command["generation_id"]
                            and admission["generation_started"] is False):
                        raise RpcError("MODEL_CONTINUATION_BUDGET_EXHAUSTED") from None
            except (ValueError, TypeError, KeyError):
                pass
            finally:
                error.close()
            raise RpcError(f"MODEL_HTTP_ERROR_{status}") from None
        except TimeoutError:
            raise RpcError("MODEL_REQUEST_TIMEOUT") from None
        except (URLError, HTTPException):
            raise RpcError("MODEL_TRANSPORT_ERROR") from None
        if len(raw) > 8 * 1024 * 1024:
            raise RpcError("MODEL_RESPONSE_LIMIT")
        data = json.loads(raw)
        if data.get("model", model["model_id"]) != model["model_id"]:
            raise RpcError("MODEL_IDENTITY_MISMATCH")
        if len(data["choices"]) != 1:
            raise RpcError("MODEL_CHOICE_COUNT_MISMATCH")
        choice = data["choices"][0]
        message = choice["message"]
        if message.get("refusal"):
            raise RpcError("MODEL_RESPONSE_KIND_NOT_SUPPORTED")
        content = message.get("content") or ""
        if not isinstance(content, str):
            raise RpcError("MODEL_CONTENT_KIND_NOT_SUPPORTED")
        result = {
            "generation_id": command["generation_id"],
            "tools_enabled": enable_tools,
            "model_id": model["model_id"],
            "source": model["source"],
            "messages": deepcopy(command["messages"]),
            "response": [{"kind": "text", "text": content}] if content else [],
            "output_token_count": data["usage"]["completion_tokens"],
            "finish_reason": choice["finish_reason"],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        # Keep provider-measured prompt usage separate from optional token IDs.
        # Legacy providers may omit it; never manufacture a zero or estimate.
        if "prompt_tokens" in data["usage"]:
            input_tokens = data["usage"]["prompt_tokens"]
            if type(input_tokens) is not int or input_tokens < 0:
                raise RpcError("MODEL_INPUT_USAGE_INVALID")
            result["input_token_count"] = input_tokens
        if choice["finish_reason"] in {"length", "cancelled", "error"} and message.get("tool_calls"):
            if choice["finish_reason"] == "length":
                result["raw_response"] = data
        elif message.get("tool_calls"):
            calls = []
            for item in message["tool_calls"]:
                function = item["function"]
                binding = bindings.get(function["name"])
                if binding is None:
                    # Worker stderr is the existing private operator channel.
                    # Hash only the unselected identifier; execution admission
                    # remains strict. Never log model text or tool arguments.
                    print(
                        "MODEL_UNSELECTED_TOOL_CALL name_sha256="
                        + hashlib.sha256(function["name"].encode()).hexdigest()
                        + f" selected_count={len(bindings)}",
                        file=sys.stderr, flush=True,
                    )
                # Preserve every completed model proposal and its ordering.
                # An unknown name has no implementation to authorize; the
                # Agent may feed its rejection back through the original loop.
                call = {
                    "tool_call_id": item["id"],
                    "generation_id": command["generation_id"],
                    "name": function["name"],
                    "arguments": json.loads(function["arguments"]),
                }
                if binding is not None:
                    call.update(
                        implementation=binding["implementation"],
                        timeout_ms=command["remaining_timeout_ms"],
                    )
                calls.append(call)
            result["tool_calls"] = calls
            # Forced tool choices can finish with stop (for example vLLM).
            # UEnv represents a completed native call with tool_calls.
            if choice["finish_reason"] == "stop":
                result["finish_reason"] = "tool_calls"
        # External providers use two names. Normalize once at this boundary;
        # only reasoning_content exists in UEnv messages and trajectory events.
        reasoning = message.get("reasoning_content")
        alias = message.get("reasoning")
        if reasoning is not None and alias is not None and reasoning != alias:
            raise RpcError("CONFLICTING_MODEL_REASONING_FIELDS")
        if reasoning is None:
            reasoning = alias
        if reasoning is not None:
            if not isinstance(reasoning, str):
                raise RpcError("MODEL_REASONING_CONTENT_NOT_TEXT")
            result["reasoning_content"] = reasoning
        # Trainers may return the existing UEnv token fields; never fabricate them.
        for field in (
            "policy_version",
            "parameter_version",
            "parameter_version_range",
            "tokenizer",
            "input_token_ids",
            "output_token_ids",
            "output_logprobs",
            "loss_mask",
        ):
            if field in data:
                result[field] = data[field]
        return result
