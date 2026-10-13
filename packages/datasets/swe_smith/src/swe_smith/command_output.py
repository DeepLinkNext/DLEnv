"""Retain command logs using the scoring workspace's existing file limits."""
from uenv.sdk.errors import RpcError


def run_captured(workspace, argv, timeout_ms=None, cwd='.', *, prefix='/workspace/.uenv-test'):
    stdout_path, stderr_path = prefix + '.stdout', prefix + '.stderr'
    workspace.write_file(stdout_path, b'')
    workspace.write_file(stderr_path, b'')
    failure = None
    try:
        result = workspace.run([
            '/bin/sh', '-c',
            'stdout=$1; stderr=$2; shift 2; exec "$@" >"$stdout" 2>"$stderr"',
            'uenv-swe-command', stdout_path, stderr_path, *argv,
        ], timeout_ms, cwd=cwd)
    except RpcError as error:
        if not error.code.endswith('TIMEOUT'):
            raise
        failure = error.code
        result = {'exit_code': -1}
    captured = {'exit_code': result['exit_code'],
                'stdout': workspace.read_file(stdout_path),
                'stderr': workspace.read_file(stderr_path)}
    if failure:
        captured.update(timed_out=True, error_code=failure)
    return captured
