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
            raise ValueError("HARNESS_EXPECTS_TEXT_SUBMISSION")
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

    if (
        run(git + ["reset", "--hard", base])["exit_code"]
        or run(git + ["clean", "-fdx"])["exit_code"]
    ):
        return _error("HARNESS_REPOSITORY_RESET_FAILED", logs)
    for argv in context.task["input"]["data"].get("setup_argv", []):
        if run(argv)["exit_code"]:
            return _error("HARNESS_REPOSITORY_SETUP_FAILED", logs)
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
            return _error("HARNESS_SETUP_FAILED", logs)
    hidden = Path("/tmp/uenv-hidden.patch")
    hidden.write_bytes(context.read_artifact(private["test_patch"]))
    if run(git + ["apply", "--", str(hidden)])["exit_code"]:
        return _error("HARNESS_TEST_PATCH_REJECTED", logs)
    for argv in plan.get("pre_test_argv", []):
        if run(argv)["exit_code"]:
            return _error("HARNESS_PRE_TEST_FAILED", logs)
    test = run(plan["test_argv"])
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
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
    return _run_swe(request, context, "multi_runner")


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


def parse_multi_runner_report(output: str) -> dict[str, bool]:
    report = parse_pytest_report(output)
    for raw in output.splitlines():
        line = raw.strip()
        if " | " in line:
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
        for prefix, passed in (("--- PASS:", True), ("--- FAIL:", False)):
            if line.startswith(prefix):
                tokens = line[len(prefix) :].split()
                if tokens:
                    report[tokens[0]] = passed
        if line.startswith("not ok"):
            report.setdefault(line[6:].rsplit("- ", 1)[-1].strip(), False)
        elif line.startswith("ok "):
            report.setdefault(line[3:].rsplit("- ", 1)[-1].strip(), True)
    return report


def _pro_status(report: dict[str, bool], identifier: str) -> bool:
    # Parsers remove runner decorations. Test identity must otherwise match
    # exactly; suffix/substring matching can credit an entirely different test.
    return report.get(identifier, False)


def grade_report(
    output: str, fail_to_pass: list[str], pass_to_pass: list[str], *, parser="pytest"
) -> dict:
    parsers = {
        "pytest": parse_pytest_report,
        "django": parse_django_report,
        "multi_runner": parse_multi_runner_report,
    }
    if parser not in parsers:
        raise ValueError("UNKNOWN_SWE_LOG_PARSER")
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
    passed = sum(per_test.values())
    return {
        "success": passed == len(expected),
        "tests_run": len(report),
        "tests_passed": passed,
        "per_test": per_test,
    }
