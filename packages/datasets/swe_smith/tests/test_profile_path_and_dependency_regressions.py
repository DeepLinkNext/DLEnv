import json
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_smith.official import installation_argv, test_command as official_test_command, profile
from swe_smith.repository import prepare_repository
from swe_smith.scorer import SweSmithScorer
from uenv.sdk.errors import RpcError


def test_modin_minimal_file_union_keeps_all_original_graded_nodes():
    repo = 'swesmith/modin-project__modin.8c7799fd'
    f2p = ['modin/tests/numpy/test_array.py::test_array_where']
    p2p = ['modin/tests/numpy/test_array.py::test_array_repr',
           'modin/tests/numpy/test_array_logic.py::test_logic']
    row = {'repo': repo, 'instance_id': 'modin-project__modin.8c7799fd.case', 'FAIL_TO_PASS': f2p, 'PASS_TO_PASS': p2p}
    original, files = profile(repo).get_test_cmd(row)
    files = [str(path) for path in files]
    assert files.count('modin/tests/numpy/test_array.py') == 2
    result = official_test_command(row)
    assert result.count('modin/tests/numpy/test_array.py') == 1
    assert result.endswith(shlex.join(list(dict.fromkeys(files))))
    assert row['FAIL_TO_PASS'] == f2p and row['PASS_TO_PASS'] == p2p


def test_dspy_constraints_keep_image_core_and_include_its_declared_proxy_fixture():
    script = installation_argv('swesmith/stanfordnlp__dspy.651a4c71')[0][2]
    freeze=next(shlex.split(line)[3] for line in script.splitlines() if line.startswith('python -s -c ') and 'm.requires' in line)
    assert "m.requires('litellm')" in freeze
    for command in profile('swesmith/stanfordnlp__dspy.651a4c71').install_cmds:
        assert 'PIP_CONSTRAINT="$HOME/.uenv-dspy-image-constraints.txt" ' + command in script
    assert '--requirement "$HOME/.uenv-dspy-proxy-requirements.txt"' in script
    for dependency in ['pytest==8.3.5', 'pytest-mock==3.14.0', 'pytest-asyncio==0.26.0',
                       'Pillow==11.1.0', 'datamodel-code-generator==0.26.3', 'mcp==1.5.0']:
        assert dependency in script
    assert 'pip install -e .[dev]' not in script
    assert 'python -m venv --system-site-packages "$HOME/.uenv-dspy-proxy"' in script
    assert "m.version('litellm')=='1.74.3'" in freeze
    assert 'pip install --ignore-installed' not in script
    assert 'sse-starlette==3.0.3 starlette==0.46.2' in script
    assert 'PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/.uenv-dspy-wheels"' in script


def test_hydra_uses_sdk_binding_before_scoring_without_rewriting_test_ids():
    order = []
    workspace = SimpleNamespace(
        configure_bindings=lambda bindings: order.append(('binding', bindings)),
        write_file=lambda *args: None,
        export_file=lambda *args, **kwargs: {'uri': 'test:report'},
    )
    scorer = SweSmithScorer(workspace=workspace, workspace_factory=lambda *_: None,
                           read_artifact=lambda *_: None, read_trajectory=lambda *_: None)
    request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(
        repo='swesmith/facebookresearch__hydra.0f03eb60', workspace_path='/workspace/repo')))
    report = {'status': 'ok', 'success': True, 'report': {'per_test': {'test[/testbed/conf]': True}}}
    def grade(*args):
        order.append(('score', None))
        return report
    with patch('swe_smith.scorer.prepare_repository', side_effect=lambda *args: order.append(('prepare', None))), \
         patch('swe_smith.scorer._run_swe', side_effect=grade):
        result = scorer.score(request)
    assert result.reward == 1
    assert order == [('prepare', None), ('binding', [{'source': 'repo', 'destination': '/testbed'}]), ('score', None)]
    assert list(report['report']['per_test']) == ['test[/testbed/conf]']


def test_dspy_proxy_path_is_set_after_conda_activation_and_keeps_pytest():
    row = {'repo': 'swesmith/stanfordnlp__dspy.651a4c71',
           'instance_id': 'stanfordnlp__dspy.651a4c71.case'}
    command = official_test_command(row)
    assert command.index('conda activate testbed;') < command.index('env PATH=')
    assert 'env PATH="$HOME/.uenv-dspy-proxy-cli:$PATH" pytest --disable-warnings' in command
    assert '--verbose' in command and '--tb=short' in command


def test_dspy_proxy_path_exposes_only_proxy_cli_and_keeps_image_python(tmp_path):
    import os, shutil, subprocess, sys
    env = dict(os.environ, HOME=str(tmp_path))
    proxy = tmp_path / '.uenv-dspy-proxy/bin'; proxy.mkdir(parents=True)
    (proxy / 'python').symlink_to(sys.executable)
    origin=tmp_path / 'image original cli.py';origin.write_text('import sys,json;print(json.dumps({"args":sys.argv[1:],"python":sys.executable}))\n')
    setup = installation_argv('swesmith/stanfordnlp__dspy.651a4c71')[0][2]
    line = next(line for line in setup.splitlines() if 'shim.write_text' in line)
    argv = shlex.split(line); argv[0] = sys.executable
    argv[3]=str(origin);argv[4]=str(proxy/'python')
    subprocess.run(argv, env=env, check=True)
    path = str(tmp_path / '.uenv-dspy-proxy-cli') + os.pathsep + os.environ['PATH']
    cli=tmp_path/'.uenv-dspy-proxy-cli/litellm'
    assert Path(shutil.which('litellm', path=path)) == cli
    assert shutil.which('python', path=path) == shutil.which('python')
    literal='$(touch bad); spaced " value'
    result=json.loads(subprocess.check_output([str(cli),literal],text=True))
    assert result['args']==[literal] and result['python']==str(proxy/'python')
    assert not (tmp_path/'bad').exists()


def test_repository_timeout_retains_partial_stage_logs_and_original_code():
    class Workspace:
        def __init__(self): self.files = {}; self.failed = False
        def write_file(self, path, content): self.files[path] = content
        def read_file(self, path): return self.files[path]
        def export_file(self, path, **kwargs):
            return {'uri': 'test:' + path, 'digest': 'sha256:' + 'a' * 64,
                    'size_bytes': len(self.files[path]), 'media_type': 'application/json'}
        def run(self, argv, timeout_ms=None, cwd='.'):
            if len(argv) > 7 and argv[7].endswith('/prepare.py'):
                self.files[argv[4]] = b'copy completed\n'
                self.files[argv[5]] = b'UENV_REPOSITORY_STAGE checkout\n'
                raise RpcError('PROCESS_TIMEOUT')
            return {'exit_code': 0, 'stdout': b'', 'stderr': b''}
    workspace = Workspace()
    task = SimpleNamespace(input=SimpleNamespace(runtime_assets=[], model_dump=lambda: {}))
    with pytest.raises(RpcError) as error:
        prepare_repository(task, workspace, lambda *_: None)
    assert error.value.code == 'PROCESS_TIMEOUT'
    assert error.value.diagnostic_ref['uri'] == 'test:repository-preparation-error.json'
    report = json.loads(workspace.files['repository-preparation-error.json'])
    assert report['timed_out'] and report['stdout_tail'] == 'copy completed\n'
    assert report['stderr_tail'].endswith('checkout\n')


def test_dspy_image_constraints_ignore_user_dependencies_on_repeated_setup(tmp_path):
    import os, subprocess, sys, packaging
    image=tmp_path/'image';image.mkdir()
    metadata=image/'litellm-1.74.3.dist-info';metadata.mkdir()
    (metadata/'METADATA').write_text('Metadata-Version: 2.1\nName: litellm\nVersion: 1.74.3\nProvides-Extra: proxy\nRequires-Dist: mcp==1.10.0; extra == "proxy"\n')
    userbase=tmp_path/'user'
    usersite=userbase/'lib'/('python'+str(sys.version_info.major)+'.'+str(sys.version_info.minor))/'site-packages'
    usermeta=usersite/'uenv_user_dependency-99.9.dist-info';usermeta.mkdir(parents=True)
    (usermeta/'METADATA').write_text('Metadata-Version: 2.1\nName: uenv-user-dependency\nVersion: 99.9\n')
    home=tmp_path/'home';home.mkdir()
    env=dict(os.environ,HOME=str(home),PYTHONUSERBASE=str(userbase),PYTHONPATH=os.pathsep.join([str(image),str(Path(packaging.__file__).parent.parent)]))
    env.pop('PYTHONNOUSERSITE',None)
    probe=[sys._base_executable,'-c',"import importlib.metadata as m;print(m.version('uenv-user-dependency'))"]
    assert subprocess.check_output(probe,env=env,text=True).strip()=='99.9'
    script=installation_argv('swesmith/stanfordnlp__dspy.651a4c71')[0][2]
    line=next(line for line in script.splitlines() if 'm.requires' in line)
    argv=shlex.split(line);argv[0]=sys._base_executable
    # The second freeze must still describe the fixed image, even when task
    # dependencies installed by the first preparation remain in this HOME.
    for _ in range(2):
        subprocess.run(argv,env=env,check=True)
        constraints=(home/'.uenv-dspy-image-constraints.txt').read_text()
        assert 'uenv-user-dependency' not in constraints
        assert 'mcp==1.10.0' in (home/'.uenv-dspy-proxy-requirements.txt').read_text()


def test_dvc_scoring_cache_binding_is_task_owned_and_precedes_original_grading():
    order = []
    workspace = SimpleNamespace(
        run=lambda argv: order.append(("run", argv)) or {"exit_code": 0},
        configure_bindings=lambda bindings: order.append(("binding", bindings)),
        write_file=lambda *args: None,
        export_file=lambda *args, **kwargs: {"uri": "test:report"},
    )
    scorer = SweSmithScorer(workspace=workspace, workspace_factory=lambda *_: None,
                           read_artifact=lambda *_: None, read_trajectory=lambda *_: None)
    request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(
        repo="swesmith/iterative__dvc.1d6ea681", workspace_path="/workspace/repo")))
    report = {"status": "ok", "success": False, "report": {"per_test": {"original-test": False}}}
    def grade(*args):
        order.append(("score", None))
        return report
    with patch("swe_smith.scorer.prepare_repository",
               side_effect=lambda *args: order.append(("prepare", None))), \
         patch("swe_smith.scorer._run_swe", side_effect=grade):
        result = scorer.score(request)
    assert result.reward == 0
    assert order == [
        ("prepare", None),
        ("run", ["mkdir", "-p", ".uenv-dvc-site-cache"]),
        ("binding", [{"source": ".uenv-dvc-site-cache", "destination": "/var/tmp/dvc"}]),
        ("score", None),
    ]
    assert report["report"]["per_test"] == {"original-test": False}


def test_dvc_scoring_cache_creation_failure_does_not_grade_or_bind():
    workspace = SimpleNamespace(run=lambda argv: {"exit_code": 1})
    scorer = SweSmithScorer(workspace=workspace, workspace_factory=lambda *_: None,
                           read_artifact=lambda *_: None, read_trajectory=lambda *_: None)
    request = SimpleNamespace(task=SimpleNamespace(input=SimpleNamespace(
        repo="swesmith/iterative__dvc.1d6ea681", workspace_path="/workspace/repo")))
    with patch("swe_smith.scorer.prepare_repository"), \
         patch("swe_smith.scorer._run_swe") as grade:
        with pytest.raises(RpcError) as error:
            scorer.score(request)
    assert error.value.code == "SWE_SMITH_SITE_CACHE_PREPARATION_FAILED"
    grade.assert_not_called()
