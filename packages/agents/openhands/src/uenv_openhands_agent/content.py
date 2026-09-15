"""Lossless text/image conversion at the OpenHands integration boundary."""

import base64
import hashlib

from uenv.sdk.content import text_content
from uenv.sdk.errors import RpcError

IMAGE_LIMIT = 1024 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


class ContentConverter:
    def __init__(self, context):
        self.context = context
        self._images = {}

    def from_native(self, parts):
        from openhands.sdk.llm import TextContent, ImageContent

        result = []
        for part in parts:
            if isinstance(part, TextContent):
                result.append({"kind": "text", "text": part.text})
            elif isinstance(part, ImageContent):
                for url in part.image_urls:
                    header, separator, encoded = url.partition(",")
                    media = header.removeprefix("data:").removesuffix(";base64")
                    if (
                        not separator
                        or header != f"data:{media};base64"
                        or media not in IMAGE_TYPES
                    ):
                        raise RpcError("OPENHANDS_IMAGE_MUST_BE_INLINE")
                    if len(encoded) > ((IMAGE_LIMIT + 2) // 3) * 4:
                        raise RpcError("MODEL_IMAGE_LIMIT")
                    try:
                        content = base64.b64decode(encoded, validate=True)
                    except ValueError as error:
                        raise RpcError("INVALID_IMAGE_ENCODING") from error
                    if not content or len(content) > IMAGE_LIMIT:
                        raise RpcError("MODEL_IMAGE_LIMIT")
                    key = (media, hashlib.sha256(content).hexdigest())
                    if key not in self._images:
                        self._images[key] = self.context.artifacts.put_bytes(
                            content, media
                        )
                    result.append({"kind": "artifact", "artifact": self._images[key]})
            else:
                raise RpcError("OPENHANDS_CONTENT_KIND_NOT_SUPPORTED")
        return result

    def to_native(self, parts):
        from openhands.sdk.llm import TextContent, ImageContent

        result = []
        for part in parts:
            if part["kind"] != "artifact":
                result.append(TextContent(text=text_content([part])))
                continue
            reference = part["artifact"]
            if reference["media_type"] not in IMAGE_TYPES:
                raise RpcError("OPENHANDS_CONTENT_KIND_NOT_SUPPORTED")
            if not 0 < reference["size_bytes"] <= IMAGE_LIMIT:
                raise RpcError("MODEL_IMAGE_LIMIT")
            content = self.context.artifacts.read_artifact(reference)
            result.append(
                ImageContent(
                    image_urls=[
                        f"data:{reference['media_type']};base64,"
                        + base64.b64encode(content).decode()
                    ]
                )
            )
        return result
