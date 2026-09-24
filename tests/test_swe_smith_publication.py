"""SWE-Smith publication and scoring must preserve official task semantics."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import sys

from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/swe_smith")
from swe_smith.dataset_adapter import SweSmithAdapter, prepare_row
from swe_smith.scorer import scoring_base
from swe_smith.official import grade
import swe_smith.scorer as scoring


class SweSmithPublicationTests(unittest.TestCase):
    def test_read_rows_filters_only_empty_and_uses_locked_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = {"instance_id": "task-1", "repo": "swesmith/example", "image_name": "owner/image", "problem_statement": "fix"}
            path = root / "rows.jsonl"
            path.write_text("\n".join(json.dumps({**row, "problem_statement": value}) for value in (None, " ", "fix")))
            (root / "uenv-source-lock.json").write_text(json.dumps({"repositories": {"swesmith/example": {
                "commits": {"task-1": "a" * 40}, "images": {"owner/image": "owner/image@sha256:" + "b" * 64}}}}))
            rows = list(SweSmithAdapter.read_rows(path))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["base_commit"], "a" * 40)
            self.assertIn("@sha256:", rows[0]["image_name"])

    def test_bug_patch_is_not_uploaded_as_reference_fix(self):
        row = {"instance_id": "task-1", "repo": "swesmith/example", "base_commit": "a" * 40,
               "problem_statement": "fix", "patch": "this introduces the bug", "FAIL_TO_PASS": ["test_a"],
               "PASS_TO_PASS": [], "evaluation_plan": {"setup_argv": [], "test_argv": ["true"],
               "cwd": "/workspace/repo", "timeout_ms": 1000}}
        adapter = SweSmithAdapter()
        with patch.object(adapter, "store_text", side_effect=AssertionError("unexpected upload")):
            prepared = prepare_row(row, adapter)
        self.assertIsNone(prepared.get("test_patch"))
        self.assertIsNone(prepared.get("reference_patch"))

    def test_scoring_restores_parent_only_for_test_removal_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=directory, stderr=subprocess.STDOUT)
            git("init"); git("config", "user.name", "UEnv test"); git("config", "user.email", "test@invalid")
            path = Path(directory) / "test_a.py"; path.write_text("assert False\n")
            git("add", "."); git("commit", "-m", "Bug state")
            parent = git("rev-parse", "HEAD").decode().strip()
            git("rm", "test_a.py"); git("commit", "-m", "Remove F2P Tests")
            base = git("rev-parse", "HEAD").decode().strip()
            def run(argv):
                result = subprocess.run(argv, cwd=directory, capture_output=True)
                return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            self.assertEqual(scoring_base(base, ["git"], run), parent)
            with self.assertRaises(ValueError):
                scoring_base(parent, ["git"], run)

    def test_official_parser_requires_exact_test_identity(self):
        repo = "swesmith/oauthlib__oauthlib.1fd52536"
        output = "tests/test_a.py::test_one PASSED"
        self.assertTrue(grade(repo, output, ["tests/test_a.py::test_one"], [])['success'])
        self.assertFalse(grade(repo, output, ["tests/test_a.py::test_two"], [])['success'])

    def test_real_git_scoring_uses_submission_and_restores_hidden_tests(self):
        with tempfile.TemporaryDirectory(prefix="smith-score-") as directory:
            root = Path(directory); agent = root / "agent"; repo = agent / "repo"
            repo.mkdir(parents=True)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.STDOUT)
            git("init"); git("config", "user.name", "UEnv test"); git("config", "user.email", "test@invalid")
            (repo / "calc.py").write_text("def answer(): return 0\n")
            (repo / "test_fix.py").write_text("import calc\ndef check(): assert calc.answer() == 1\n")
            git("add", "."); git("commit", "-m", "Bug state")
            git("rm", "test_fix.py"); git("commit", "-m", "Remove F2P Tests")
            base = git("rev-parse", "HEAD").decode().strip()
            (repo / "calc.py").write_text("def answer(): return 1\n")
            submission = git("diff").decode()
            for name, answer, expected in (("fixed", submission, True), ("empty", "", False)):
                workspace = root / name; workspace.mkdir(); cwd = str(workspace / "repo")
                def run(argv, *args, cwd=None):
                    result = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=10)
                    return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
                import shutil
                shutil.copytree(agent, workspace, dirs_exist_ok=True)
                def write_file(path, content):
                    (workspace / Path(path).name).write_bytes(content)
                def sandbox_run(argv, timeout_ms=None, cwd="."):
                    argv=[str(workspace / Path(v).name) if v.startswith("/workspace/.uenv-") else v for v in argv]
                    return run(argv, cwd=cwd)
                sandbox=SimpleNamespace(run=sandbox_run,write_file=write_file)
                values={"test_patch":None,"fail_to_pass":["test_fix.py::test_answer"],"pass_to_pass":[],
                    "evaluation_plan":{"timeout_ms":10000,"setup_argv":[],"cwd":cwd,"test_argv":[sys.executable,"-c",
                        "import test_fix; test_fix.check(); print('test_fix.py::test_answer PASSED')"]}}
                input_values={"base_commit":base,"repo":"swesmith/oauthlib__oauthlib.1fd52536"}
                request=SimpleNamespace(private_data=SimpleNamespace(model_dump=lambda:values),
                    task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda:input_values, setup_argv=[])),
                    final_answer=[{"kind":"text","text":answer}])
                result=scoring._run_swe(request,SimpleNamespace(),sandbox,"pytest")
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["success"], expected, result)
                self.assertFalse((repo / "test_fix.py").exists())


if __name__ == '__main__':
    unittest.main()
