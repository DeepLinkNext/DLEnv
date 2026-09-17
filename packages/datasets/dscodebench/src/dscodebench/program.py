"""Task-image subprocess entrypoint. Each invocation has a fresh sandbox."""

import contextlib
import json
import sys
from pathlib import Path

import test_runner as runner
from value_codec import decode, encode


def main(request):
    mode = request["mode"]
    if mode == "reference":
        code = runner.prepare_exec_code(
            request["code"],
            request["test_script"],
            random_seed=request["seed"],
            test_case_number=request["num_tests"],
            is_matplotlib_or_seaborn=request["is_plot"],
        )
        inputs, outputs = runner.get_code_output_list(code)
        return {"inputs": encode(inputs), "outputs": encode(outputs)}
    if mode == "candidate":
        code = runner.prepare_exec_code(
            request["code"],
            "",
            random_seed=request["seed"],
            is_matplotlib_or_seaborn=request["is_plot"],
            is_ground_truth_code=False,
        )
        _, outputs = runner.get_code_output_list(code, decode(request["inputs"]))
        return {"outputs": encode(outputs)}
    if mode == "compare":
        reference = decode(request["reference"])
        if not isinstance(reference, list):
            raise ValueError("Reference outputs must be a list")
        try:
            candidate = decode(request["candidate"])
            if not isinstance(candidate, list):
                raise ValueError("Candidate outputs must be a list")
        except Exception:
            candidate = []
        return {"flags": runner.evaluate_outputs(reference, candidate)}
    raise ValueError("Unknown evaluator mode")


if __name__ == "__main__":
    request = json.loads(Path(sys.argv[1]).read_text())
    with contextlib.redirect_stdout(sys.stderr):
        result = main(request)
    # Numerical test inputs/outputs may be much larger than a log or RPC frame.
    # Backend returns this private result file only to the protected evaluator.
    Path(sys.argv[2]).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
