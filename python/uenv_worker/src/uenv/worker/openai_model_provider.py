"""Worker-invoked OpenAI-compatible model transport.

All execution configuration is read from the Worker command. Framework LLM
objects never choose an endpoint, sampling parameters, credentials or retries.
"""

import hashlib
import json
import sys
import time
from copy import deepcopy
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from http.client import HTTPException

from uenv.sdk.content import text_content
from uenv.sdk.tls import context as tls_context

from .rpc import RpcError
from .model_content import model_content, normalize_tool_images


class OpenAIModelProvider:
    def __init__(
        self, definitions, resolve_credential=lambda ref: "", read_artifact=None
    ):
        self.definitions = definitions
        self.read_artifact = read_artifact
        self.resolve_credential = resolve_credential

    def generate(self, command):
        model = command["model"]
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
        # POST is not retried after an uncertain failure: it could generate twice.
        if model["max_transport_retries"] != 0:
            raise RpcError("MODEL_RETRIES_NOT_SUPPORTED")
        try:
            with urlopen(
                request, timeout=command["remaining_timeout_ms"] / 1000,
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
            "model_id": model["model_id"],
            "source": model["source"],
            "messages": deepcopy(command["messages"]),
            "response": [{"kind": "text", "text": content}] if content else [],
            "output_token_count": data["usage"]["completion_tokens"],
            "finish_reason": choice["finish_reason"],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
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
