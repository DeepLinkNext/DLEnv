"""Real Git regression for SWE-bench hidden-test restoration semantics."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from swe_verified.scorer import _restore_test_files


class HiddenTestRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git = ["git", "--literal-pathspecs", "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        self.run_git("init", "-q")
        self.write("production.py", "value = 1\n")
        self.write("tests/test file.py", "original = 1\n")
        self.run_git("add", ".")
        self.run_git("commit", "-qm", "baseline")
        self.base = self.run_git("rev-parse", "HEAD")["stdout"].decode().strip()

    def write(self, path, text):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def execute(self, argv):
        r = subprocess.run(argv, cwd=self.root, capture_output=True)
        return dict(exit_code=r.returncode, stdout=r.stdout, stderr=r.stderr)

    def run_git(self, *args):
        result = self.execute(self.git + list(args))
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        return result

    def test_restore_overlap_and_added_test_preserves_production_and_head(self):
        self.write("tests/test file.py", "official = 2\n")
        self.write("tests/new.py", "official_new = 3\n")
        self.run_git("add", ".")
        patch = self.run_git("diff", "--cached", "--binary")["stdout"]
        hidden = self.root / "hidden.patch"
        self.run_git("reset", "--hard", self.base)
        hidden.write_bytes(patch)
        self.write("tests/test file.py", "candidate_changed_test = 4\n")
        self.write("tests/new.py", "candidate_new_test = 5\n")
        self.write("production.py", "value = 42\n")
        self.assertTrue(_restore_test_files(self.execute, self.git, self.base, str(hidden)))
        self.run_git("apply", "--", str(hidden))
        self.assertEqual((self.root / "tests/test file.py").read_text(), "official = 2\n")
        self.assertEqual((self.root / "tests/new.py").read_text(), "official_new = 3\n")
        self.assertEqual((self.root / "production.py").read_text(), "value = 42\n")
        self.assertEqual(self.run_git("rev-parse", "HEAD")["stdout"].decode().strip(), self.base)

    def test_no_paths_never_checks_out_whole_repository(self):
        calls = []
        def empty(argv):
            calls.append(argv)
            return dict(exit_code=0, stdout=b"", stderr=b"")
        self.assertTrue(_restore_test_files(empty, self.git, self.base, "empty.patch"))
        self.assertTrue(all("--numstat" in c for c in calls))

    def test_invalid_paths_never_reach_checkout_or_clean(self):
        for path in (b"../outside", b"/absolute", b".git/config", b"dir/../outside"):
            calls = []
            def invalid(argv):
                calls.append(argv)
                return dict(exit_code=0, stdout=b"1\t1\t"+path+b"\0", stderr=b"")
            self.assertFalse(_restore_test_files(invalid, self.git, self.base, "bad.patch"))
            self.assertEqual(len(calls), 1)

    def test_renamed_hidden_test_restores_source_and_destination(self):
        original = "".join(f"case_{i} = {i}\n" for i in range(30))
        old = "tests/test file.py"
        new = 'tests/renamed "test".py'
        self.write(old, original)
        self.run_git("add", old)
        self.run_git("commit", "-qm", "rename fixture")
        self.base = self.run_git("rev-parse", "HEAD")["stdout"].decode().strip()
        self.run_git("mv", old, new)
        self.write(new, original + "official_added = 42\n")
        self.run_git("add", new)
        patch = self.run_git("diff", "--cached", "--find-renames", "--binary")["stdout"]
        self.assertIn(b"rename from ", patch)
        self.run_git("reset", "--hard", self.base)
        hidden = self.root / "rename.patch"
        hidden.write_bytes(patch)
        self.write(old, "candidate_changed_test = 4\n")
        self.write(new, "candidate_destination = 5\n")
        self.write("production.py", "value = 42\n")
        self.assertTrue(_restore_test_files(self.execute, self.git, self.base, str(hidden)))
        self.run_git("apply", "--", str(hidden))
        self.assertFalse((self.root / old).exists())
        self.assertEqual((self.root / new).read_text(), original + "official_added = 42\n")
        self.assertEqual((self.root / "production.py").read_text(), "value = 42\n")
        self.assertEqual(self.run_git("rev-parse", "HEAD")["stdout"].decode().strip(), self.base)

    def test_reverse_metadata_failure_does_not_restore_partial_paths(self):
        calls = []
        def metadata(argv):
            calls.append(argv)
            if "--reverse" in argv:
                return dict(exit_code=1, stdout=b"", stderr=b"invalid reverse patch")
            return dict(exit_code=0, stdout=b"1\t1\ttests/new.py\0", stderr=b"")
        self.assertFalse(_restore_test_files(metadata, self.git, self.base, "hidden.patch"))
        self.assertFalse(any("checkout" in c or "clean" in c for c in calls))
