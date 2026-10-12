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
