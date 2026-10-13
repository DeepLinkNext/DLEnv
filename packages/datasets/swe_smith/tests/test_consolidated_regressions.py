from types import SimpleNamespace
from unittest.mock import patch
import pytest
from swe_smith.scorer import _answer,_run_test
from swe_smith.official import test_argv as official_test_argv,installation_argv
from uenv.sdk.errors import RpcError

def test_artifact_patch_keeps_non_utf8_git_bytes():
    data=b"diff --git a/font b/font\n-old \xff\n+new \xfe\n"
    request=SimpleNamespace(final_answer=[{'kind':'artifact','artifact':{'test':'reference'}}])
    assert _answer(request,SimpleNamespace(read_artifact=lambda ref:data))==data

def test_mypy_selects_every_original_target_as_a_separate_node():
    row={'repo':'swesmith/python__mypy.e93f06ce','FAIL_TO_PASS':['mypy/test/testcheck.py::TypeCheckSuite::failing'], 'PASS_TO_PASS':['mypy/test/testcheck.py::TypeCheckSuite::existing','mypy/test/testcheck.py::TypeCheckSuite::failing']}
    argv=official_test_argv(row)
    assert argv[-2:]==['mypy/test/testcheck.py::TypeCheckSuite::failing','mypy/test/testcheck.py::TypeCheckSuite::existing']
    assert argv[2].endswith(' -- "$@"')
    assert ' -k' not in argv[2]

def test_cloudpickle_legacy_backend_and_dataset_task_home_install():
    cloud=installation_argv('swesmith/cloudpipe__cloudpickle.6220b0ce')[0][2]
    assert "'flit_core>=3.4,<4'" in cloud and '--no-build-isolation -e .' in cloud
    dataset=installation_argv('swesmith/pudo__dataset.5c2dc8d3')[0][2]
    assert 'python setup.py install --user' in dataset

def test_rpc_timeout_retains_partial_test_output():
    class Workspace:
        def __init__(self):self.files={}
        def write_file(self,path,data):self.files[path]=data
        def read_file(self,path):return self.files[path]
        def run(self,argv,timeout_ms,cwd):
            self.files['/workspace/.uenv-test.stdout']=b'case::one PASSED\n'
            self.files['/workspace/.uenv-test.stderr']=b'partial progress\n'
            raise RpcError('PROCESS_TIMEOUT')
    result=_run_test(Workspace(),['pytest'],25,'/workspace/repo')
    assert result['timed_out'] and result['exit_code']==-1
    assert b'PASSED' in result['stdout'] and b'partial' in result['stderr']


def test_hidden_test_restore_retains_exact_profile_exclusions():
    from swe_smith.official import restored_test_paths
    repository = SimpleNamespace(install_cmds=['rm tests/test_optional.py'],
                                 _is_test_path=lambda folder, name: folder == 'tests')
    paths = ['package.py', 'tests/test_hidden.py', 'tests/test_optional.py']
    with patch('swe_smith.official.profile', return_value=repository):
        assert restored_test_paths('repo', paths, ['tests/test_hidden.py::test_one']) == ['tests/test_hidden.py']
        with pytest.raises(ValueError, match='SWE_SMITH_EXCLUDED_GRADED_TEST'):
            restored_test_paths('repo', paths, ['tests/test_optional.py::test_required'])


def test_go_runner_preserves_image_path_without_changing_official_command():
    from swe_smith.official import profile
    row = {'repo': 'swesmith/ariga__atlas.1afaaba2', 'instance_id': 'ariga__atlas.1afaaba2.example'}
    assert official_test_argv(row) == ['bash', '-c', profile(row['repo']).test_cmd]


@pytest.mark.parametrize('repo', ['swesmith/stanfordnlp__dspy.651a4c71',
                                 'swesmith/Project-MONAI__MONAI.a09c1f08'])
def test_missing_image_test_driver_is_installed_in_task_home(repo):
    script = installation_argv(repo)[0][2]
    assert script.endswith('python -m pip install --user pytest==8.3.5')
    assert script.index('activate testbed') < script.index('pip install')


def test_sunpy_refreshes_public_iers_data_without_disabling_warnings():
    script = installation_argv('swesmith/sunpy__sunpy.f8edfd5c')[0][2]
    assert script.endswith('python -m pip install --user astropy-iers-data==0.2026.10.12.1.3.27')
    assert 'pip install -e ".[dev]"' in script
    assert 'filterwarnings' not in script and 'auto_max_age' not in script


def test_pytest_traceback_change_preserves_selection_and_warning_policy():
    from swe_smith.official import test_command
    row = {'repo': 'swesmith/sunpy__sunpy.f8edfd5c', 'instance_id': 'example'}
    repository = SimpleNamespace(get_test_cmd=lambda row: (
        'pytest --disable-warnings --tb=no --verbose tests/a.py tests/b.py', None))
    with patch('swe_smith.official.profile', return_value=repository):
        assert test_command(row) == 'pytest --disable-warnings --tb=short --verbose tests/a.py tests/b.py'


@pytest.mark.parametrize('changed', ['bin/main.js', 'test/unit/test.js'])
def test_marked_unremoved_test_form_keeps_bug_commit_and_rejects_test_changes(tmp_path, changed):
    import subprocess
    from swe_smith.scorer import scoring_base
    from swe_smith.official import profile
    repo = 'swesmith/markedjs__marked.dbf29d91'

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()

    def run(argv):
        q = subprocess.run(argv, cwd=tmp_path, capture_output=True)
        return dict(exit_code=q.returncode, stdout=q.stdout, stderr=q.stderr)

    git('init', '-q'); git('config', 'user.name', 'UEnv test')
    git('config', 'user.email', 'test@invalid')
    for name in ['bin/main.js', 'test/unit/test.js']:
        f = tmp_path / name; f.parent.mkdir(parents=True, exist_ok=True); f.write_text('original\n')
    git('add', '.'); git('commit', '-qm', 'Clean baseline')
    parent = git('rev-parse', 'HEAD')
    (tmp_path / changed).write_text('bug\n')
    git('add', '.'); git('commit', '-qm', 'Bug Patch')
    base = git('rev-parse', 'HEAD')
    if changed.startswith('test/'):
        assert profile(repo)._is_test_path('test/unit', 'test.js')
        with pytest.raises(ValueError, match='SWE_SMITH_UNEXPECTED_TASK_COMMIT'):
            scoring_base(base, ['git'], run, repo=repo)
    else:
        assert scoring_base(base, ['git'], run, repo=repo) == base
        assert base != parent
        for other in [None, 'swesmith/ariga__atlas.1afaaba2']:
            with pytest.raises(ValueError, match='SWE_SMITH_UNEXPECTED_TASK_COMMIT'):
                scoring_base(base, ['git'], run, repo=other)
        with pytest.raises(ValueError):
            scoring_base(parent, ['git'], run, repo=repo)
