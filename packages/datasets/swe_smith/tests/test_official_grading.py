from types import SimpleNamespace
from unittest.mock import patch

import pytest
import ast
from enum import Enum
from importlib.metadata import distribution


def upstream_test_passed():
    # Execute the actual pinned wheels' function and enum, without importing
    # unrelated collection/profile integrations needed by the full harness.
    smith = distribution('swesmith')
    bench = distribution('swebench')
    assert smith.version == '0.0.9'
    assert bench.version == '4.1.0'
    grading = ast.parse(smith.locate_file('swesmith/harness/grading.py').read_text())
    constants = ast.parse(bench.locate_file('swebench/harness/constants/__init__.py').read_text())
    enum = next(node for node in constants.body if isinstance(node, ast.ClassDef) and node.name == 'TestStatus')
    function = next(node for node in grading.body if isinstance(node, ast.FunctionDef) and node.name == 'test_passed')
    namespace = {'Enum': Enum}
    exec(compile(ast.Module(body=[enum, function], type_ignores=[]), '<pinned-upstream-grading>', 'exec'), namespace)
    return namespace['test_passed']


official_test_passed = upstream_test_passed()
from swe_smith.official import grade


@pytest.mark.parametrize('status', ['PASSED', 'XFAIL', 'FAILED', 'ERROR', 'SKIPPED', 'XPASSED', None])
def test_grade_uses_pinned_official_test_passed(status):
    statuses = {} if status is None else {'case': status}
    repository = SimpleNamespace(log_parser=lambda output: statuses)
    with patch('swe_smith.official.profile', return_value=repository):
        result = grade('fixture/repo', 'actual parser input', ['case'], [])
    expected = official_test_passed('case', statuses)
    assert result['per_test'] == {'case': expected}
    assert result['success'] is expected
    assert result['tests_passed'] == int(expected)


def test_xfail_pass_to_pass_and_missing_target_match_upstream():
    statuses = {'fix': 'PASSED', 'existing': 'XFAIL'}
    repository = SimpleNamespace(log_parser=lambda output: statuses)
    with patch('swe_smith.official.profile', return_value=repository):
        result = grade('fixture/repo', '', ['fix', 'fix'], ['existing'])
        missing = grade('fixture/repo', '', ['fix'], ['missing'])
    assert result['success']
    assert result['tests_passed'] == 2
    assert not missing['success']
    assert missing['per_test']['missing'] is official_test_passed('missing', statuses)
