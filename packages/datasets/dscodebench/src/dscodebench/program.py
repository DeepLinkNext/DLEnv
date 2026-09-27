"""Task-image subprocess entrypoint. Each invocation has a fresh sandbox."""

import contextlib
import io
import json
import itertools
import os
import sys
from pathlib import Path

import test_runner as runner
from value_codec import decode, encode
from exchange import write_stream, read_stream, value_records, read_values


class DiagnosticLog(io.TextIOBase):
    """Bound Python library diagnostics independently of numerical results.

    Retain the first and last 128 KiB, including an explicit truncation notice.
    Direct native file-descriptor writes still obey the Workspace output limit.
    This stream is not a security boundary and never changes warning filters.
    """
    _EDGE_BYTES = 128 * 1024

    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def write(self, text):
        data = text.encode("utf-8", errors="replace")
        self.total_bytes += len(data)
        count = min(len(data), self._EDGE_BYTES - len(self.head))
        self.head.extend(data[:count])
        remainder = data[count:]
        if len(remainder) >= self._EDGE_BYTES:
            self.tail[:] = remainder[-self._EDGE_BYTES:]
        else:
            self.tail.extend(remainder)
            del self.tail[:max(0, len(self.tail) - self._EDGE_BYTES)]
        return len(text)

    def render(self):
        omitted = self.total_bytes - len(self.head) - len(self.tail)
        if not omitted:
            return (self.head + self.tail).decode("utf-8", errors="replace")
        notice = f"\nDSCodeBench: omitted {omitted} diagnostic bytes; beginning and end retained.\n"
        return self.head.decode("utf-8", errors="replace") + notice + self.tail.decode("utf-8", errors="replace")


@contextlib.contextmanager
def capture_diagnostics():
    output = sys.stderr
    log = DiagnosticLog()
    try:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            yield
    finally:
        output.write(log.render())
        output.flush()


def read_file(name):
    return Path(name).read_bytes()


def write_file(name, content):
    (Path(__file__).resolve().parent / name).write_bytes(content)


def save_outputs(outputs):
    count = 0
    def values():
        nonlocal count
        for value in outputs:
            yield encode(value)
            count += 1
    write_stream(value_records(values()), write_file, "outputs")
    return count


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
        # Official generators can produce callables, dtype classes and fitted
        # estimators. Only this protected reference process produces this blob;
        # it is restored exclusively inside the candidate's fresh sandbox.
        # joblib is already part of the DSCodeBench scientific environment.
        from joblib.externals import cloudpickle
        with runner.execute_cases(code) as (inputs, outputs):
            write_stream([cloudpickle.dumps(inputs)], write_file, "inputs")
            return {"count": save_outputs(outputs)}
    if mode == "candidate":
        code = runner.prepare_exec_code(
            request["code"],
            "",
            random_seed=request["seed"],
            is_matplotlib_or_seaborn=request["is_plot"],
            is_ground_truth_code=False,
        )
        from joblib.externals import cloudpickle
        inputs = cloudpickle.loads(b"".join(read_stream(read_file, "inputs")))
        with runner.execute_cases(code, inputs) as (_, outputs):
            return {"count": save_outputs(outputs)}
    if mode == "compare":
        reference = (decode(value) for value in read_values(read_stream(read_file, "reference")))

        def candidates():
            try:
                for value in read_values(read_stream(read_file, "candidate")):
                    yield decode(value)
            except Exception:
                # Invalid candidate data cannot turn into a scoring failure or
                # drop the remaining reference cases. Missing outputs fail.
                return

        missing = object()
        flags = [int(expected is not missing and actual is not missing and runner.values_equal(actual, expected))
                 for expected, actual in itertools.zip_longest(reference, candidates(), fillvalue=missing)]
        return {"flags": flags}
    raise ValueError("Unknown evaluator mode")


if __name__ == "__main__":
    # Independent test programs run concurrently across tasks. Keep scientific
    # libraries single-threaded in every stage instead of using host CPU count
    # inside a task's much smaller CPU quota. This is not a security boundary.
    for variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                     "TF_NUM_INTRAOP_THREADS", "TF_NUM_INTEROP_THREADS"):
        os.environ[variable] = "1"
    request = json.loads(Path(sys.argv[1]).read_text())
    with capture_diagnostics():
        result = main(request)
    # Numerical test inputs/outputs may be much larger than a log or RPC frame.
    # Backend returns this private result file only to the protected evaluator.
    Path(sys.argv[2]).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
