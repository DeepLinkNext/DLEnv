"""Submitted Git diffs need not be UTF-8 text."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import subprocess
import tempfile
import unittest

from swe_verified.scorer import _answer, _apply_candidate_patch, _run_swe


class PatchBytesTests(unittest.TestCase):
    def test_non_utf8_git_diff_round_trip_preserves_file_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root)
            git("init", "-q")
            (root / "latin1.txt").write_bytes(b"caf\xe9 old\n")
            git("add", "latin1.txt")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "baseline")
            expected = b"caf\xe9 repaired\n"
            (root / "latin1.txt").write_bytes(expected)
            original = git("diff", "--binary", "HEAD")
            with self.assertRaises(UnicodeDecodeError):
                original.decode("utf-8")
            git("checkout", "--", "latin1.txt")
            reference = {"digest": "original"}
            scorer = MagicMock()
            scorer.read_artifact.return_value = original
            submitted = _answer(SimpleNamespace(final_answer=[
                {"kind": "artifact", "artifact": reference}]), scorer)
            self.assertEqual(submitted, original)
            candidate = root / "candidate.patch"
            candidate.write_bytes(submitted)
            def run(argv):
                result = subprocess.run(argv, cwd=root, capture_output=True, timeout=10)
                return {"exit_code": result.returncode,
                        "stdout": result.stdout, "stderr": result.stderr}
            self.assertTrue(_apply_candidate_patch(run, ["git"], str(candidate)))
            self.assertEqual((root / "latin1.txt").read_bytes(), expected)

    def test_raw_submission_reaches_candidate_rejection_as_a_valid_wrong_answer(self):
        original = b"invalid git patch containing \xac\n"
        scorer = MagicMock()
        scorer.read_artifact.return_value = original
        private = {"evaluation_plan": {"cwd": "/workspace/repo", "timeout_ms": 600000}}
        request = SimpleNamespace(
            final_answer=[{"kind": "artifact", "artifact": {"digest": "original"}}],
            private_data=SimpleNamespace(model_dump=lambda: private),
            task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda: {"base_commit": "a" * 40})))
        sandbox = MagicMock()
        with patch("swe_verified.scorer._apply_candidate_patch", return_value=False):
            result = _run_swe(request, scorer, sandbox, "pytest")
        sandbox.write_file.assert_called_once_with("/workspace/.uenv-candidate.patch", original)
        self.assertEqual((result["status"], result["success"]), ("ok", False))
        self.assertEqual(result["report"]["reason"], "candidate_patch_rejected")

    def test_mixed_text_and_artifact_keeps_original_separator_and_bytes(self):
        scorer = MagicMock()
        scorer.read_artifact.return_value = b"raw \xac"
        answer = [{"kind": "text", "text": "caf\u00e9"},
                  {"kind": "artifact", "artifact": {"digest": "original"}}]
        self.assertEqual(_answer(SimpleNamespace(final_answer=answer), scorer),
                         b"caf\xc3\xa9\nraw \xac")


if __name__ == "__main__":
    unittest.main()
