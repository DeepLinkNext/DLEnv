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
