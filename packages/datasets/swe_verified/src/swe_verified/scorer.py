import re

import time
import json
from uenv.sdk import Scorer, ScoreInput, ScoreResult


def _answer(request, scorer):
    values = []
    for part in request.final_answer:
        if part["kind"] == "text":
            values.append(part["text"])
        elif part["kind"] == "artifact":
            values.append(scorer.read_artifact(part["artifact"]).decode())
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


def _run_swe(request, scorer, sandbox, parser):
    private = request.private_data.model_dump()
    plan = private["evaluation_plan"]
    base = request.task.input.model_dump()["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    cwd = plan["cwd"]
    git = ["git", "-c", "safe.directory=" + cwd, "-c", "core.hooksPath=/dev/null"]
    logs = []
    deadline = time.monotonic() + plan["timeout_ms"] / 1000

    def run(argv):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        result = sandbox.run(argv, remaining, cwd=cwd)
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
        return _error("TEST_EXECUTION_REPOSITORY_RESET_FAILED", logs)
    for argv in request.task.input.model_dump().get("setup_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_REPOSITORY_SETUP_FAILED", logs)
    patch = _answer(request, scorer)
    candidate = "/workspace/.uenv-candidate.patch"
    sandbox.write_file(candidate, patch.encode())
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
    hidden = "/workspace/.uenv-hidden.patch"
    sandbox.write_file(hidden, scorer.read_artifact(private["test_patch"]))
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


class SweVerifiedScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        with self.sandbox(copy_task_workspace=True) as sandbox:
            report = _run_swe(request, self, sandbox, "django" if request.task.input.repo.strip().lower() == "django/django" else "pytest")
            if report["status"] != "ok":
                raise RuntimeError(report["error"]["code"])
            sandbox.write_file("score-report.json", json.dumps(report["report"]).encode())
            evidence = sandbox.export_file("score-report.json", media_type="application/json")
            passed = report["success"]
            return ScoreResult(passed, [{"name": "resolved", "value": float(passed), "unit": "ratio", "direction": "higher"}],
                               float(passed), evidence=[evidence])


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
