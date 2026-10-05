import json
import shutil
import tempfile
import time
from collections import ChainMap
from pathlib import Path
from uenv.sdk import Scorer, ScoreInput, ScoreResult
from .test_runner import evaluate_problem
from .exchange import spool_stream


class DscodebenchScorer(Scorer):
    def _run_program(self, *, argv, files, output_files=(), output_streams=()):
        # Each reference/candidate invocation has a separate workspace. The
        # candidate receives only the explicitly prepared inputs, never answers.
        self._remaining()
        with self.create_workspace() as sandbox:
            for path, value in files.items():
                self._remaining()
                sandbox.write_file(path, value.encode() if isinstance(value, str) else value)
            for asset in self._scoring_assets:
                self._remaining()
                # ArtifactRef's validated digest names the immutable input;
                # an author cannot choose a path that replaces scoring code.
                name = "asset-" + asset["digest"].split(":", 1)[1]
                cached = self._asset_directory / name
                if not cached.exists():
                    # The scoring role alone owns this cache. The SDK checks
                    # authorization, complete length and digest while streaming.
                    # Each reference/candidate/comparison sandbox still receives
                    # its own file; sandbox mutations cannot change this input.
                    with cached.open("wb") as output:
                        self.copy_artifact(asset, output)
                    self._remaining()
                sandbox.write_file(name, cached.read_bytes())
            if self._input_directory is not None and "inputs.manifest.json" in files:
                # The candidate is the sole consumer of the reference snapshot.
                # Its complete copy now lives in its own sandbox; comparison
                # uses output streams only. Release the private duplicate before run.
                shutil.rmtree(self._input_directory)
                self._input_directory = None
            for command in [*self._plan["setup_argv"], *self._plan.get("pre_test_argv", [])]:
                setup = sandbox.run(command, self._remaining(), cwd=self._plan["cwd"])
                if setup["exit_code"]:
                    raise RuntimeError("TEST_EXECUTION_SETUP_FAILED")
            result = sandbox.run(argv, self._remaining())
            outputs = {}
            streams = []
            if not result["exit_code"]:
                for name in output_files:
                    self._remaining()
                    try:
                        outputs[name] = sandbox.read_file(name)
                    except FileNotFoundError:
                        # A program may exit successfully without producing its
                        # result. The grading protocol rejects the missing field.
                        pass
                for prefix in output_streams:
                    self._remaining()
                    directory = tempfile.mkdtemp(prefix="stage-", dir=self._exchange_directory)
                    def read_chunk(name):
                        self._remaining()
                        return sandbox.read_file(name)
                    streams.append(spool_stream(read_chunk, directory, prefix))
                    if prefix == "inputs":
                        self._input_directory = Path(directory)
            self._remaining()
            return {"exit_code": result["exit_code"], "stdout": result["stdout"].decode(errors="replace"),
                    "stderr": result["stderr"].decode(errors="replace"), "output_files": ChainMap(outputs, *streams)}

    def _remaining(self):
        remaining = int((self._deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        return remaining

    def score(self, request: ScoreInput) -> ScoreResult:
        private = request.private_data
        if not private.reference_solution:
            raise ValueError("DSCODEBENCH_REFERENCE_SOLUTION_REQUIRED")
        plan = private.evaluation_plan
        self._plan = plan
        self._scoring_assets = private.scoring_assets
        self._deadline = time.monotonic() + plan["timeout_ms"] / 1000
        if plan["test_argv"]:
            raise ValueError("DSCODEBENCH_TEST_ARGV_MUST_BE_EMPTY")
        parts = []
        for part in request.final_answer:
            if part["kind"] == "text":
                parts.append(part["text"])
            elif part["kind"] == "artifact":
                parts.append(self.read_artifact(part["artifact"]).decode())
            else:
                raise ValueError("TEST_EXECUTION_EXPECTS_TEXT_SUBMISSION")
        with tempfile.TemporaryDirectory(prefix="uenv-dscode-score-") as directory:
            self._exchange_directory = Path(directory)
            self._asset_directory = Path(directory) / "assets"
            self._asset_directory.mkdir()
            self._input_directory = None
            try:
                result = evaluate_problem(
                    ground_truth_code=self.read_artifact(private.reference_solution).decode(),
                    candidate_code="\n".join(parts), test_script=self.read_artifact(private.tests).decode(),
                    num_tests=private.num_tests, random_seed=private.test_seed,
                    run_program=self._run_program,
                )
            finally:
                del self._exchange_directory
                del self._asset_directory
                del self._input_directory
        if result.get("error_category") in {"dependency_error", "test_execution_error", "timeout"}:
            raise RuntimeError("DSCODEBENCH_TEST_EXECUTION_FAILED: " + str(result.get("error")))
        self._remaining()
        self.workspace.write_file("score-report.json", json.dumps(result).encode())
        evidence = self.workspace.export_file("score-report.json", media_type="application/json")
        self._remaining()
        passed = result["passed"]
        return ScoreResult(passed, [{"name": "resolved", "value": float(passed), "unit": "ratio", "direction": "higher"}],
                           float(passed), evidence=[evidence])
