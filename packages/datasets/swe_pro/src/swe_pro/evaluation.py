# SWE-Pro 的实际测试执行和日志判定逻辑，由 package.yaml 的 evaluation 入口登记。
# Scorer 调用 self.evaluate_tests 后，经 Worker/Runtime 转到私有测试进程 TestHost，
# TestHost.run 再调用本文件 evaluate(request, context)。这里不直接接收模型调用。
# request 是 TestExecutionRequest 字典，context 是 TestHost 提供的执行/读文件接口；
# 它们不同于 scorer.py 接收的 ScoreInput；测试进程的执行接口由 TestHost 单独提供。
# 流程：复制仓库 → 恢复基准版本 → 应用候选补丁 → 应用隐藏测试 → 跑测试 → 判定结果。

import re
import json
import sys
from pathlib import Path

from .environment import copy_contents


def _answer(request, context):
    # Agent 的最终提交可以直接包含补丁文本，也可以引用保存补丁内容的文件。
    # 按内容块顺序读取并拼接；不把图片等其他类型猜测成补丁。
    values = []
    for part in request["final_answer"]:
        if part["kind"] == "text":
            values.append(part["text"])
        elif part["kind"] == "artifact":
            values.append(context.read_artifact(part["artifact"]).decode())
        else:
            raise ValueError("TEST_EXECUTION_EXPECTS_TEXT_SUBMISSION")
    return "\n".join(values)


def _error(code, report):
    # 仓库/测试准备失败属于执行错误；success=None 表示尚无可信的对错结论。
    # report 保留命令日志，供系统保存评分证据和定位问题。
    return {
        "status": "error",
        "success": None,
        "tests_run": 0,
        "tests_passed": 0,
        "report": report,
        "error": {"code": code, "phase": "score", "message": code, "retryable": False},
    }


def _run_swe(request, context, parser):
    # 私有数据使用传输协议中的 data 包装；测试计划只从这里读取。
    private = request["private_data"]["data"]
    plan = private["evaluation_plan"]
    base = context.task["input"]["data"]["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    # Backend 把 Agent 工作区只读挂载到 /tmp/uenv-candidate，评分工作区则独立可写。
    # 复制后再恢复代码、应用补丁，避免隐藏测试和测试产生的修改进入 Agent 工作区。
    source = Path("/tmp/uenv-candidate")
    copy_contents(source, context.session.workspace)
    cwd = plan["cwd"]
    git = ["git", "-c", "safe.directory=" + cwd, "-c", "core.hooksPath=/dev/null"]
    logs = []

    def run(argv):
        # 所有命令共用当前测试请求剩余的时间；记录原始输出，但不把退出码直接当奖励。
        result = context.session.run(argv, context.remaining_ms(), cwd=cwd)
        logs.append(
            {
                "argv": argv,
                "exit_code": result["exit_code"],
                "stdout": result["stdout"].decode(errors="replace"),
                "stderr": result["stderr"].decode(errors="replace"),
            }
        )
        return result

    # 清除候选工作区中的代码修改和未跟踪文件，回到指定起点。
    # 随后只应用 final_answer 中正式提交的补丁，不能把未提交修改也算作答案。
    if (
        run(git + ["reset", "--hard", base])["exit_code"]
        or run(git + ["clean", "-fdx"])["exit_code"]
    ):
        return _error("TEST_EXECUTION_REPOSITORY_RESET_FAILED", logs)
    # 重放公开仓库准备步骤，使测试时的起始环境与 Agent 开始前一致。
    for argv in context.task["input"]["data"].get("setup_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_REPOSITORY_SETUP_FAILED", logs)
    # 候选补丁来自 Agent 的最终回答；private_data.reference_patch 不参与此过程。
    patch = _answer(request, context)
    candidate = Path("/tmp/uenv-candidate.patch")
    candidate.write_text(patch)
    if patch.strip() and run(git + ["apply", "--", str(candidate)])["exit_code"]:
        # 提交的补丁无法应用，是候选答案不合格：返回完成判定、success=False。
        # 与上面的仓库准备失败不同，这类结果可以转换为 0 奖励。
        return {
            "status": "ok",
            "success": False,
            "tests_run": 0,
            "tests_passed": 0,
            "report": {"reason": "candidate_patch_rejected", "commands": logs},
        }
    # 应用候选补丁后执行评分计划的准备命令，再加入数据集提供的隐藏测试。
    # 空补丁不会提前判错，仍进入测试，由目标测试决定结果。
    for argv in plan["setup_argv"]:
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_SETUP_FAILED", logs)
    # 隐藏测试通过受控的文件读取接口取得，只写入私有评分环境。
    hidden = Path("/tmp/uenv-hidden.patch")
    hidden.write_bytes(context.read_artifact(private["test_patch"]))
    if run(git + ["apply", "--", str(hidden)])["exit_code"]:
        return _error("TEST_EXECUTION_TEST_PATCH_REJECTED", logs)
    # 测试前命令在隐藏测试加入之后运行，然后执行真正的测试命令。
    for argv in plan.get("pre_test_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_PRE_TEST_FAILED", logs)
    script, parser_ref = private.get("test_script"), private.get("test_parser")
    if bool(script) != bool(parser_ref):
        return _error("SWE_PRO_TEST_SCRIPT_AND_PARSER_REQUIRED", logs)
    if script:
        # 官方脚本/解析器部分写死 /app。这里映射到隔离评分工作区，
        # 避免误测镜像中那份没有应用候选补丁的原始仓库；不改 Hub 原附件。
        Path("/tmp/uenv-pro-run.sh").write_text(
            relocate_official_paths(context.read_artifact(script).decode(), cwd)
        )
        Path("/tmp/uenv-pro-parser.py").write_text(
            relocate_official_paths(context.read_artifact(parser_ref).decode(), cwd)
        )
    test = run(plan["test_argv"])
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
    # 测试程序可能用非零退出码表示部分用例失败；以解析到的目标用例结果进行判定。
    if script:
        # 各项目的日志格式不同，必须使用该题官方解析器，并按完整测试名判定。
        Path("/tmp/uenv-pro-stdout.log").write_bytes(test["stdout"])
        Path("/tmp/uenv-pro-stderr.log").write_bytes(test["stderr"])
        report_path = Path("/tmp/uenv-pro-report.json")
        report_path.unlink(missing_ok=True)
        parsed = run(
            [
                sys.executable,
                "/tmp/uenv-pro-parser.py",
                "/tmp/uenv-pro-stdout.log",
                "/tmp/uenv-pro-stderr.log",
                str(report_path),
            ]
        )
        if parsed["exit_code"] or not report_path.is_file():
            return _error("SWE_PRO_TEST_PARSER_FAILED", logs)
        try:
            grade = grade_official_report(
                json.loads(report_path.read_text()),
                private["fail_to_pass"],
                private["pass_to_pass"],
            )
        except (ValueError, KeyError, TypeError):
            return _error("SWE_PRO_INVALID_TEST_REPORT", logs)
    else:
        grade = grade_report(
            output, private["fail_to_pass"], private["pass_to_pass"], parser=parser
        )
    # 这里返回测试事实和原始报告，不直接创建 ScoreResult 或决定训练算法。
    # 系统随后保存报告并返回 report_ref，SDK 再据 success 构造最终评分结果。
    return {
        "status": "ok",
        "success": grade["success"],
        "tests_run": grade["tests_run"],
        "tests_passed": grade["tests_passed"],
        "report": {"per_test": grade["per_test"], "commands": logs},
    }


def evaluate(request, context):
    """Execute this dataset package's tests in the private grading sandbox."""
    # SWE-Pro 项目可能使用不同测试运行器，因此选择支持多种日志格式的解析函数。
    return _run_swe(request, context, "multi_runner")


def grade_official_report(report, fail_to_pass, pass_to_pass):
    """Consume the official parser JSON without guessing project log formats."""
    actual = {}
    for test in report["tests"]:
        name, status = test["name"], test["status"]
        if not isinstance(name, str) or not name or status not in _STATUSES:
            raise ValueError("INVALID_OFFICIAL_TEST_RESULT")
        # 重复结果中有一次失败就不能判为通过。
        actual[name] = actual.get(name, True) and status == "PASSED"
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError("SWE_EXPECTED_TESTS_REQUIRED")
    per_test = {name: actual.get(name, False) for name in expected}
    return {
        "success": all(per_test.values()),
        "tests_run": len(actual),
        "tests_passed": sum(per_test.values()),
        "per_test": per_test,
    }


def relocate_official_paths(source, cwd):
    # 脚本可能在引号内外使用路径。只接受无需再次转义的工作目录，
    # 不用不可靠的字符串转义去猜测 Shell/Python 两种语言的语法。
    if not re.fullmatch(r"/[A-Za-z0-9_/-]+", cwd):
        raise ValueError("SWE_PRO_OFFICIAL_WORKSPACE_PATH_UNSUPPORTED")
    return re.sub(r"/app(?=/|$|[\s'\";:)}])", lambda _: cwd, source)


# 可识别的 pytest 状态；只有 PASSED 算通过，跳过或预期失败都不当成修复成功。
_STATUSES = {"PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"}


def parse_pytest_report(output: str) -> dict[str, bool]:
    # 提取“文件::测试名”和状态，返回 {测试编号: 是否通过}。
    report = {}
    for line in output.splitlines():
        tokens = line.split()
        status = next((t for t in tokens if t in _STATUSES), None)
        identifier = next((t for t in tokens if "::" in t), None)
        if status and identifier:
            report[identifier] = status == "PASSED"
    return report


def parse_django_report(output: str) -> dict[str, bool]:
    # 解析“方法名 (类名) ... ok”等 Django/unittest 风格输出。
    # grade_report 提供此解析选项；本包 evaluate 默认选用的 multi_runner 不调用它。
    report = {}
    for line in output.splitlines():
        if " ... " not in line:
            continue
        left, status = line.rstrip().split(" ... ", 1)
        status = status.strip()
        if not (
            status == "ok"
            or status.startswith(
                ("FAIL", "ERROR", "skipped", "expected failure", "unexpected success")
            )
        ):
            continue
        if " (" not in left:
            continue
        method, cls = left.strip().split(" (", 1)
        cls = cls.rstrip(")").strip()
        if method and cls:
            report[cls + "." + method] = status == "ok"
    return report


def parse_multi_runner_report(output: str) -> dict[str, bool]:
    # 先读取 pytest 格式，再补充带勾叉和分隔符的日志、Go 测试日志及 TAP 风格日志。
    # 这里只解析当前支持的格式，不代表能识别所有测试框架的任意输出。
    report = parse_pytest_report(output)
    for raw in output.splitlines():
        line = raw.strip()
        if " | " in line:
            # 移除行首结果装饰后保留测试编号；用于含竖线分隔的测试名称。
            passed = None
            if line.startswith(("✓", "✔")) or " passing " in line:
                passed = True
            elif (
                line.startswith(("✗", "✖"))
                or " failing " in line
                or re.match(r"^[0-9]+\)", line)
            ):
                passed = False
            if passed is not None:
                identifier = re.sub(r"^(?:[✓✔✗✖]|[0-9]+\))\s*", "", line).strip()
                if identifier:
                    report[identifier] = passed
        # Go 常见输出为“--- PASS: TestName (耗时)”，用例名取前缀后的第一个词。
        for prefix, passed in (("--- PASS:", True), ("--- FAIL:", False)):
            if line.startswith(prefix):
                tokens = line[len(prefix) :].split()
                if tokens:
                    report[tokens[0]] = passed
        # TAP 风格使用 ok/not ok；setdefault 不覆盖已经解析到的同名结果。
        if line.startswith("not ok"):
            report.setdefault(line[6:].rsplit("- ", 1)[-1].strip(), False)
        elif line.startswith("ok "):
            report.setdefault(line[3:].rsplit("- ", 1)[-1].strip(), True)
    return report


def _pro_status(report: dict[str, bool], identifier: str) -> bool:
    # 测试编号必须完全相同，不能用后缀或子串匹配，防止把另一个测试的通过算进来。
    # 指定测试未出现在日志中时按未通过处理。
    # Parsers remove runner decorations. Test identity must otherwise match
    # exactly; suffix/substring matching can credit an entirely different test.
    return report.get(identifier, False)


def grade_report(
    output: str, fail_to_pass: list[str], pass_to_pass: list[str], *, parser="pytest"
) -> dict:
    # 这是“测试日志 → 测试事实”的纯函数，不启动命令，也不读取文件。
    parsers = {
        "pytest": parse_pytest_report,
        "django": parse_django_report,
        "multi_runner": parse_multi_runner_report,
    }
    if parser not in parsers:
        raise ValueError("UNKNOWN_SWE_LOG_PARSER")
    # 两类目标用例都必须通过；合并去重并保持原顺序，避免重复计分。
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError("SWE_EXPECTED_TESTS_REQUIRED")
    report = parsers[parser](output)
    per_test = {
        identifier: (
            _pro_status(report, identifier)
            if parser == "multi_runner"
            else report.get(identifier, False)
        )
        for identifier in expected
    }
    # tests_run 是日志解析出的不同测试数，tests_passed 是目标列表中通过的测试数。
    # success 要求所有目标测试通过；缺失任何目标测试也不会判为修复成功。
    passed = sum(per_test.values())
    return {
        "success": passed == len(expected),
        "tests_run": len(report),
        "tests_passed": passed,
        "per_test": per_test,
    }
