import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_smith.repository import prepare_repository, _diagnostic_text
from swe_smith.scorer import SweSmithScorer
from uenv.sdk.errors import RpcError


class FailingWorkspace:
    def __init__(self):
        self.files = {}
        self.exported = []

    def run(self, argv, timeout_ms=None, cwd='.'):
        stdout, stderr = argv[4:6]
        argv = argv[6:]
        failed = len(argv) > 1 and argv[1].endswith('/prepare.py')
        self.files[stdout] = b'compiler output'
        self.files[stderr] = b'fatal: https://user:secret@example.test/repo token=abc123\n'
        return {'exit_code': 9 if failed else 0, 'stdout': b'', 'stderr': b''}

    def read_file(self, path):
        return self.files[path]

    def write_file(self, path, content):
        self.files[path] = content

    def export_file(self, path, **options):
        self.exported.append(path)
        return {'uri': 'test:' + path, 'digest': 'sha256:' + 'a' * 64,
                'size_bytes': len(self.files[path]), 'media_type': 'application/json'}


def test_prepare_error_exports_exit_and_output_before_raising():
    workspace = FailingWorkspace()
    task = SimpleNamespace(input=SimpleNamespace(runtime_assets=[], model_dump=lambda: {}))
    with pytest.raises(RpcError) as error:
        prepare_repository(task, workspace, lambda *_: None)
    assert error.value.code == 'REPOSITORY_PREPARATION_FAILED'
    assert error.value.diagnostic_ref['uri'] == 'test:repository-preparation-error.json'
    assert workspace.exported == ['repository-preparation-error.json']
    report = json.loads(workspace.files[workspace.exported[0]])
    assert report['exit_code'] == 9
    assert report['stdout_tail'] == 'compiler output'
    assert '[REDACTED]' in report['stderr_tail']
    assert 'abc123' not in report['stderr_tail']
    assert 'user:secret' not in report['stderr_tail']


def test_diagnostics_are_bounded_and_remove_authorization():
    value = b'x' * 100000 + b' Authorization: Bearer mysecret\napi_key="anothersecret"'
    text = _diagnostic_text(value)
    assert len(text) <= 65536
    assert 'mysecret' not in text and 'anothersecret' not in text


def test_scoring_command_error_keeps_existing_report():
    workspace = FailingWorkspace()
    scorer = SweSmithScorer(workspace=workspace, workspace_factory=lambda *_: None,
                           read_artifact=lambda *_: None, read_trajectory=lambda *_: None)
    request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(repo='swesmith/example')))
    report = {'status': 'error', 'error': {'code': 'TEST_EXECUTION_SETUP_FAILED'},
              'report': {'commands': [{'exit_code': 7, 'stderr': 'compiler failed'}]}}
    with patch('swe_smith.scorer.prepare_repository'), patch('swe_smith.scorer._run_swe', return_value=report):
        with pytest.raises(RpcError) as error:
            scorer.score(request)
    assert error.value.code == 'TEST_EXECUTION_SETUP_FAILED'
    assert error.value.diagnostic_ref['uri'] == 'test:score-report.json'
    assert workspace.exported == ['score-report.json']
    assert json.loads(workspace.files['score-report.json']) == report['report']
