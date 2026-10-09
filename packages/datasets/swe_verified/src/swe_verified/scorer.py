from .repository import prepare_repository
import re

import time
import json
from uenv.sdk import Scorer, ScoreInput, ScoreResult
from uenv.sdk.errors import RpcError


def _answer(request, scorer):
    """Preserve Git patch artifact bytes; only text submissions need encoding."""
    values = []
    for part in request.final_answer:
        if part["kind"] == "text":
            values.append(part["text"].encode("utf-8"))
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


def _restore_test_files(run, git, base, hidden):
    """Restore only hidden-test paths, preserving candidate production changes.

    SWE-bench's make_eval_script_list_py (4fb588b22f97cb17f0556d55f1d2d4e38b821067)
    resets test files before applying its patch.
    Ask Git to decode paths (including spaces and renames), rather than parsing
    diff headers. An empty patch must never become a bare checkout of base.
    """
    # Git's apply --numstat emits only the destination of a rename, even with
    # -z. Inspect the reverse patch too to recover its source path, matching
    # SWE-bench get_modified_files without parsing quoted diff headers.
    paths = []
    for direction in ([], ["--reverse"]):
        result = run(git + ["apply", *direction, "--numstat", "-z", "--", hidden])
        if result["exit_code"]:
            return False
        records = iter(result["stdout"].split(b"\0"))
        for record in records:
            if not record:
                continue
            fields = record.split(b"\t", 2)
            if len(fields) != 3:
                return False
            names = [fields[2]] if fields[2] else [next(records, b""), next(records, b"")]
            for name in names:
                path = name.decode("utf-8", errors="surrogateescape")
                if (not path or path.startswith("/") or
                        any(part in ("", ".", "..", ".git") for part in path.split("/"))):
                    return False
                if path not in paths:
                    paths.append(path)
    for path in paths:
        exists = run(git + ["ls-tree", "-z", base, "--", path])
        if exists["exit_code"]:
            return False
        if exists["stdout"]:
            # Only exact file paths may be reset, never a directory/submodule.
            entry = exists["stdout"].split(b"\t", 1)[0].split()
            if len(entry) != 3 or entry[1] != b"blob":
                return False
            command = ["checkout", base, "--", path]
        else:
            # Hidden tests may add a new file already created by the candidate.
            # No -d: a colliding directory remains an explicit apply failure.
            command = ["clean", "-f", "-x", "--", path]
        if run(git + command)["exit_code"]:
            return False
    return True


def _apply_candidate_patch(run, git, candidate):
    """Use the complete SWE-bench 02e7a74 candidate-application policy.

    The same commit owns the vendored repository parsers. Failed --reject
    attempts may leave partial edits; upstream restores the tree before every
    fallback and accepts a completed patch only after a reverse check.
    https://github.com/SWE-bench/SWE-bench/blob/02e7a74ffd0b707aab73d203fe87bdc7c76afc8e/swebench/harness/run_evaluation.py
    """
    commands = (
        git + ["apply", "--verbose", candidate],
        git + ["apply", "--verbose", "--3way", candidate],
        git + ["apply", "--verbose", "--reject", candidate],
        ["patch", "--batch", "--forward", "--fuzz=5", "-p1", "-i", candidate],
    )
    for attempt, argv in enumerate(commands):
        if attempt:
            run(git + ["checkout", "--", "."])
            run(git + ["clean", "-fd"])
        if run(argv)["exit_code"] == 0:
            return True
    return run(git + ["apply", "--check", "--reverse", candidate])["exit_code"] == 0


def _run_test(sandbox, argv, timeout_ms, cwd):
    """Keep full test logs under the existing Workspace file-size contract.

    Workspace.run has a 1 MiB command-output bound. Tests may emit more while
    still finishing normally; capture both streams as workspace files instead
    of truncating them or changing their exit status or test arguments.
    """
    stdout_path = "/workspace/.uenv-test.stdout"
    stderr_path = "/workspace/.uenv-test.stderr"
    sandbox.write_file(stdout_path, b"")
    sandbox.write_file(stderr_path, b"")
    result = sandbox.run([
        "/bin/sh", "-c",
        'stdout=$1; stderr=$2; shift 2; exec "$@" >"$stdout" 2>"$stderr"',
        "uenv-swe-test", stdout_path, stderr_path, *argv,
    ], timeout_ms, cwd=cwd)
    # These existing file capabilities still reject oversized or unsafe files.
    return {"exit_code": result["exit_code"],
            "stdout": sandbox.read_file(stdout_path),
            "stderr": sandbox.read_file(stderr_path)}


def _run_swe(request, scorer, sandbox, parser):
    private = request.private_data.model_dump()
    plan = private["evaluation_plan"]
    base = request.task.input.model_dump()["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    cwd = plan["cwd"]
    git = ["git", "--literal-pathspecs", "-c", "safe.directory=" + cwd, "-c", "core.hooksPath=/dev/null"]
    logs = []
    deadline = time.monotonic() + plan["timeout_ms"] / 1000

    def run(argv, *, test_output=False):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        result = (_run_test(sandbox, argv, remaining, cwd) if test_output
                  else sandbox.run(argv, remaining, cwd=cwd))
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
    sandbox.write_file(candidate, patch)
    if patch.strip() and not _apply_candidate_patch(run, git, candidate):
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
    if not _restore_test_files(run, git, base, hidden):
        return _error("TEST_EXECUTION_TEST_PATCH_REJECTED", logs)
    if run(git + ["apply", "--", str(hidden)])["exit_code"]:
        return _error("TEST_EXECUTION_TEST_PATCH_REJECTED", logs)
    for argv in plan.get("pre_test_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_PRE_TEST_FAILED", logs)
    test = run(plan["test_argv"], test_output=True)
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
    grade = grade_report(
        output, private["fail_to_pass"], private["pass_to_pass"], parser=parser,
        repo=request.task.input.model_dump().get("repo"), exit_code=test["exit_code"]
    )
    if not grade["execution_consistent"]:
        return _error("TEST_EXECUTION_INCONSISTENT_STATUS", logs)
    # Pytest also uses exit 4 for conftest import failures, which a candidate
    # patch can cause. Only explicit selector/usage diagnostics identify that
    # exit as a harness error; preserve normal grading for candidate failures.
    usage_error = re.search(
        r"(?m)^ERROR: (?:not found:|file or directory not found:|found no collectors|unrecognized arguments:)",
        re.sub(r"\x1b\[[0-9;]*m", "", output),
    )
    no_execution = test["exit_code"] in (0, 3, 5) or (test["exit_code"] == 4 and usage_error)
    if parser in ("pytest", "sympy") and not grade["tests_run"] and no_execution:
        return _error("TEST_EXECUTION_NO_TESTS", logs)
    return {
        "status": "ok",
        "success": grade["success"],
        "tests_run": grade["tests_run"],
        "tests_passed": grade["tests_passed"],
        "report": {"per_test": grade["per_test"], "commands": logs},
    }


class SweVerifiedScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        workspace = self.workspace
        prepare_repository(request.task, workspace, self.copy_artifact)
        parser = {"django/django": "django", "sympy/sympy": "sympy"}.get(
            request.task.input.repo.strip().lower(), "pytest"
        )
        report = _run_swe(request, self, workspace, parser)
        if report["status"] != "ok":
            raise RpcError(report["error"]["code"])
        workspace.write_file("score-report.json", json.dumps(report["report"]).encode())
        evidence = workspace.export_file("score-report.json", media_type="application/json")
        passed = report["success"]
        return ScoreResult(passed, [{"name": "resolved", "value": float(passed), "unit": "ratio", "direction": "higher"}],
                           float(passed), evidence=[evidence])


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


def parse_sympy_report(output: str) -> dict[str, bool]:
    """Read native bin/test verbose statuses using SWE-bench's SymPy test IDs.

    Modern profiles and explicit pytest commands retain their full node IDs.
    Native error, failure, expected-failure and skip markers are never passes.
    """
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    report = parse_pytest_report(output)
    for line in output.splitlines():
        match = re.fullmatch(
            r"(test_\S+)\s+(ok|F|E|f|s|XFAIL|SKIP)(?:\s+\[(?:OK|FAIL)\])?",
            line.strip(),
        )
        if match:
            report[match[1]] = match[2] == "ok"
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


def grade_report(
    output: str, fail_to_pass: list[str], pass_to_pass: list[str], *, parser="pytest", repo=None, exit_code=None
) -> dict:
    parsers = {
        "pytest": parse_pytest_report,
        "django": parse_django_report,
        "sympy": parse_sympy_report,
    }
    if parser not in parsers:
        raise ValueError("UNKNOWN_SWE_LOG_PARSER")
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError("SWE_EXPECTED_TESTS_REQUIRED")
    if repo:
        from .official_parsers import MAP_REPO_TO_PARSER_PY
        if repo not in MAP_REPO_TO_PARSER_PY:
            raise ValueError("UNKNOWN_SWE_REPOSITORY_PARSER")
        clean = re.sub(r"\x1b\[[0-9;]*m", "", output)
        report = MAP_REPO_TO_PARSER_PY[repo](clean, None)
        if repo == "django/django":
            # The adapter stores canonical module.method IDs; upstream logs
            # retain 'method (module)' labels. Normalize keys, not outcomes.
            report = {canonical_django_id(k): v for k, v in report.items()}
        per_test = {identifier: required_test_passed(identifier, report,
                    maintained=identifier not in fail_to_pass) for identifier in expected}
    else:
        # Explicit custom runner callers keep their existing parser contract.
        report = parsers[parser](output)
        per_test = {identifier: report.get(identifier, False) for identifier in expected}
    passed = sum(per_test.values())
    return {
        "success": passed == len(expected),
        "execution_consistent": not (repo and exit_code not in (None, 0) and report
            and not any(status in ("FAILED", "ERROR") for status in report.values())),
        "tests_run": len(report),
        "tests_passed": passed,
        "per_test": per_test,
    }


def canonical_django_id(label):
    match = re.fullmatch(r"(\S+) \(([^)]+)\)", label.strip())
    return match.group(2) + "." + match.group(1) if match else label


def required_test_passed(case, statuses, *, maintained=False):
    """Pinned SWE-bench grading: exact IDs, then unambiguous truncated IDs.

    F2P accepts PASSED/XFAIL; P2P also accepts SKIPPED. Missing cases fail.
    Prefix matching is restricted to the dataset's unclosed parameter IDs.
    """
    key = case if case in statuses else None
    passing = {"PASSED", "XFAIL"}
    if key is None and case.count("[") > case.count("]"):
        matches = [k for k in statuses if k.startswith(case)]
        if matches and len({statuses[k] in passing for k in matches}) == 1:
            key = matches[0]
    return key is not None and (statuses[key] in passing or
                                maintained and statuses[key] == "SKIPPED")
