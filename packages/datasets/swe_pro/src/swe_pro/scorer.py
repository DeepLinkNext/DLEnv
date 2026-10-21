from .repository import prepare_repository
import re
import json

import time
from uenv.sdk import Scorer, ScoreInput, ScoreResult
from uenv.sdk.errors import RpcError


def _answer(request, scorer):
    values = []
    for part in request.final_answer:
        if part["kind"] == "text":
            values.append(part["text"].encode())
        elif part["kind"] == "artifact":
            values.append(scorer.read_artifact(part["artifact"]))
        else:
            raise ValueError("TEST_EXECUTION_EXPECTS_TEXT_SUBMISSION")
    return b"\n".join(values)


def _error(code, report):
    return {
        "status": "error",
        "success": None,
        "tests_run": 0,
        "tests_passed": 0,
        "report": report,
        "error": {"code": code, "phase": "score", "message": code, "retryable": False},
    }


def _run_swe(request, scorer, sandbox, parser=None):
    """Replay the candidate in a pristine workspace and execute original V2 verifier."""
    import hashlib
    from .v2_materials import FILES, SOURCE_COMMIT, DATASET_REVISION
    private = request.private_data.model_dump()
    task = request.task.input.model_dump()
    if private["source_commit"] != SOURCE_COMMIT or private["dataset_revision"] != DATASET_REVISION:
        return _error("SWE_PRO_V2_PINNED_SOURCE_REQUIRED", {})
    cwd = task["workspace_path"]
    source = task["repo_source_path"]
    if source not in ("/app", "/testbed") or cwd != "/workspace/repo":
        return _error("SWE_PRO_V2_INVALID_REPOSITORY_PATH", {})
    plan = private["evaluation_plan"]
    deadline = time.monotonic() + plan["timeout_ms"] / 1000
    logs = []
    def run(argv):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        result = sandbox.run(argv, remaining, cwd=cwd)
        logs.append({"argv": argv, "exit_code": result["exit_code"], "stdout": result["stdout"].decode(errors="replace"), "stderr": result["stderr"].decode(errors="replace")})
        return result
    # Directory creation happens before bindings, preserving access to image source.
    if run(["mkdir", "-p", "/workspace/.uenv-pro-tests", "/workspace/.uenv-pro-logs"])["exit_code"]:
        return _error("SWE_PRO_V2_PRIVATE_DIRECTORY_FAILED", logs)
    for field, filename in FILES.items():
        content = scorer.read_artifact(private[field])
        if hashlib.sha256(content).hexdigest() != private["verifier_hashes"].get(filename):
            return _error("SWE_PRO_V2_ORIGINAL_FILE_HASH_MISMATCH", {"file": filename})
        sandbox.write_file("/workspace/.uenv-pro-tests/" + filename, content)
    candidate = "/workspace/.uenv-candidate.patch"
    patch = _answer(request, scorer)
    sandbox.write_file(candidate, patch)
    git = ["git", "-c", "safe.directory=" + cwd, "-c", "core.hooksPath=/dev/null"]
    if patch.strip() and run(git + ["apply", "--", candidate])["exit_code"]:
        return {"status": "ok", "success": False, "tests_run": 0, "tests_passed": 0, "report": {"reason": "candidate_patch_rejected", "commands": logs}}
    sandbox.configure_bindings([
        {"source": "repo", "destination": source},
        {"source": ".uenv-pro-tests", "destination": "/tests"},
        {"source": ".uenv-pro-logs", "destination": "/logs/verifier"},
    ])
    test = run(["bash", "/tests/test.sh"])
    try:
        report = json.loads(sandbox.read_file("/workspace/.uenv-pro-logs/output.json"))
        reward = sandbox.read_file("/workspace/.uenv-pro-logs/reward.txt").decode().strip()
        grade = grade_official_report(report, private["fail_to_pass"], private["pass_to_pass"])
        if reward not in ("0", "1") or (reward == "1") != grade["success"] or (test["exit_code"] == 0) != grade["success"]:
            return _error("SWE_PRO_V2_VERIFIER_PROTOCOL_MISMATCH", logs)
    except (OSError, ValueError, KeyError, TypeError):
        return _error("SWE_PRO_V2_VERIFIER_REPORT_MISSING_OR_INVALID", logs)
    return {"status": "ok", "success": grade["success"], "tests_run": grade["tests_run"], "tests_passed": grade["tests_passed"], "report": {"per_test": grade["per_test"], "commands": logs, "source_commit": SOURCE_COMMIT, "dataset_revision": DATASET_REVISION, "verifier_hashes": private["verifier_hashes"]}}


class SweProScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        workspace = self.workspace
        prepare_repository(request.task, workspace, self.copy_artifact)
        report = _run_swe(request, self, workspace, "multi_runner")
        workspace.write_file("score-report.json", json.dumps(report).encode())
        evidence = workspace.export_file("score-report.json", media_type="application/json")
        if report["status"] != "ok":
            raise RpcError(report["error"]["code"])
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
        actual[name] = actual.get(name, False) or status == "PASSED"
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
