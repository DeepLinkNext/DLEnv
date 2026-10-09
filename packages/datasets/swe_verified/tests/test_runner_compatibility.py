"""Native collection and error printing retain original IDs and failures."""
import io
import runpy
import sys
import unittest
import shlex
from unittest.mock import patch
from swe_verified.dataset_adapter import evaluation_plan, _DJANGO_TEST_RUNNER, _LEGACY_PYTEST_RUNNER

class RunnerCompatibility(unittest.TestCase):
    def test_empty_author_id_uses_invocation_runner_and_original_selector(self):
        row=dict(repo="astropy/astropy",version="1.3",workspace_path="/workspace/repo",FAIL_TO_PASS=["tests/test_units.py::test_change"],PASS_TO_PASS=["tests/test_units.py::test_roundtrip[]"],test_patch="diff --git a/tests/test_units.py b/tests/test_units.py\n")
        plan=evaluation_plan(row)
        argv=shlex.split(plan['test_argv'][2].split('; ',1)[1])
        self.assertEqual(argv[:3],['python','-c',_LEGACY_PYTEST_RUNNER])
        self.assertIn('tests/test_units.py',argv)
        self.assertEqual(argv[-2:],['-o','console_output_style=classic'])
        self.assertEqual(row['PASS_TO_PASS'],['tests/test_units.py::test_roundtrip[]'])
        self.assertEqual(plan['timeout_ms'],600000)

    def test_django_failure_parameter_does_not_abort_report_or_hide_error(self):
        class Parameter:
            def __repr__(self):raise RuntimeError('unsafe parameter representation')
        class Case(unittest.TestCase):
            def runTest(self):
                with self.subTest(parameter=Parameter()):raise ValueError('original test failure')
        stream=io.StringIO();out={}
        def invoke(*args,**kwargs):
            out['result']=unittest.TextTestRunner(stream=stream,verbosity=2).run(Case())
        original=unittest.TextTestResult.getDescription
        try:
            with patch.object(runpy,'run_path',side_effect=invoke),patch.object(sys,'argv',['python','queries']):exec(compile(_DJANGO_TEST_RUNNER,'runner','exec'),{})
        finally:unittest.TextTestResult.getDescription=original
        text=stream.getvalue();self.assertIn('Ran 1 test',text);self.assertIn('FAILED (errors=1)',text)
        self.assertIn('ValueError: original test failure',text)
        self.assertFalse(out['result'].wasSuccessful());self.assertEqual(len(out['result'].errors),1)

    def test_django_normal_output_and_explicit_command_unchanged(self):
        row=dict(repo='django/django',workspace_path='/workspace/repo',FAIL_TO_PASS=['queries.Test.test_a'],PASS_TO_PASS=[],test_patch='diff --git a/tests/queries/tests.py b/tests/queries/tests.py\n')
        plan=evaluation_plan(row)
        self.assertIn(_DJANGO_TEST_RUNNER,plan['test_argv'])
        self.assertEqual(plan['test_argv'][-1],'queries')
        explicit=evaluation_plan(dict(row,test_cmd='python custom.py'))
        self.assertTrue(explicit['test_argv'][2].endswith('python custom.py'))
