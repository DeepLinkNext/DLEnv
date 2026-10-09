"""All nine author packages initialize through the same Environment API."""

import os
from pathlib import Path
import tempfile
import unittest

from uenv.sdk import Observation, TaskSpec
from uenv.sdk.package_loader import load_package, validate_author_package
from uenv.worker.session import SandboxSession, environment_operation
from tests.fixtures.hosts.repository_case import build_case

ROOT = Path(__file__).resolve().parents[1]


class EnvironmentInitializationTests(unittest.TestCase):
    def initialize(self, name, inputs, workspace, artifacts=None):
        package = load_package(ROOT / "packages/datasets" / name)
        validate_author_package(package)
        task = TaskSpec({"id": name}, "sample", package["input_model"](**inputs))
        session = SandboxSession({"session_id": name}, workspace)
        self.addCleanup(session.freeze_tools)
        environment = package["environment"](workspace=session, artifacts=artifacts)
        with environment_operation(10000):
            result = environment.reset(task, seed=42)
        self.assertIsInstance(result, Observation)
        self.assertTrue(result.content)
        self.assertFalse(result.terminated)
        environment.close()
        return session

    def test_five_question_and_code_tasks(self):
        cases = {
            "gsm8k": {"instruction": "2+3?"},
            "olymmath": {"instruction": "2+3?"},
            "pubmedqa": {"instruction": "Is it useful?", "contexts": ["Abstract"]},
            "scitab": {"claim": "Claim", "paper": "Paper", "paper_id": "1", "table_id": "1", "caption": "Data", "columns": ["n"], "rows": [["1"]]},
            "dscodebench": {"instruction": "Write add", "library": "", "entry_point": "add"},
        }
        for name, inputs in cases.items():
            with self.subTest(dataset=name), tempfile.TemporaryDirectory() as workspace:
                self.initialize(name, inputs, workspace)

    @unittest.skipUnless(os.name == "posix", "Repository commands execute on Linux")
    def test_four_swe_packages_prepare_actual_repository(self):
        case = build_case()

        class PublicFiles:
            def copy_artifact(self, reference, output):
                if reference != case["public_ref"]:
                    raise AssertionError("Only public repository was authorized")
                output.write(case["public"])

        for name in ("swe_verified", "swe_lite", "swe_smith", "swe_pro"):
            with self.subTest(dataset=name), tempfile.TemporaryDirectory() as workspace:
                session = self.initialize(name, {
                    "instruction": "Repair add", "repo": "example/repo",
                    "base_commit": case["base_commit"], "workspace_path": ".",
                    "runtime_assets": [case["public_ref"]],
                    **({"repo_source_path": "/app"} if name == "swe_pro" else {}),
                }, workspace, PublicFiles())
                self.assertIn(b"return left - right", session.read_file("calc.py"))
                result = session.run(["git", "rev-parse", "HEAD"], 2000)
                self.assertEqual(result["stdout"].decode().strip(), case["base_commit"])


if __name__ == "__main__":
    unittest.main()
