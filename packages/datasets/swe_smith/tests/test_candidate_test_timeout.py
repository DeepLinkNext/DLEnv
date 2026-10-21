"""The test command deadline is an unsuccessful candidate, not a platform failure."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from swe_smith.scorer import SweSmithScorer
from uenv.sdk.errors import RpcError


class Workspace:
    def __init__(self, fail_command, code):
        self.fail_command, self.code = fail_command, code
        self.files, self.executed, self.exported = {}, [], []

    def run(self, argv, timeout_ms=None, cwd='.'):
        stdout, stderr = argv[4:6]
        command = argv[6:]
        self.executed.append(command)
        self.files[stdout] = b'tests/test_case.py::test_one PASSED\n'
        self.files[stderr] = b'timeout stack retained\n'
        if command == self.fail_command:
            raise RpcError(self.code)
        return {'exit_code': 0}

    def write_file(self, path, value):
        self.files[path] = value

    def read_file(self, path):
        return self.files[path]

    def export_file(self, path, **options):
        self.exported.append(path)
        return {'uri': 'test:' + path, 'digest': 'sha256:' + 'a' * 64,
                'size_bytes': len(self.files[path]), 'media_type': 'application/json'}


def run_score(workspace, timeout_ms=10000):
    private = {'test_patch': {'fixture': True}, 'fail_to_pass': ['tests/test_case.py::test_one'],
               'pass_to_pass': [], 'evaluation_plan': {'cwd': '/workspace/repo',
               'timeout_ms': timeout_ms, 'setup_argv': [['install']],
               'pre_test_argv': [['prepare-tests']], 'test_argv': ['pytest']}}
    request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(
        repo='fixture', model_dump=lambda: {'base_commit': 'a' * 40})),
        private_data=SimpleNamespace(model_dump=lambda: private),
        final_answer=[{'kind': 'text', 'text': 'candidate patch\n'}])
    scorer = SweSmithScorer(workspace=workspace, workspace_factory=lambda *_: None,
                           read_artifact=lambda *_: b'hidden patch\n', read_trajectory=lambda *_: None)
    with patch('swe_smith.scorer.prepare_repository'):
        return scorer.score(request)


def test_candidate_test_process_timeout_is_zero_with_full_evidence():
    workspace = Workspace(['pytest'], 'PROCESS_TIMEOUT')
    result = run_score(workspace)
    assert result.reward == 0.0
    assert workspace.executed[-1] == ['pytest']
    assert workspace.exported == ['score-report.json']
    report = json.loads(workspace.files['score-report.json'])
    assert report['reason'] == 'candidate_test_timeout'
    assert report['test_run_complete'] is False
    assert report['commands'][-1]['timed_out'] is True
    assert report['commands'][-1]['error_code'] == 'PROCESS_TIMEOUT'
    assert report['commands'][-1]['exit_code'] == -1
    assert 'PASSED' in report['commands'][-1]['stdout']
    assert 'timeout stack' in report['commands'][-1]['stderr']


@pytest.mark.parametrize('command,expected', [
    (['install'], 'TEST_EXECUTION_SETUP_FAILED'),
    (['prepare-tests'], 'TEST_EXECUTION_PRE_TEST_FAILED'),
])
def test_preparation_process_timeout_remains_error(command, expected):
    workspace = Workspace(command, 'PROCESS_TIMEOUT')
    with pytest.raises(RpcError) as failure:
        run_score(workspace)
    assert failure.value.code == expected
    assert ['pytest'] not in workspace.executed
    assert 'PROCESS_TIMEOUT' in workspace.files['score-report.json'].decode()


@pytest.mark.parametrize('code', ['RPC_TIMEOUT', 'SCORER_TIMEOUT', 'DEADLINE_EXCEEDED', 'WORKER_UNAVAILABLE'])
def test_platform_test_errors_are_not_candidate_failures(code):
    workspace = Workspace(['pytest'], code)
    with pytest.raises(RpcError):
        run_score(workspace)


def test_budget_exhausted_before_test_remains_error():
    workspace = Workspace(None, None)
    with pytest.raises(TimeoutError, match='SCORER_TIMEOUT'):
        run_score(workspace, timeout_ms=0)
    assert not workspace.executed


def test_completed_test_keeps_normal_grading():
    workspace = Workspace(None, None)
    result = run_score(workspace)
    assert result.reward == 1.0
    assert json.loads(workspace.files['score-report.json'])['tests_passed'] == 1
