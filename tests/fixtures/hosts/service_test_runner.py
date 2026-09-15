"""Actual isolated test runner fixture; not a dataset scoring rule."""

from pathlib import Path
import errno


def evaluate(request, context):
    assert not Path("/tmp/uenv-candidate/private-grading.txt").exists()
    try:
        Path("/tmp/uenv-candidate/illegal-write.txt").write_text("must fail")
    except OSError as error:
        assert error.errno in (errno.EROFS, errno.EACCES)
    else:
        raise AssertionError("candidate was writable")
    Path("/workspace/private-grading.txt").write_text("scorer-only")
    actual = "".join(p["text"] for p in request["final_answer"] if p["kind"] == "text")
    expected = request["private_data"]["data"]["answer"]
    # Execute a real subprocess inside the grading resource group.
    run = context.session.run(
        request["private_data"]["data"]["evaluation_plan"]["test_argv"],
        context.remaining_ms(),
    )
    success = actual == expected and run["stdout"] == b"5\n"
    return {
        "status": "ok",
        "success": success,
        "tests_run": 1,
        "tests_passed": int(success),
        "report": {
            "candidate_read_only": True,
            "private_workspace": True,
            "success": success,
        },
    }
