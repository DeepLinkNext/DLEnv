"""SWE-Smith 官方仓库配置；仅数据集包依赖它，公共调度路径不识别仓库。"""
from functools import lru_cache
import re
import shlex


@lru_cache(maxsize=512)
def profile(repo):
    from swesmith.profiles import registry
    return registry.get(repo)


def installation_argv(repo):
    """Install the current checkout using the pinned official repository profile.

    Images contain an installation rooted at /testbed. A copied checkout must
    be installed again, especially for editable Python packages with src layout.
    """
    from swesmith.profiles.python import PythonProfile
    repository = profile(repo)
    # install_cmds is a PythonProfile extension, not a RepoProfile field.
    # Other pinned profiles keep their own test command and image dependencies.
    commands = getattr(repository, "install_cmds", [])
    if repo == "swesmith/pydantic__pydantic.acb0f10f":
        # The pinned image already contains uv and the OS dependencies. Its
        # Makefile install target also installs developer Git hooks, which
        # require unrelated network access and cannot run as the task user.
        # Keep the exact frozen dependency sync used by that target; tests
        # still run through the official uv command and unchanged lockfile.
        commands = ["/root/.local/bin/uv sync --frozen --group all --all-extras"]
    if commands == []:
        return []
    if not isinstance(commands, list) or any(not isinstance(cmd, str) or not cmd.strip() for cmd in commands):
        raise ValueError('SWE_SMITH_INVALID_INSTALL_COMMANDS')
    prefix = 'set -e\n'
    if isinstance(repository, PythonProfile):
        prefix += 'source /opt/miniconda3/bin/activate testbed\n'
    return [['bash', '-lc', prefix + '\n'.join(_installation_command(cmd) for cmd in commands)]]


def _installation_command(command):
    if re.fullmatch(r"git fetch [A-Za-z0-9_. -]+", command):
        from .repository import git_fetch_argv
        return shlex.join(git_fetch_argv(shlex.split(command)[1:]))
    # Profiles also run when rebuilding an image's copied checkout. A remote
    # created during image construction must converge to the same profile URL.
    if not re.fullmatch(r"git remote add [^\n]+", command):
        return command
    arguments = shlex.split(command)
    if (len(arguments) != 5 or arguments[:3] != ['git', 'remote', 'add']
            or not re.fullmatch(r'[A-Za-z0-9_.-]+', arguments[3])
            or not arguments[4].startswith('https://')):
        return command
    name, url = map(shlex.quote, arguments[3:])
    return (f'if git remote get-url -- {name} >/dev/null 2>&1; then '
            f'git remote set-url -- {name} {url}; else '
            f'git remote add -- {name} {url}; fi')



def test_command(row):
    command, _ = profile(row['repo']).get_test_cmd(row)
    # 官方 Mypy 配置以 -k 结尾，但源样本没有该配置期待的 PR test_patch。
    # 不构造虚假 PR；去掉空选择器后运行完整测试套件，仍核对全部目标测试。
    if command.rstrip().endswith(' -k'):
        command = command.rstrip()[:-3]
    return command


def grade(repo, output, fail_to_pass, pass_to_pass):
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError('SWE_EXPECTED_TESTS_REQUIRED')
    statuses = profile(repo).log_parser(output)
    # Pinned swesmith 0.0.9 harness.grading.test_passed accepts these two states.
    per_test = {name: statuses.get(name) in ('PASSED', 'XFAIL') for name in expected}
    return {'success': all(per_test.values()), 'tests_run': len(statuses),
            'tests_passed': sum(per_test.values()), 'per_test': per_test}
