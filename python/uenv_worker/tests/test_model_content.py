import base64
from copy import deepcopy
import json
import unittest

from uenv.sdk.errors import RpcError
from uenv.sdk import Observation
from uenv.worker.model_content import model_content, normalize_tool_images


class ModelContentTests(unittest.TestCase):
    def test_exported_tool_file_is_a_reference_without_reading_bytes(self):
        reference = {"uri": "uenv-file://sha256:" + "a" * 64, "digest": "sha256:" + "a" * 64,
                     "size_bytes": 2**30, "media_type": "application/octet-stream"}
        parts = [{"kind": "text", "text": "saved"}, {"kind": "artifact", "artifact": reference}]
        original = deepcopy(parts)
        converted = model_content(parts, lambda _: self.fail("Export must not read bytes"), tool_result=True)
        self.assertEqual(converted[0], {"type": "text", "text": "saved"})
        self.assertEqual(json.loads(converted[1]["text"].split(": ", 1)[1]), reference)
        self.assertEqual(parts, original)
        with self.assertRaises(RpcError):
            model_content(parts, lambda _: self.fail("User attachment remains unsupported"))

    def test_image_uses_authorized_bytes_and_keeps_text_order(self):
        reference = {
            "media_type": "image/png",
            "size_bytes": 3,
            "uri": "not-a-download-url",
            "digest": "sha256:" + "a" * 64,
        }
        reads = []

        def read(ref):
            reads.append(ref)
            return b"png"

        parts = Observation(["before", reference, "after"]).content
        result = model_content(parts, read)
        self.assertEqual(reads, [reference])
        self.assertEqual([p["type"] for p in result], ["text", "image_url", "text"])
        self.assertEqual(
            result[1]["image_url"]["url"],
            "data:image/png;base64," + base64.b64encode(b"png").decode(),
        )

    def test_author_content_cannot_bypass_artifact_reader(self):
        reference = {
            "uri": "uenv-file://ungranted", "digest": "sha256:" + "b" * 64,
            "size_bytes": 3, "media_type": "image/png",
        }
        def deny(ref):
            raise RpcError("ARTIFACT_NOT_AUTHORIZED")
        with self.assertRaisesRegex(RpcError, "ARTIFACT_NOT_AUTHORIZED"):
            model_content(Observation(["look", reference]).content, deny)

    def test_unsupported_or_oversized_file_is_not_read(self):
        for media, size in [
            ("application/pdf", 20),
            ("image/png", 1024**2 + 1),
            ("image/png", 0),
        ]:
            with self.assertRaises(RpcError):
                model_content(
                    [
                        {
                            "kind": "artifact",
                            "artifact": {"media_type": media, "size_bytes": size},
                        }
                    ],
                    lambda _: self.fail("Must reject before reading"),
                )

    def test_parallel_call_results_remain_contiguous_before_images(self):
        messages = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "a"}, {"id": "b"}],
            },
            {
                "role": "tool",
                "tool_call_id": "a",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,eA=="},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "b", "content": "done"},
            {"role": "assistant", "content": "next"},
        ]
        result = normalize_tool_images(messages)
        self.assertEqual(
            [m["role"] for m in result],
            ["assistant", "tool", "tool", "user", "assistant"],
        )
        self.assertEqual(
            result[3]["content"][0]["text"], "Images returned by tool call a"
        )
        self.assertIsInstance(messages[1]["content"], list)
