from .repository import prepare_repository
from .command_output import run_captured as _run_test
import re

import time
import json
from uenv.sdk import Scorer, ScoreInput, ScoreResult
from uenv.sdk.errors import RpcError


def _answer(request, scorer):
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


def _run_swe(request, scorer, sandbox, parser):
    private = request.private_data.model_dump()
    plan = private["evaluation_plan"]
    base = request.task.input.model_dump()["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    cwd = plan["cwd"]
    # Hydra parameterizes its official test IDs with absolute image paths.
    # Execute the same checkout at its declared image path through the SDK
    # binding, rather than rewriting expected IDs or grading aliases.
    image_cwd = "/testbed" if getattr(request.task.input, 'repo', None) == "swesmith/facebookresearch__hydra.0f03eb60" else cwd
    git = ["git", "-c", "safe.directory=" + image_cwd, "-c", "core.hooksPath=/dev/null"]
    logs = []
    deadline = time.monotonic() + plan["timeout_ms"] / 1000

    def run(argv, *, test_output=False):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        execution_argv = argv
        if image_cwd != cwd:
            execution_argv = ["bash", "-c", 'cd -- "$1" || exit; shift; exec "$@"',
                              "uenv-swe-image-cwd", image_cwd, *argv]
        result = _run_test(sandbox, execution_argv, remaining, cwd)
        logs.append(
            {
                "argv": argv,
                "cwd": image_cwd,
                "exit_code": result["exit_code"],
                "stdout": result["stdout"].decode(errors="replace"),
                "stderr": result["stderr"].decode(errors="replace"),
                **({"timed_out": True} if result.get("timed_out") else {}),
                **({"error_code": result["error_code"]} if result.get("error_code") else {}),
            }
        )
        return result

    official = private.get("test_patch") is None
    if official:
        try:
            base = scoring_base(base, git, run, repo=getattr(request.task.input, "repo", None))
        except ValueError as error:
            return _error(str(error), logs)
        if (
            run(git + ["reset", "--hard", base])["exit_code"]
            or run(git + ["clean", "-fd", "-e", "*.egg-info"])["exit_code"]
        ):
            return _error("TEST_EXECUTION_REPOSITORY_RESET_FAILED", logs)
        # This is a fresh scorer workspace, never the agent's working tree.
        # Preserve ignored image build dependencies and explicitly exclude editable
        # metadata, which is not ignored by every repository. Deleting egg-info
        # leaves stale user egg-links
        # that make the next install fail against the read-only /testbed package.
        # Official scoring restores the parent that still contains hidden tests.
        # Its checkout has changed, so reapply the public setup for that tree.
    patch = _answer(request, scorer)
    # Text responses can end at EOS without a final LF. This is the package's
    # explicit transport normalization, not patch repair; retain the original answer.
    if patch and not patch.endswith(b'\n'):
        patch += b'\n'
    candidate = "/workspace/.uenv-candidate.patch"
    sandbox.write_file(candidate, patch)
    if patch.strip() and run(git + ["apply", "--", str(candidate)])["exit_code"]:
        return {
            "status": "ok",
            "success": False,
            "tests_run": 0,
            "tests_passed": 0,
            "report": {"reason": "candidate_patch_rejected", "commands": logs},
        }
    if official:
        for argv in request.task.input.setup_argv:
            if run(argv)["exit_code"]:
                return _error("TEST_EXECUTION_REPOSITORY_SETUP_FAILED", logs)
    for argv in plan["setup_argv"]:
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_SETUP_FAILED", logs)
    if official:
        from .official import restored_test_paths
        tracked = run(git + ["ls-tree", "-r", "--name-only", "-z", base], test_output=True)
        if tracked["exit_code"]:
            return _error("SWE_SMITH_TEST_TREE_UNAVAILABLE", logs)
        paths = [p for p in tracked["stdout"].decode().split("\0") if p]
        try:
            tests = restored_test_paths(request.task.input.repo, paths,
                                        [*private["fail_to_pass"], *private["pass_to_pass"]])
        except ValueError as error:
            return _error(str(error), logs)
        for start in range(0, len(tests), 128):
            literals = [":(literal)" + p for p in tests[start:start + 128]]
            if run(git + ["checkout", base, "--", *literals])["exit_code"]:
                return _error("SWE_SMITH_TEST_RESTORE_FAILED", logs)
    else:
        hidden = "/workspace/.uenv-hidden.patch"
        sandbox.write_file(hidden, scorer.read_artifact(private["test_patch"]))
        if run(git + ["apply", "--", str(hidden)])["exit_code"]:
            return _error("TEST_EXECUTION_TEST_PATCH_REJECTED", logs)
    for argv in plan.get("pre_test_argv", []):
        if run(argv)["exit_code"]:
            return _error("TEST_EXECUTION_PRE_TEST_FAILED", logs)
    test = run(plan["test_argv"], test_output=True)
    if test.get("timed_out"):
        if test.get("error_code") == "PROCESS_TIMEOUT":
            # Only the original test command's process deadline is a failed
            # candidate. Setup and platform/outer deadlines retain error semantics.
            # Do not grade a partial log as a complete successful test run.
            return {
                "status": "ok",
                "success": False,
                "tests_run": 0,
                "tests_passed": 0,
                "report": {"reason": "candidate_test_timeout",
                           "test_run_complete": False,
                           "test_counts_available": False,
                           "commands": logs},
            }
        return _error("SCORER_TIMEOUT", logs)
    output = (
        test["stdout"].decode(errors="replace")
        + "\n"
        + test["stderr"].decode(errors="replace")
    )
    if official:
        from .official import grade as official_grade
        grade = official_grade(request.task.input.model_dump()["repo"], output,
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
        "report": {"tests_run": grade["tests_run"], "tests_passed": grade["tests_passed"],
                   "per_test": grade["per_test"], "commands": logs},
    }


class SweSmithScorer(Scorer):
    def score(self, request: ScoreInput) -> ScoreResult:
        workspace = self.workspace
        prepare_repository(request.task, workspace, self.copy_artifact)
        if request.task.input.repo == "swesmith/iterative__dvc.1d6ea681":
            # This pinned DVC version hardcodes /var/tmp/dvc on Linux and
            # ignores DVC_SITE_CACHE_DIR there. Bind only a directory owned
            # by this scoring workspace; keep the image root read-only and
            # retain the admitted disk quota and every original graded test.
            cache = ".uenv-dvc-site-cache"
            if workspace.run(["mkdir", "-p", cache])["exit_code"]:
                raise RpcError("SWE_SMITH_SITE_CACHE_PREPARATION_FAILED")
            workspace.configure_bindings([{"source": cache, "destination": "/var/tmp/dvc"}])
        if request.task.input.repo == "swesmith/facebookresearch__hydra.0f03eb60":
            from pathlib import PurePosixPath
            source = str(PurePosixPath(request.task.input.workspace_path).relative_to('/workspace'))
            workspace.configure_bindings([{"source": source, "destination": "/testbed"}])
        report = _run_swe(request, self, workspace, "django" if request.task.input.repo.strip().lower() == "django/django" else "pytest")
        workspace.write_file("score-report.json", json.dumps(report["report"]).encode())
        evidence = workspace.export_file("score-report.json", media_type="application/json")
        if report["status"] != "ok":
            raise RpcError(report["error"]["code"], diagnostic_ref=evidence)
        passed = report["success"]
        return ScoreResult(passed, [{"name": "resolved", "value": float(passed), "unit": "ratio", "direction": "higher"}],
                           float(passed), evidence=[evidence])


def scoring_base(base, git, run, *, repo=None):
    """Restore hidden tests without ever discarding the task's bug commit."""
    message = run(git + ["show", "-s", "--format=%s", base])
    parent = run(git + ["rev-parse", base + "^"])
    changes = run(git + ["diff-tree", "--no-commit-id", "--name-status", "-r", base])
    if any(result["exit_code"] for result in (message, parent, changes)):
        raise ValueError("SWE_SMITH_TEST_COMMIT_UNAVAILABLE")
    marker = message["stdout"].decode().strip()
    entries = changes["stdout"].decode().splitlines()
    if marker == "Remove F2P Tests":
        if any(not line.startswith("D\t") for line in entries):
            raise ValueError("SWE_SMITH_UNEXPECTED_TASK_COMMIT")
        resolved = parent["stdout"].decode().strip()
    elif marker == "Bug Patch" and repo == "swesmith/markedjs__marked.dbf29d91":
        # This pinned JavaScript profile leaves tests in the public task tree.
        # Its parent is clean source: scoring there would silently erase the
        # bug. Accept only source modifications and keep this exact bug commit.
        from pathlib import PurePosixPath
        from .official import profile
        repository = profile(repo)
        if not entries or any(not line.startswith("M\t") or repository._is_test_path(
                str(PurePosixPath(line[2:]).parent), PurePosixPath(line[2:]).name)
                for line in entries):
            raise ValueError("SWE_SMITH_UNEXPECTED_TASK_COMMIT")
        commit = run(git + ["rev-parse", "--verify", base + "^{commit}"])
        if commit["exit_code"]:
            raise ValueError("SWE_SMITH_TEST_COMMIT_UNAVAILABLE")
        resolved = commit["stdout"].decode().strip()
    else:
        raise ValueError("SWE_SMITH_UNEXPECTED_TASK_COMMIT")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", resolved):
        raise ValueError("SWE_SMITH_INVALID_TEST_COMMIT")
    return resolved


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
