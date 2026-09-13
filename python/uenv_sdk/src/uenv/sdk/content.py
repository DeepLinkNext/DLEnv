from .errors import RpcError


def text_content(parts):
    if any(part["kind"] != "text" for part in parts):
        raise RpcError("MODEL_CONTENT_KIND_NOT_SUPPORTED")
    return "".join(part["text"] for part in parts)
