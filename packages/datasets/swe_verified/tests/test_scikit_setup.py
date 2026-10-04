"""The compile probe needs executable scratch while sandbox /tmp stays noexec."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from swe_verified.dataset_adapter import evaluation_plan


class ScikitBuildDirectory(unittest.TestCase):
    def plan(self, **changes):
        row = dict(repo="scikit-learn/scikit-learn", version="0.22",
                   FAIL_TO_PASS=["sklearn/tests/test_a.py::test_a"], PASS_TO_PASS=[],
                   test_patch="diff --git a/sklearn/tests/test_a.py b/sklearn/tests/test_a.py\n",
                   workspace_path="/workspace/repo")
        row.update(changes)
        return evaluation_plan(row)

    def test_install_uses_workspace_scratch_and_preserves_exit_status(self):
        command = self.plan()["setup_argv"][0][2].split("; ", 1)[1]
        for exit_code in (0, 19):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root/"pip.py").write_text("""import os,pathlib,subprocess,sys
root=pathlib.Path.cwd().resolve();tmp=pathlib.Path(os.environ['TMPDIR'])
assert tmp.is_dir() and tmp.parent == root and tmp != root
assert sys.argv[1:] == ['install','-e','.','--no-build-isolation']
probe=tmp/'probe';probe.write_text('#!/bin/sh\\nexit 0\\n');probe.chmod(0o700)
assert subprocess.run([str(probe)]).returncode == 0
(root/'scratch.txt').write_text(str(tmp))
sys.exit(int(os.environ['FAKE_PIP_EXIT']))
""")
                result = subprocess.run(['bash','-c',command], cwd=root,
                    env=dict(os.environ, PYTHONPATH=str(root), TMPDIR='/nonexistent-noexec',
                             FAKE_PIP_EXIT=str(exit_code), PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ['PATH']))
                self.assertEqual(result.returncode, exit_code)
                scratch=Path((root/'scratch.txt').read_text())
                self.assertFalse(scratch.exists())

    def test_explicit_install_and_test_selection_are_preserved(self):
        plan=self.plan(install_cmd='custom-install')
        self.assertTrue(plan['setup_argv'][0][2].endswith('custom-install'))
        self.assertEqual(plan['test_argv'], self.plan()['test_argv'])
        self.assertTrue(plan['test_argv'][2].endswith('sklearn/tests/test_a.py'))


if __name__ == '__main__':
    unittest.main()
