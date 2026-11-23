"""SWE-Smith publication and scoring must preserve official task semantics."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from unittest.mock import MagicMock
from types import SimpleNamespace
import sys

from uenv.sdk.package_loader import load_package

ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / "packages/datasets/swe_smith")
from swe_smith.dataset_adapter import SweSmithAdapter, prepare_row
from swe_smith.scorer import scoring_base
from swe_smith.official import grade
from swe_smith.official import installation_argv
import swe_smith.scorer as scoring
from uenv.sdk.errors import RpcError


class SweSmithPublicationTests(unittest.TestCase):
    def test_official_checkout_installs_in_environment_and_after_candidate(self):
        row = {"instance_id": "pytest-dev__iniconfig.16793ead.example", "repo": "swesmith/pytest-dev__iniconfig.16793ead",
               "base_commit": "a" * 40, "problem_statement": "fix", "FAIL_TO_PASS": ["test_a.py::test_a"],
               "PASS_TO_PASS": []}
        prepared = prepare_row(row, SweSmithAdapter())
        setup = installation_argv(row["repo"])
        self.assertIn('source /opt/miniconda3/bin/activate testbed', setup[0][2])
        self.assertIn('python -m pip install -e .', setup[0][2])
        self.assertEqual(prepared['setup_argv'], setup)
        self.assertEqual(prepared['evaluation_plan']['setup_argv'], setup)
        self.assertEqual(prepared['evaluation_plan']['cwd'], '/workspace/repo')
        self.assertNotIn('cd /testbed', setup[0][2])
        self.assertEqual(prepared['FAIL_TO_PASS'], row['FAIL_TO_PASS'])

    def test_pandas_checkout_bounds_native_build_in_environment_and_scoring(self):
        row = {
            "instance_id": "pandas-dev__pandas.95280573.example",
            "repo": "swesmith/pandas-dev__pandas.95280573",
            "base_commit": "1baca4cb778ce229e139894eec7de854a037a3bd",
            "problem_statement": "fix",
            "FAIL_TO_PASS": ["test_a.py::test_a"],
            "PASS_TO_PASS": [],
        }
        prepared = prepare_row(row, SweSmithAdapter())
        setup = prepared["setup_argv"]
        self.assertEqual(prepared["evaluation_plan"]["setup_argv"], setup)
        self.assertIn(
            "python -m pip install -ve . --no-build-isolation -Ceditable-verbose=true -Ccompile-args=-j1",
            setup[0][2].splitlines(),
        )

    def test_non_python_profiles_without_install_extension_prepare(self):
        for repo in ('swesmith/ariga__atlas.1afaaba2',
                     'swesmith/markedjs__marked.dbf29d91'):
            with self.subTest(repo=repo):
                row = {'instance_id': repo.split('/', 1)[1] + '.example',
                       'repo': repo, 'base_commit': 'a' * 40,
                       'problem_statement': 'fix', 'FAIL_TO_PASS': ['target'],
                       'PASS_TO_PASS': []}
                prepared = prepare_row(row, SweSmithAdapter())
                self.assertEqual(prepared['setup_argv'], [])
                self.assertEqual(prepared['evaluation_plan']['setup_argv'], [])
                self.assertEqual(prepared['FAIL_TO_PASS'], ['target'])
                from swe_smith.official import profile
                self.assertEqual(prepared['evaluation_plan']['test_argv'],
                                 ['bash', '-c' if 'ariga__atlas' in repo else '-lc', profile(repo).test_cmd])

    def test_malformed_install_extension_is_not_treated_as_absent(self):
        for commands in (None, False, 0, '', 'python -m pip install -e .', ['']):
            with self.subTest(commands=commands), patch(
                    'swe_smith.official.profile', return_value=SimpleNamespace(install_cmds=commands)):
                with self.assertRaisesRegex(ValueError, 'SWE_SMITH_INVALID_INSTALL_COMMANDS'):
                    installation_argv('invalid')

    def test_unknown_profile_is_still_rejected(self):
        with self.assertRaises(KeyError):
            installation_argv('swesmith/unregistered-profile')

    def test_explicit_preparation_and_scoring_plan_are_not_overwritten(self):
        setup = [['python', 'prepare.py']]
        plan = {'setup_argv': [['python', 'build.py']], 'test_argv': ['python', 'tests.py'],
                'cwd': '/workspace/repo', 'timeout_ms': 1000}
        row = {'instance_id': 'custom', 'repo': 'swesmith/custom', 'base_commit': 'a' * 40,
               'problem_statement': 'fix', 'FAIL_TO_PASS': ['test_a'], 'PASS_TO_PASS': [],
               'setup_argv': setup, 'evaluation_plan': plan}
        prepared = prepare_row(row, SweSmithAdapter())
        self.assertEqual(prepared['setup_argv'], setup)
        self.assertEqual(prepared['evaluation_plan'], plan)
        self.assertEqual(row['setup_argv'], setup)

    def test_infrastructure_errors_preserve_stable_category(self):
        workspace = MagicMock()
        reference = {'uri': 'uenv-file://sha256:' + 'a' * 64, 'digest': 'sha256:' + 'a' * 64,
                     'size_bytes': 31, 'media_type': 'application/json'}
        workspace.export_file.return_value = reference
        scorer = scoring.SweSmithScorer(workspace=workspace, workspace_factory=MagicMock(),
            read_artifact=MagicMock(), read_trajectory=MagicMock(), copy_artifact=MagicMock())
        request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(repo='swesmith/example')))
        for code in ('TEST_EXECUTION_REPOSITORY_SETUP_FAILED', 'SWE_SMITH_TEST_RESTORE_FAILED', 'TEST_EXECUTION_PRE_TEST_FAILED'):
            with self.subTest(code=code), patch.object(scoring, 'prepare_repository'), patch.object(
                    scoring, '_run_swe', return_value=scoring._error(code, {'private': 'not-for-transport'})):
                with self.assertRaises(RpcError) as raised:
                    scorer.score(request)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(raised.exception.diagnostic_ref, reference)
                self.assertNotIn('not-for-transport', str(raised.exception))
        self.assertEqual(workspace.export_file.call_count, 3)

    def test_scoring_reset_preserves_editable_metadata_and_removes_untracked_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.STDOUT)
            git('init'); git('config', 'user.name', 'UEnv test'); git('config', 'user.email', 'test@invalid')
            (root / '.gitignore').write_text('*.egg-info/\n')
            (root / 'source.py').write_text('value = 1\n')
            git('add', '.'); git('commit', '-m', 'fixture')
            base = git('rev-parse', 'HEAD').decode().strip()
            (root / 'example.egg-info').mkdir()
            (root / 'example.egg-info/PKG-INFO').write_text('editable metadata')
            (root / 'untracked').write_text('remove')
            setup = [sys.executable, '-c', 'from pathlib import Path; assert Path("example.egg-info/PKG-INFO").is_file(); assert not Path("untracked").exists()']
            data = {'base_commit': base, 'repo': 'swesmith/fixture'}
            task_input = SimpleNamespace(model_dump=lambda: data, setup_argv=[setup], repo=data['repo'])
            plan = {'cwd': str(root), 'timeout_ms': 30000, 'setup_argv': [],
                    'test_argv': [sys.executable, '-c', 'print("passed")']}
            private = {'evaluation_plan': plan, 'test_patch': None, 'fail_to_pass': ['test'], 'pass_to_pass': []}
            request = SimpleNamespace(task=SimpleNamespace(input=task_input),
                                      private_data=SimpleNamespace(model_dump=lambda: private), final_answer=[])
            captures = root / '.git/uenv-workspace'; captures.mkdir()
            def run(argv, timeout, *, cwd):
                argv = [str(captures / Path(v).name) if v.startswith('/workspace/.uenv-') else v for v in argv]
                result = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout/1000)
                return dict(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)
            workspace = SimpleNamespace(run=run,
                write_file=lambda path, content: (captures / Path(path).name).write_bytes(content),
                read_file=lambda path: (captures / Path(path).name).read_bytes())
            with patch.object(scoring, 'scoring_base', return_value=base), patch(
                    'swe_smith.official.profile', return_value=SimpleNamespace(_is_test_path=lambda *args: False)), patch(
                    'swe_smith.official.grade', return_value={'success': True, 'tests_run': 1, 'tests_passed': 1, 'per_test': {}}):
                result = scoring._run_swe(request, SimpleNamespace(), workspace, 'pytest')
            self.assertEqual(result['status'], 'ok')
            self.assertTrue(result['success'])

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
            broken = submission.replace('@@ -1 +1 @@', '@@ -1,9 +1,9 @@')
            for name, answer, expected in (("fixed", submission, True),
                                            ("missing_newline", submission.rstrip('\n'), True),
                                            ("bad_hunk", broken, False),
                                            ("empty", "", False)):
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
                sandbox=SimpleNamespace(run=sandbox_run,write_file=write_file,
                    read_file=lambda path: (workspace / Path(path).name).read_bytes())
                values={"test_patch":None,"fail_to_pass":["test_fix.py::test_answer"],"pass_to_pass":[],
                    "evaluation_plan":{"timeout_ms":10000,"setup_argv":[],"cwd":cwd,"test_argv":[sys.executable,"-c",
                        "import test_fix; test_fix.check(); print('test_fix.py::test_answer PASSED')"]}}
                input_values={"base_commit":base,"repo":"swesmith/oauthlib__oauthlib.1fd52536"}
                request=SimpleNamespace(private_data=SimpleNamespace(model_dump=lambda:values),
                    task=SimpleNamespace(input=SimpleNamespace(model_dump=lambda:input_values, setup_argv=[], repo=input_values['repo'])),
                    final_answer=[{"kind":"text","text":answer}])
                result=scoring._run_swe(request,SimpleNamespace(),sandbox,"pytest")
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["success"], expected, result)
                self.assertFalse((repo / "test_fix.py").exists())
                self.assertEqual(request.final_answer[0]['text'], answer)
                if name == 'bad_hunk':
                    self.assertEqual(result['report']['reason'], 'candidate_patch_rejected')
                    self.assertEqual(result['tests_run'], 0)


if __name__ == '__main__':
    unittest.main()
