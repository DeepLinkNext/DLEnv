"""SWE-Smith 官方仓库配置；仅数据集包依赖它，公共调度路径不识别仓库。"""
from functools import lru_cache


@lru_cache(maxsize=512)
def profile(repo):
    from swesmith.profiles import registry
    return registry.get(repo)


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
    per_test = {name: statuses.get(name) == 'PASSED' for name in expected}
    return {'success': all(per_test.values()), 'tests_run': len(statuses),
            'tests_passed': sum(per_test.values()), 'per_test': per_test}
