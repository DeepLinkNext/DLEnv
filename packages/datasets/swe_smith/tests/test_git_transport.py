import os
import subprocess

import pytest

from swe_smith.repository import git_fetch_argv
from swe_smith.official import _installation_command


@pytest.mark.parametrize('failures,expected_calls,expected_code', [(0, 1, 0), (2, 3, 0), (5, 3, 128)])
@pytest.mark.parametrize('official', [False, True])
def test_fetch_retries_are_bounded_and_failure_is_not_hidden(tmp_path, failures, expected_calls, expected_code, official):
    git = tmp_path / 'git'
    git.write_text('''#!/usr/bin/env python3
import os,sys,json
from pathlib import Path
p=Path(os.environ['CALLS']);lines=p.read_text().splitlines() if p.exists() else []
with p.open('a') as f:f.write(json.dumps(sys.argv[1:])+'\\n')
raise SystemExit(128 if len(lines)<int(os.environ['FAILURES']) else 0)
''')
    git.chmod(0o755)
    sleep = tmp_path / 'sleep';sleep.write_text('#!/bin/sh\nexit 0\n');sleep.chmod(0o755)
    calls=tmp_path/'calls'
    env=dict(os.environ,PATH=str(tmp_path)+os.pathsep+os.environ['PATH'],CALLS=str(calls),FAILURES=str(failures))
    if official:
        command=['bash','-ec',_installation_command('git fetch upstream --tags')+'\nprintf reached > '+str(tmp_path/'after')]
    else:
        command=git_fetch_argv(['fetch','upstream','--tags'])
    result=subprocess.run(command,env=env,capture_output=True,text=True)
    assert result.returncode==expected_code
    import json
    rows=[json.loads(line) for line in calls.read_text().splitlines()]
    assert len(rows)==expected_calls
    assert all(row==['-c','http.version=HTTP/1.1','-c','http.sslVersion=tlsv1.2','fetch','upstream','--tags'] for row in rows)
    if official:assert (tmp_path/'after').exists()==(expected_code==0)


def test_monai_pip_git_children_inherit_repository_transport_policy(tmp_path):
    import json
    import shlex
    import sys
    from swe_smith.official import installation_argv

    script = installation_argv('swesmith/Project-MONAI__MONAI.a09c1f08')[0][2]
    exports = [line for line in script.splitlines() if line.startswith('export GIT_CONFIG_COUNT=')]
    assert len(exports) == 1
    # A real nested Git child reads the emitted environment, as pip's VCS
    # installer does; it must not depend on a global/home configuration file.
    child = "import json,subprocess; print(json.dumps({k:subprocess.check_output(['git','config','--get',k],text=True).strip() for k in ['http.version','http.sslVersion']}))"
    command = ['bash', '-c', exports[0] + '\n' + shlex.join([sys.executable, '-c', child])]
    env = dict(os.environ, HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    for key in list(env):
        if key == 'GIT_CONFIG_COUNT' or key.startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_')):
            env.pop(key)
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {'http.version':'HTTP/1.1','http.sslVersion':'tlsv1.2'}
