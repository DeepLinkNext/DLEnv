"""Official profile selection and actual missing/old dependency rejection."""
import contextlib
import io
import sys
import types
import importlib.metadata
import shlex
import unittest
from unittest.mock import patch

from swe_verified.dataset_adapter import evaluation_plan, pytest_test_files, _MATPLOTLIB36_BUILD_REQUIREMENTS, _MATPLOTLIB37_BUILD_REQUIREMENTS


class MatplotlibSetupContract(unittest.TestCase):
    def plan(self, **changes):
        row = dict(repo="matplotlib/matplotlib", version="3.6",
                   FAIL_TO_PASS=["tests/test_a.py::test_fix"], PASS_TO_PASS=[],
                   test_patch="diff --git a/lib/matplotlib/tests/test_a.py b/lib/matplotlib/tests/test_a.py\n",
                   workspace_path="/workspace/repo")
        row.update(changes)
        return evaluation_plan(row)

    def test_default36_checks_then_installs_and_keeps_tests(self):
        plan = self.plan()
        command = plan["setup_argv"][0][2]
        words = shlex.split(command.removeprefix("source /opt/miniconda3/bin/activate testbed; "))
        self.assertEqual(words[:3], ["python", "-c", _MATPLOTLIB36_BUILD_REQUIREMENTS])
        self.assertEqual(words[3:], ["&&", "python", "-m", "pip", "install", "--no-build-isolation", "-e", "."])
        self.assertTrue(plan["test_argv"][2].endswith("lib/matplotlib/tests/test_a.py"))
        self.assertEqual(plan["pre_test_argv"], [])

    def test_explicit_and_other_profiles_unchanged(self):
        self.assertTrue(self.plan(install_cmd="custom-install")["setup_argv"][0][2].endswith("custom-install"))
        self.assertTrue(self.plan(version="3.5")["setup_argv"][0][2].endswith("pip install -e ."))
        self.assertTrue(self.plan(repo="pydata/xarray")["setup_argv"][0][2].endswith("pip install -e ."))
        self.assertTrue(self.plan(test_cmd="pytest custom.py")["test_argv"][2].endswith("pytest custom.py"))

    def test_file_selection_deduplicates_and_rejects_escape(self):
        patch_text="diff --git a/lib/matplotlib/tests/test_a.py b/lib/matplotlib/tests/test_a.py\n"*2
        self.assertEqual(pytest_test_files(patch_text), ["lib/matplotlib/tests/test_a.py"])
        with self.assertRaises(ValueError):pytest_test_files("diff --git a/x b/lib/matplotlib/tests/../x.py\n")
        with self.assertRaises(ValueError):pytest_test_files("diff --git a/README.md b/README.md\n")

    def test_old_matplotlib_and_astropy_select_patched_files_not_parameter_ids(self):
        for repo,version,path in [('matplotlib/matplotlib','3.3','lib/matplotlib/tests/test_a.py'),('astropy/astropy','5.2','astropy/io/tests/test_a.py')]:
            row=dict(repo=repo,version=version,workspace_path='/workspace/repo',
                     FAIL_TO_PASS=[path+'::test_parameter[obsolete-node-id]'],PASS_TO_PASS=[],
                     test_patch='diff --git a/'+path+' b/'+path+'\n')
            self.assertIn(path, shlex.split(evaluation_plan(row)['test_argv'][2]))
            self.assertNotIn('obsolete-node-id',evaluation_plan(row)['test_argv'][2])
            self.assertEqual(row['FAIL_TO_PASS'],[path+'::test_parameter[obsolete-node-id]'])
            row['test_cmd']='pytest explicit-test.py'
            self.assertTrue(evaluation_plan(row)['test_argv'][2].endswith('pytest explicit-test.py'))

    def test_other_pytest_repos_select_files_and_keep_grading_ids(self):
        for repo in ['pydata/xarray', 'psf/requests', 'scikit-learn/scikit-learn', 'sphinx-doc/sphinx']:
            ids=['tests/test_a.py::test_auth[test-test-Basic dGVzdDpwYXNz]']
            row=dict(repo=repo,version='1.0',FAIL_TO_PASS=ids,PASS_TO_PASS=[],
                     test_patch='diff --git a/tests/test_a.py b/tests/test_a.py\n',
                     workspace_path='/workspace/repo')
            self.assertTrue(evaluation_plan(row)['test_argv'][2].endswith(' tests/test_a.py'))
            self.assertEqual(row['FAIL_TO_PASS'],ids)
        for path in ['/absolute.py','../escape.py','-option.py']:
            with self.assertRaises(ValueError):pytest_test_files('diff --git a/a.py b/'+path+'\n')

    def check(self, versions):
        def version(name):
            if name not in versions:
                raise importlib.metadata.PackageNotFoundError(name)
            return versions[name]
        with patch("importlib.metadata.version", version), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                exec(_MATPLOTLIB36_BUILD_REQUIREMENTS, {})
        return result.exception.code

    def test_actual_checker_satisfied(self):
        self.assertEqual(self.check(dict(certifi="2024.2.2", numpy="1.25.2", setuptools_scm="7.1.0")), 0)

    def test_actual_checker_missing_or_old_rejected(self):
        self.assertEqual(self.check(dict(numpy="1.25.2", setuptools_scm="7.1.0")), 101)
        self.assertEqual(self.check(dict(certifi="2024.2.2", numpy="1.18", setuptools_scm="7.1.0")), 112)

    def check37(self, module):
        versions=dict(certifi='2025.1.31',numpy='1.25.2',setuptools_scm='7.1.0')
        with patch('importlib.metadata.version',side_effect=versions.__getitem__), patch.dict(sys.modules,{'pybind11':module}):
            with self.assertRaises(SystemExit) as result:exec(_MATPLOTLIB37_BUILD_REQUIREMENTS,{})
        return result.exception.code

    def test37_actual_checker_requires_existing_sufficient_pybind_module(self):
        self.assertEqual(self.check37(types.SimpleNamespace(__version__='2.13.6')),0)
        self.assertEqual(self.check37(types.SimpleNamespace(__version__='2.5.0')),142)
        self.assertEqual(self.check37(None),141)
        command=self.plan(version='3.7')['setup_argv'][0][2]
        self.assertIn('--no-build-isolation',command)
        self.assertIn(shlex.quote(_MATPLOTLIB37_BUILD_REQUIREMENTS),command)


if __name__ == "__main__":
    unittest.main()
