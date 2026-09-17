import re
from pathlib import Path

from .environment import copy_contents


def _answer(request, context):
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
    return {
        "status": "error",
        "success": None,
        "tests_run": 0,
        "tests_passed": 0,
        "report": report,
        "error": {"code": code, "phase": "score", "message": code, "retryable": False},
    }


def _run_swe(request, context, parser):
    private = request["private_data"]["data"]
    plan = private["evaluation_plan"]
    base = context.task["input"]["data"]["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    source = Path("/tmp/uenv-candidate")
    copy_contents(source, context.session.workspace)
    cwd = plan["cwd"]
    git = ["git", "-c", "safe.directory=" + cwd, "-c", "core.hooksPath=/dev/null"]
    logs = []

    def run(argv):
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

    official = private.get("test_patch") is None
    if official:
        # Agent 位于删除隐藏测试后的任务提交；评分恢复其固定父提交。
        # 必须先验证提交结构，不能把任意上一个版本误当作评分基准。
        try:
            base = scoring_base(base, git, run)
        except ValueError as error:
            return _error(str(error), logs)
    if (
        run(git + ["reset", "--hard", base])["exit_code"]
        or run(git + ["clean", "-fdx"])["exit_code"]
    ):
        return _error("TEST_EXECUTION_REPOSITORY_RESET_FAILED", logs)
    for argv in context.task["input"]["data"].get("setup_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_REPOSITORY_SETUP_FAILED", logs)
    patch = _answer(request, context)
    candidate = Path("/tmp/uenv-candidate.patch")
    candidate.write_text(patch)
    if patch.strip() and run(git + ["apply", "--", str(candidate)])["exit_code"]:
        return {
            "status": "ok",
            "success": False,
            "tests_run": 0,
            "tests_passed": 0,
            "report": {"reason": "candidate_patch_rejected", "commands": logs},
        }
    for argv in plan["setup_argv"]:
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_SETUP_FAILED", logs)
    if official:
        from .official import profile
        repository_profile = profile(context.task["input"]["data"]["repo"])
        tracked = run(git + ["ls-tree", "-r", "--name-only", "-z", base])
        if tracked["exit_code"]:
            return _error("SWE_SMITH_TEST_TREE_UNAVAILABLE", logs)
        paths = [p for p in tracked["stdout"].decode().split("\0") if p]
        # 恢复全部已登记测试路径，防止候选补丁修改可见的回归测试。
        tests = [p for p in paths if repository_profile._is_test_path(str(Path(p).parent), Path(p).name)]
        for start in range(0, len(tests), 128):
            literals = [":(literal)" + p for p in tests[start:start + 128]]
            if run(git + ["checkout", base, "--", *literals])["exit_code"]:
                return _error("SWE_SMITH_TEST_RESTORE_FAILED", logs)
    else:
        hidden = Path("/tmp/uenv-hidden.patch")
        hidden.write_bytes(context.read_artifact(private["test_patch"]))
        if run(git + ["apply", "--", str(hidden)])["exit_code"]:
            return _error("TEST_EXECUTION_TEST_PATCH_REJECTED", logs)
    for argv in plan.get("pre_test_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_PRE_TEST_FAILED", logs)
    test = run(plan["test_argv"])
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
    if official:
        from .official import grade as official_grade
        grade = official_grade(context.task["input"]["data"]["repo"], output,
                               private["fail_to_pass"], private["pass_to_pass"])
    else:
        grade = grade_report(
            output, private["fail_to_pass"], private["pass_to_pass"], parser=parser
        )
    return {
        "status": "ok",
        "success": grade["success"],
        "tests_run": grade["tests_run"],
        "tests_passed": grade["tests_passed"],
        "report": {"per_test": grade["per_test"], "commands": logs},
    }


def evaluate(request, context):
    """Execute this dataset package's tests in the private grading sandbox."""
    return _run_swe(
        request,
        context,
        "django"
        if context.task["input"]["data"]["repo"].strip().lower() == "django/django"
        else "pytest",
    )


def scoring_base(base, git, run):
    """只接受官方隐藏测试移除提交，返回经 Git 解析的完整父提交。"""
    message = run(git + ["show", "-s", "--format=%s", base])
    parent = run(git + ["rev-parse", base + "^"])
    changes = run(git + ["diff-tree", "--no-commit-id", "--name-status", "-r", base])
    if any(result["exit_code"] for result in (message, parent, changes)):
        raise ValueError("SWE_SMITH_TEST_COMMIT_UNAVAILABLE")
    if message["stdout"].decode().strip() != "Remove F2P Tests":
        raise ValueError("SWE_SMITH_UNEXPECTED_TASK_COMMIT")
    if any(not line.startswith("D\t") for line in changes["stdout"].decode().splitlines()):
        raise ValueError("SWE_SMITH_UNEXPECTED_TASK_COMMIT")
    resolved = parent["stdout"].decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", resolved):
        raise ValueError("SWE_SMITH_INVALID_TEST_COMMIT")
    return resolved


_STATUSES = {"PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"}


def parse_pytest_report(output: str) -> dict[str, bool]:
    report = {}
    for line in output.splitlines():
        tokens = line.split()
        status = next((t for t in tokens if t in _STATUSES), None)
        identifier = next((t for t in tokens if "::" in t), None)
        if status and identifier:
            report[identifier] = status == "PASSED"
    return report


def parse_django_report(output: str) -> dict[str, bool]:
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


def grade_report(
    output: str, fail_to_pass: list[str], pass_to_pass: list[str], *, parser="pytest"
) -> dict:
    parsers = {
        "pytest": parse_pytest_report,
        "django": parse_django_report,
    }
    if parser not in parsers:
        raise ValueError("UNKNOWN_SWE_LOG_PARSER")
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError("SWE_EXPECTED_TESTS_REQUIRED")
    report = parsers[parser](output)
    per_test = {identifier: report.get(identifier, False) for identifier in expected}
    passed = sum(per_test.values())
    return {
        "success": passed == len(expected),
        "tests_run": len(report),
        "tests_passed": passed,
        "per_test": per_test,
    }
