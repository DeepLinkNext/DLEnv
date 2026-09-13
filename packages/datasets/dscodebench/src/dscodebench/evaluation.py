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


def evaluate(request, context):
    import json

    private = request["private_data"]["data"]
    if not private.get("reference_solution"):
        return _error("DSCODEBENCH_REFERENCE_SOLUTION_REQUIRED", {})
    plan = private["evaluation_plan"]
    # This adapter executes the retained evaluator directly. A command belongs
    # to a command-based adapter and must never be silently ignored here.
    if plan["test_argv"]:
        return _error("DSCODEBENCH_TEST_ARGV_MUST_BE_EMPTY", {})
    for argv in [*plan["setup_argv"], *plan.get("pre_test_argv", [])]:
        result = context.session.run(argv, context.remaining_ms(), cwd=plan["cwd"])
        if result["exit_code"]:
            return _error("HARNESS_SETUP_FAILED", {})
    arguments = {
        "ground_truth_code": context.read_artifact(
            private["reference_solution"]
        ).decode(),
        "candidate_code": _answer(request, context),
        "test_script": context.read_artifact(private["tests"]).decode(),
        "num_tests": private["num_tests"],
        "random_seed": private["test_seed"],
    }
    request_path = ".uenv-dscodebench-request.json"
    context.session.write_file(request_path, json.dumps(arguments).encode())
    from importlib.resources import files

    runner_path = ".uenv-dscodebench-runner.py"
    context.session.write_file(
        runner_path, files(__package__).joinpath("test_runner.py").read_bytes()
    )
    command = context.session.run(
        [
            "python3",
            str(context.session.workspace / runner_path),
            str(context.session.workspace / request_path),
        ],
        context.remaining_ms(),
        cwd=plan["cwd"],
    )
    if command["exit_code"]:
        return _error(
            "DSCODEBENCH_EVALUATOR_FAILED",
            {
                "exit_code": command["exit_code"],
                "stderr": command["stderr"].decode(errors="replace"),
            },
        )
    try:
        result = json.loads(command["stdout"])
    except (ValueError, UnicodeDecodeError):
        return _error("DSCODEBENCH_INVALID_REPORT", {})
    if not isinstance(result, dict) or not isinstance(result.get("passed"), bool):
        return _error("DSCODEBENCH_INVALID_REPORT", {})
    if result.get("error_category") in {"dependency_error", "harness_error", "timeout"}:
        return _error("DSCODEBENCH_HARNESS_FAILED", result)
    return {
        "status": "ok",
        "success": result["passed"],
        "tests_run": result["tests_run"],
        "tests_passed": result["tests_passed"],
        "report": result,
    }
