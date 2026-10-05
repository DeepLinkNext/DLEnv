import pathlib
import subprocess
import tempfile
import unittest

from swe_verified.scorer import _apply_candidate_patch


class OfficialCandidateApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.git = ["git", "-c", "user.name=fixture", "-c",
                    "user.email=fixture@example.invalid", "-c", "core.hooksPath=/dev/null"]
        self.execute(self.git + ["init"])
        self.file = self.root / "sample.txt"
        self.file.write_text("".join(f"line{i}\n" for i in range(1, 31)))
        self.execute(self.git + ["add", "."])
        self.execute(self.git + ["commit", "-m", "base"])
        self.base = self.execute(self.git + ["rev-parse", "HEAD"])["stdout"].decode().strip()
        self.patch = pathlib.Path(self.tmp.name) / "candidate.patch"
        self.commands = []

    def tearDown(self):
        self.tmp.cleanup()

    def execute(self, argv):
        result = subprocess.run(argv, cwd=self.root, capture_output=True, timeout=15)
        if hasattr(self, "commands"):
            self.commands.append(argv)
        return dict(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    def candidate(self, before="line15\n", after="fixed15\n"):
        self.file.write_text(self.file.read_text().replace(before, after))
        self.patch.write_bytes(self.execute(self.git + ["diff"])["stdout"])
        self.assertEqual(self.execute(self.git + ["reset", "--hard", self.base])["exit_code"], 0)

    def test_standard_patch_changes_the_real_repository(self):
        self.candidate()
        self.assertTrue(_apply_candidate_patch(self.execute, self.git, str(self.patch)))
        self.assertIn("fixed15\n", self.file.read_text())
        self.assertFalse(any("checkout" in argv for argv in self.commands))

    def test_threeway_preserves_independent_context_changes(self):
        self.candidate()
        self.file.write_text(self.file.read_text().replace("line12\n", "changed12\n"))
        self.execute(self.git + ["add", "."])
        self.execute(self.git + ["commit", "-m", "independent-change"])
        self.assertTrue(_apply_candidate_patch(self.execute, self.git, str(self.patch)))
        self.assertIn("changed12\n", self.file.read_text())
        self.assertIn("fixed15\n", self.file.read_text())

    def test_official_patch_fallback_accepts_transport_without_final_lf(self):
        self.candidate()
        self.patch.write_bytes(self.patch.read_bytes().rstrip(b"\n"))
        original = self.patch.read_bytes()
        self.assertTrue(_apply_candidate_patch(self.execute, self.git, str(self.patch)))
        self.assertIn("fixed15\n", self.file.read_text())
        self.assertEqual(self.patch.read_bytes(), original)
        self.assertTrue(any(argv[0] == "patch" for argv in self.commands))

    def test_partial_reject_state_is_restored_before_patch_fallback(self):
        self.candidate()
        second = self.root / "second.txt"
        second.write_text("original-second\n")
        self.execute(self.git + ["add", "."])
        self.execute(self.git + ["commit", "-m", "second-file"])
        self.patch.write_bytes(self.patch.read_bytes() + b"diff --git a/second.txt b/second.txt\n--- a/second.txt\n+++ b/second.txt\n@@ -1 +1 @@\n-not-the-original\n+modified\n")
        checked = []
        def execute(argv):
            result = self.execute(argv)
            if "--reject" in argv:
                checked.append("fixed15\n" in self.file.read_text())
            return result
        def before_execute(argv):
            if argv[0] == "patch":
                checked.append("line15\n" in self.file.read_text() and "fixed15\n" not in self.file.read_text())
            return execute(argv)
        self.assertFalse(_apply_candidate_patch(before_execute, self.git, str(self.patch)))
        self.assertEqual(checked, [True, True])
        self.assertEqual(second.read_text(), "original-second\n")

    def test_reverse_check_verifies_complete_application_after_nonzero_exit(self):
        self.candidate()
        def execute(argv):
            if argv[0] == "patch":
                applied = self.execute(self.git + ["apply", str(self.patch)])
                self.assertEqual(applied["exit_code"], 0)
                return dict(exit_code=1, stdout=b"", stderr=b"")
            if "apply" in argv and "--reverse" not in argv:
                return dict(exit_code=1, stdout=b"", stderr=b"")
            return self.execute(argv)
        self.assertTrue(_apply_candidate_patch(execute, self.git, str(self.patch)))
        self.assertIn("fixed15\n", self.file.read_text())

    def test_invalid_patch_is_unsolved_and_preserves_input_bytes(self):
        self.patch.write_bytes(b"not a unified patch\n")
        before = self.file.read_bytes()
        self.assertFalse(_apply_candidate_patch(self.execute, self.git, str(self.patch)))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.patch.read_bytes(), b"not a unified patch\n")


if __name__ == "__main__":
    unittest.main()
