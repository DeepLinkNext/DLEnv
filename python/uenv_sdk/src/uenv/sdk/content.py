from .errors import RpcError
from .schema_registry import canonical_bytes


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
