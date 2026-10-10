"""SWE grades a published base plus the final patch, not the agent's directory."""
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from uenv.sdk import TaskSpec
from uenv.sdk.package_loader import load_package
from uenv.worker.session import SandboxSession, environment_operation
from tests.fixtures.hosts.repository_case import build_case

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "posix", "Linux Git preparation")
class SweWorkspaceTests(unittest.TestCase):
    def _copy_fixture(self, root):
        import subprocess
        load_package(ROOT / "packages/datasets/swe_pro")
        module = importlib.import_module("swe_pro.repository")
        source = root / "source"
        source.mkdir()
        def git(*arguments):
            return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                   *arguments], cwd=source, check=True, capture_output=True)
        git("init", "--quiet")
        (source / "tracked.txt").write_text("source\n")
        (source / ".gitignore").write_text("cache/\ntracked.txt\n")
        git("add", ".gitignore")
        git("add", "-f", "tracked.txt")
        git("commit", "--quiet", "-m", "base")
        (source / "cache").mkdir()
        (source / "cache/dependency").write_text("needed\n")
        return module, source, git("rev-parse", "HEAD").stdout.decode().strip()

    def test_pro_skips_only_unreadable_ignored_untracked_entries(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module, source, base = self._copy_fixture(root)
            blocked = source / "cache/generated"
            blocked.mkdir()
            (blocked / "private-output").write_text("generated\n")
            blocked_file = source / "cache/header.h"
            blocked_file.write_text("generated\n")
            access = os.access
            with patch.object(module.os, "access", side_effect=lambda path, mode: False if Path(path) in {blocked, blocked_file} else access(path, mode)):
                module._copy_repository(source, root / "workspace", base)
            self.assertFalse((root / "workspace/cache/generated").exists())
            self.assertFalse((root / "workspace/cache/header.h").exists())
            self.assertEqual((root / "workspace/cache/dependency").read_text(), "needed\n")
            self.assertEqual((root / "workspace/tracked.txt").read_text(), "source\n")

    def test_pro_unreadable_tracked_or_nonignored_source_fails_closed(self):
        from unittest.mock import patch
        for relative in ("tracked.txt", "untracked.txt", ".git/index"):
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                module, source, base = self._copy_fixture(root)
                blocked = source / relative
                if relative == "untracked.txt":
                    blocked.write_text("source\n")
                access = os.access
                with patch.object(module.os, "access", side_effect=lambda path, mode: False if Path(path) == blocked else access(path, mode)):
                    with self.assertRaises(module._CopyFailure) as caught:
                        module._copy_repository(source, root / "workspace", base)
                self.assertEqual(caught.exception.code, "REPOSITORY_SOURCE_UNREADABLE")

    def test_pro_space_exhaustion_stops_with_bounded_typed_cli_error(self):
        import json
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, source, base = self._copy_fixture(root)
            for index in range(100):
                (source / f"extra-{index}").write_text("content\n")
            workspace = root / "workspace"
            workspace.mkdir()
            request = root / "request.json"
            request.write_text(json.dumps({"input": {"workspace_path": ".", "repo_source_path": str(source),
                                                    "base_commit": base}, "archives": []}))
            helper = ROOT / "packages/datasets/swe_pro/src/swe_pro/repository.py"
            driver = ("import errno,runpy,shutil,sys\n"
                      "def full(*args,**kwargs): raise OSError(errno.ENOSPC,'No space left on device')\n"
                      "shutil.copy2=full\n"
                      "sys.argv=sys.argv[1:]\n"
                      "runpy.run_path(sys.argv[0],run_name='__main__')\n")
            result = subprocess.run([sys.executable, "-I", "-S", "-c", driver, str(helper), str(request)],
                                    cwd=workspace, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 28)
            self.assertIn(b"REPOSITORY_WORKSPACE_CAPACITY_EXCEEDED", result.stderr)
            self.assertLess(len(result.stderr), 600)
            self.assertEqual(result.stdout, b"")

    def test_four_packages_rebuild_the_same_source_in_an_independent_workspace(self):
        case = build_case()
        def copy_artifact(ref, output):
            self.assertEqual(ref, case["public_ref"])
            for offset in range(0, len(case["public"]), 256*1024):
                output.write(case["public"][offset:offset+256*1024])
        for name in ("swe_verified", "swe_lite", "swe_pro", "swe_smith"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as task_dir, tempfile.TemporaryDirectory() as score_dir:
                package = load_package(ROOT / "packages/datasets" / name)
                task = TaskSpec({}, "same-sample", package["input_model"](
                    instruction="Repair add", repo="example/repo", base_commit=case["base_commit"],
                    workspace_path=".", runtime_assets=[case["public_ref"]],
                    **({"repo_source_path": "/app"} if name == "swe_pro" else {}),
                ))
                prepare = importlib.import_module(name + ".repository").prepare_repository
                agent, grading = SandboxSession({}, task_dir), SandboxSession({}, score_dir)
                self.addCleanup(agent.freeze_tools); self.addCleanup(grading.freeze_tools)
                with environment_operation(15000):
                    prepare(task, agent, copy_artifact)
                    agent.write_file("calc.py", b"unrelated agent-side corruption")
                    agent.write_file("unsubmitted.txt", b"must not enter grading")
                    prepare(task, grading, copy_artifact)
                    self.assertIn(b"return left - right", grading.read_file("calc.py"))
                    self.assertEqual(grading.read_file("build/dependency-source.txt"), b"immutable runtime build dependency")
                    self.assertFalse(Path(score_dir, "transfer-test.bin").exists())
                    self.assertFalse(Path(score_dir, "unsubmitted.txt").exists())
                    grading.write_file("candidate.patch", case["candidate"].encode())
                    self.assertEqual(grading.run(["git", "apply", "candidate.patch"])["exit_code"], 0)
                    grading.write_file("hidden.patch", case["hidden"])
                    self.assertEqual(grading.run(["git", "apply", "hidden.patch"])["exit_code"], 0)
                    result = grading.run(["python3", "hidden_test.py"])
                    self.assertEqual(result["exit_code"], 0, result)
                    self.assertIn(b"PASSED", result["stdout"])
                self.assertEqual(agent.read_file("calc.py"), b"unrelated agent-side corruption")

    def test_pro_repository_helper_runs_with_only_the_standard_library(self):
        import json
        import subprocess
        import sys

        helper = ROOT / "packages/datasets/swe_pro/src/swe_pro/repository.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, workspace = root / "source", root / "workspace"
            source.mkdir()
            workspace.mkdir()
            def git(*arguments):
                return subprocess.run(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     *arguments], cwd=source, check=True, capture_output=True,
                )
            git("init", "--quiet")
            (source / "calc.py").write_text("base content\n")
            (source / ".gitignore").write_text("cache/\n")
            git("add", ".")
            git("commit", "--quiet", "-m", "base")
            commit = git("rev-parse", "HEAD").stdout.decode().strip()
            (source / "calc.py").write_text("discard candidate state\n")
            (source / "untracked.txt").write_text("discard\n")
            (source / "cache").mkdir()
            (source / "cache/dependency").write_text("preserve ignored runtime dependency\n")
            request = root / "request.json"
            request.write_text(json.dumps({
                "input": {"workspace_path": ".", "repo_source_path": str(source),
                          "base_commit": commit, "setup_argv": []},
                "archives": [],
            }))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(helper), str(request)],
                cwd=workspace, capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertEqual((workspace / "calc.py").read_text(), "base content\n")
            self.assertFalse((workspace / "untracked.txt").exists())
            self.assertEqual(
                (workspace / "cache/dependency").read_text(),
                "preserve ignored runtime dependency\n",
            )
