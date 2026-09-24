import unittest
from copy import deepcopy

from jsonschema import ValidationError

from uenv.sdk import (
    ArtifactRef, Observation, SchemaRegistry, UEnvModel, bind_schema,
    model_json_schema, to_wire,
)


class ImageTask(UEnvModel):
    instruction: str
    image: ArtifactRef


class ObservationContentTests(unittest.TestCase):
    def setUp(self):
        self.image = {
            "uri": "uenv-file://sha256:" + "a" * 64,
            "digest": "sha256:" + "a" * 64,
            "media_type": "image/png", "size_bytes": 3,
        }

    def test_text_and_empty_content(self):
        for text in ("题目\n补充说明", ""):
            result = to_wire(Observation(content=text))
            self.assertEqual(result, {
                "content": [{"kind": "text", "text": text}],
                "terminated": False, "episode_truncated": False,
            })
            SchemaRegistry().validate("Observation", result)
        self.assertEqual(Observation().content, [])
        self.assertEqual(Observation(content=[]).content, [])

    def test_mixed_content_keeps_order_and_copies_references(self):
        task = ImageTask(instruction="比较图片", image=self.image)
        original = [task.instruction, task.image, "然后回答"]
        result = Observation(content=original)
        self.assertEqual(result.content, [
            {"kind": "text", "text": "比较图片"},
            {"kind": "artifact", "artifact": self.image},
            {"kind": "text", "text": "然后回答"},
        ])
        task.image["media_type"] = "application/pdf"
        original.append("later")
        self.assertEqual(result.content[1]["artifact"]["media_type"], "image/png")
        self.assertEqual(len(result.content), 3)
        self.assertEqual(Observation(self.image).content, [
            {"kind": "artifact", "artifact": self.image},
        ])
        SchemaRegistry().validate("Observation", to_wire(result))

    def test_structured_model_uses_registered_schema(self):
        class Position(UEnvModel):
            x: int
        registry = SchemaRegistry()
        registry.register(model_json_schema(Position, "uenv://test/content-position"))
        point = Position(x=3)
        result = to_wire(Observation(["当前位置", point]))
        self.assertEqual(result["content"][1], {
            "kind": "structured",
            "structured": {"schema_ref": "uenv://test/content-position", "data": {"x": 3}},
        })
        registry.validate("Observation", result)
        result["content"][1]["structured"]["data"]["x"] = "wrong"
        with self.assertRaises(ValidationError):registry.validate("Observation", result)
        with self.assertRaises(ValidationError):SchemaRegistry().validate("Observation", result)

    def test_rejects_unregistered_models_and_invalid_author_values(self):
        class Unknown(UEnvModel):
            text: str
        with self.assertRaisesRegex(ValueError, "not bound"):
            Observation(Unknown(text="hello"))
        for value in (None, 1, b"raw", [["nested"]], ("tuple",)):
            with self.subTest(value=value), self.assertRaises(TypeError):Observation(value)
        for value in ({"result": 5}, {**self.image, "size_bytes": -1},
                      {**self.image, "digest": "invalid"}, {**self.image, "extra": True}):
            with self.subTest(value=value), self.assertRaises(ValidationError):Observation(value)

    def test_agent_wire_roundtrip_preserves_flags_and_data(self):
        value = to_wire(Observation(["结束", self.image], episode_truncated=True))
        original = deepcopy(value)
        restored = Observation(**value)
        self.assertEqual(to_wire(restored), original)
        value["content"][1]["artifact"]["media_type"] = "changed"
        self.assertEqual(to_wire(restored), original)


if __name__ == "__main__":
    unittest.main()
