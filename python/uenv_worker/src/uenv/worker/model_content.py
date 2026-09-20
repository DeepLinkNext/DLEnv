"""Convert authorized UEnv image references into model API input, without URLs."""

import base64
import json
from copy import deepcopy

from uenv.sdk.content import text_content
from uenv.sdk.errors import RpcError

IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
IMAGE_LIMIT = 1024 * 1024


def model_content(parts, read_artifact, *, tool_result=False):
    if all(part["kind"] != "artifact" for part in parts):
        return text_content(parts)
    result = []
    for part in parts:
        if part["kind"] != "artifact":
            result.append({"type": "text", "text": text_content([part])})
            continue
        ref = part["artifact"]
        if ref["media_type"] not in IMAGE_TYPES:
            if tool_result:
                # An exported file is a tool result, not implicit model input.
                # Preserve its identity without reading/sending the file bytes.
                # The original UEnv message/trajectory retains the ArtifactRef.
                result.append({"type": "text", "text": "Exported artifact reference (contents not provided): "
                               + json.dumps(ref, ensure_ascii=False, sort_keys=True)})
                continue
            raise RpcError("MODEL_CONTENT_KIND_NOT_SUPPORTED")
        if not 0 < ref["size_bytes"] <= IMAGE_LIMIT:
            raise RpcError("MODEL_IMAGE_LIMIT")
        if read_artifact is None:
            raise RpcError("MODEL_ARTIFACT_READER_UNAVAILABLE")
        content = read_artifact(ref)
        result.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{ref['media_type']};base64,"
                    + base64.b64encode(content).decode()
                },
            }
        )
    return result


def normalize_tool_images(messages):
    # Chat Completions tool messages accept text, not image blocks. Preserve all
    # images in an immediately following user message, labelled by original call.
    # UEnv GenerationEvent retains the original tool-role content and ArtifactRefs.
    result, pending = [], []
    for value in messages:
        if value["role"] != "tool":
            if pending:
                result.append({"role": "user", "content": pending})
                pending = []
            result.append(value)
            continue
        if not isinstance(value["content"], list):
            result.append(value)
            continue
        parts = value["content"]
        text = deepcopy(value)
        text["content"] = "".join(p["text"] for p in parts if p["type"] == "text")
        result.append(text)
        images = [p for p in parts if p["type"] == "image_url"]
        if images:
            pending.extend(
                [
                    {
                        "type": "text",
                        "text": "Images returned by tool call " + value["tool_call_id"],
                    },
                    *images,
                ]
            )
    if pending:
        result.append({"role": "user", "content": pending})
    return result
