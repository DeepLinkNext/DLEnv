from copy import deepcopy
from functools import cache

from jsonschema import Draft202012Validator

from .errors import RpcError
from .modeling import UEnvModel, model_to_envelope
from .schema_registry import SchemaRegistry, canonical_bytes


@cache
def _artifact_validator():
    # Reuse the contract definition; file ownership remains a Worker check.
    return Draft202012Validator(SchemaRegistry().core["$defs"]["ArtifactRef"])


def normalize_content(content: str | UEnvModel | dict | list) -> list[dict]:
    """Convert author input to ordered wire parts without reading any files.

    ArtifactRef values are dictionaries, as returned by the file store and
    restored in package models. Existing wire parts also arrive here when the
    Agent receives an Observation; the host validates them with its registry.
    """
    items = content if isinstance(content, list) else [content]
    result = []
    for item in items:
        if isinstance(item, str):
            result.append({"kind": "text", "text": item})
        elif isinstance(item, UEnvModel):
            result.append({"kind": "structured", "structured": model_to_envelope(item)})
        elif isinstance(item, dict):
            if "kind" in item:
                # Preserve the protocol representation for Agent-side reads.
                result.append(deepcopy(item))
            else:
                _artifact_validator().validate(item)
                result.append({"kind": "artifact", "artifact": deepcopy(item)})
        else:
            raise TypeError("Observation content requires text, ArtifactRef or UEnvModel")
    return result


def text_content(parts):
    """Public text view used by framework adapters and model transports.

    Structured data keeps its meaning and deterministic field ordering. File
    references are never read or silently reduced to a URI here.
    """
    result = []
    for part in parts:
        if part["kind"] == "text":
            result.append(part["text"])
        elif part["kind"] == "structured":
            result.append(canonical_bytes(part["structured"]["data"]).decode())
        else:
            raise RpcError("MODEL_CONTENT_KIND_NOT_SUPPORTED")
    return "".join(result)
