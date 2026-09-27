from .repository import prepare_repository
import re
import json

import time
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
    script, parser_ref = private.get("test_script"), private.get("test_parser")
    if bool(script) != bool(parser_ref):
        return _error("SWE_PRO_TEST_SCRIPT_AND_PARSER_REQUIRED", logs)
    if script:
        sandbox.write_file("/workspace/.uenv-pro-run.sh",
            relocate_official_paths(scorer.read_artifact(script).decode(), cwd).encode())
        sandbox.write_file("/workspace/.uenv-pro-parser.py",
            relocate_official_paths(scorer.read_artifact(parser_ref).decode(), cwd).encode())
    test = run(plan["test_argv"])
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
    if script:
        sandbox.write_file("/workspace/.uenv-pro-stdout.log", test["stdout"])
        sandbox.write_file("/workspace/.uenv-pro-stderr.log", test["stderr"])
        report_path = "/workspace/.uenv-pro-report.json"
        parsed = run(
            [
                "python3",
                "/workspace/.uenv-pro-parser.py",
                "/workspace/.uenv-pro-stdout.log",
                "/workspace/.uenv-pro-stderr.log",
                str(report_path),
            ]
        )
        if parsed["exit_code"]:
            return _error("SWE_PRO_TEST_PARSER_FAILED", logs)
        try:
            grade = grade_official_report(
                json.loads(sandbox.read_file(report_path)),
                private["fail_to_pass"],
                private["pass_to_pass"],
            )
        except (ValueError, KeyError, TypeError):
            return _error("SWE_PRO_INVALID_TEST_REPORT", logs)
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


class SweProScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        workspace = self.workspace
        prepare_repository(request.task, workspace, self.copy_artifact)
        report = _run_swe(request, self, workspace, "multi_runner")
        if report["status"] != "ok":
            raise RuntimeError(report["error"]["code"])
        workspace.write_file("score-report.json", json.dumps(report["report"]).encode())
        evidence = workspace.export_file("score-report.json", media_type="application/json")
        passed = report["success"]
        return ScoreResult(passed, [{"name": "resolved", "value": float(passed), "unit": "ratio", "direction": "higher"}],
                           float(passed), evidence=[evidence])


def grade_official_report(report, fail_to_pass, pass_to_pass):
    """Consume the official parser JSON without guessing project log formats."""
    actual = {}
    for test in report["tests"]:
        name, status = test["name"], test["status"]
        if not isinstance(name, str) or not name or status not in _STATUSES:
            raise ValueError("INVALID_OFFICIAL_TEST_RESULT")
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
    if not re.fullmatch(r"/[A-Za-z0-9_/-]+", cwd):
        raise ValueError("SWE_PRO_OFFICIAL_WORKSPACE_PATH_UNSUPPORTED")
    return re.sub(r"/app(?=/|$|[\s'\";:)}])", lambda _: cwd, source)


_STATUSES = {"PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS"}


def parse_pytest_report(output: str) -> dict[str, bool]:
    # Pytest may color both statuses and parts of node IDs, even in captured logs.
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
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
    pending = None

    def record(label, status):
        label = label.strip()
        match = re.fullmatch(r"(\S+) \(([^)]+)\)", label)
        identifier = match.group(2) + "." + match.group(1) if match else label
        if identifier:
            report[identifier] = status == "ok"

    for line in output.splitlines():
        line = line.strip()
        if line.startswith(("FAIL: ", "ERROR: ")):
            record(line.split(": ", 1)[1], "FAIL")
            pending = None
        elif " ... " in line:
            label, status = line.split(" ... ", 1)
            if status == "ok" or status.startswith(("FAIL", "ERROR", "skipped", "expected failure", "unexpected success")):
                record(label, status)
                pending = None
            else:
                pending = label
        elif line.endswith(" ..."):
            pending = line[:-4]
        elif pending and (line == "ok" or line.startswith(("FAIL", "ERROR", "skipped", "expected failure", "unexpected success"))):
            record(pending, line)
            pending = None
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
