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


def evaluate(request, context):
    from .test_runner import evaluate_problem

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
            return _error("TEST_EXECUTION_SETUP_FAILED", {})
    arguments = {
        "ground_truth_code": context.read_artifact(
            private["reference_solution"]
        ).decode(),
        "candidate_code": _answer(request, context),
        "test_script": context.read_artifact(private["tests"]).decode(),
        "num_tests": private["num_tests"],
        "random_seed": private["test_seed"],
    }
    # The protected evaluator owns the grade. Candidate code runs in a fresh
    # Backend sandbox and receives inputs only, never the reference/report.
    result = evaluate_problem(**arguments, run_program=context.run_program)
    if result.get("error_category") in {"dependency_error", "test_execution_error", "timeout"}:
        return _error("DSCODEBENCH_TEST_EXECUTION_FAILED", result)
    return {
        "status": "ok",
        "success": result["passed"],
        "tests_run": result["tests_run"],
        "tests_passed": result["tests_passed"],
        "report": result,
    }
