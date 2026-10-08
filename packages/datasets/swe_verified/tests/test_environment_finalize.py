"""Explicit patch artifacts survive the environment finalization boundary."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from swe_verified.environment import SweVerifiedEnvironment
from swe_verified.scorer import _answer

class FinalizeSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.environment = object.__new__(SweVerifiedEnvironment)
        self.environment.workspace = MagicMock()
        self.task = SimpleNamespace(input=SimpleNamespace(workspace_path="/workspace/repo", base_commit="a"*40))

    def artifact(self, size=1667):
        return {"kind": "artifact", "artifact": {"uri": "uenv://attempt/patch", "digest": "sha256:"+"b"*64, "size_bytes": size, "media_type": "text/x-diff"}}

    def test_explicit_artifact_reaches_scorer_without_workspace_export(self):
        answer = [self.artifact()]
        with patch("uenv.sdk.workspace.export_git_patch") as export:
            actual = self.environment.finalize(self.task, answer)
        self.assertIs(actual, answer)
        export.assert_not_called()
        scorer = MagicMock(); scorer.read_artifact.return_value = b"diff --git a/file b/file\n"
        self.assertEqual(_answer(SimpleNamespace(final_answer=actual), scorer), b"diff --git a/file b/file\n")
        scorer.read_artifact.assert_called_once_with(answer[0]["artifact"])

    def test_legitimate_empty_artifact_is_preserved(self):
        answer = [self.artifact(size=0)]
        with patch("uenv.sdk.workspace.export_git_patch") as export:
            self.assertIs(self.environment.finalize(self.task, answer), answer)
        export.assert_not_called()

    def test_artifact_read_integrity_failure_still_propagates(self):
        answer = self.environment.finalize(self.task, [self.artifact()])
        scorer = MagicMock(); scorer.read_artifact.side_effect = ValueError("ARTIFACT_INTEGRITY_ERROR")
        with self.assertRaisesRegex(ValueError, "ARTIFACT_INTEGRITY_ERROR"):
            _answer(SimpleNamespace(final_answer=answer), scorer)

    def test_no_explicit_artifact_exports_workspace_diff(self):
        ref = self.artifact(size=0)["artifact"]
        for answer in ([], [{"kind": "text", "text": "Finished editing repository files."}]):
            with self.subTest(answer=answer), patch("uenv.sdk.workspace.export_git_patch", return_value=ref) as export:
                actual = self.environment.finalize(self.task, answer)
            export.assert_called_once_with(self.environment.workspace, cwd="/workspace/repo", base="a"*40, include_untracked=True)
            self.assertEqual(actual, [{"kind": "artifact", "artifact": ref}])

if __name__ == "__main__": unittest.main()
