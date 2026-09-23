"""Behavior checks for the tools shipped with this author template."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import Observation, text_part
from tutorial_tools.tools import GreetingConfig, add, greet, read_text


class TutorialToolsTests(unittest.TestCase):
    def test_add_returns_text_observation(self):
        result = asyncio.run(add.execute({"left": 2, "right": 3}, None))
        self.assertEqual(result, Observation([text_part("5")]))

    def test_add_rejects_invalid_model_arguments(self):
        validator = Draft202012Validator(add.input_schema)
        for arguments in ({"left": "2", "right": 3}, {"left": 2},
                          {"left": 2, "right": 3, "extra": 1}):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                validator.validate(arguments)

    def test_greet_uses_default_and_configured_prefix(self):
        for config, expected in ((GreetingConfig(), "你好，小明"),
                                 (GreetingConfig(prefix="欢迎，"), "欢迎，小明")):
            context = SimpleNamespace(config={"prefix": config.prefix})
            result = asyncio.run(greet.execute({"name": "小明"}, context))
            self.assertEqual(result, Observation([text_part(expected)]))

    def test_read_text_decodes_workspace_utf8(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "notes.txt").write_bytes("本题只处理整数。".encode("utf-8"))
            context = SimpleNamespace(session=SimpleNamespace(
                read_file=lambda path: (root / path).read_bytes()))
            result = asyncio.run(read_text.execute({"path": "notes.txt"}, context))
            self.assertEqual(result, Observation([text_part("本题只处理整数。")]))

    def test_missing_file_is_not_reported_as_success(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            context = SimpleNamespace(session=SimpleNamespace(
                read_file=lambda path: (root / path).read_bytes()))
            with self.assertRaises(FileNotFoundError):
                asyncio.run(read_text.execute({"path": "missing.txt"}, context))


if __name__ == "__main__":
    unittest.main()
