"""Regression tests for candidate/reference cardinality in DSCodeBench."""

from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/dscodebench")


import unittest
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

from dscodebench import test_runner as dscodebench


def plot_png(pixels):
    from PIL import Image
    with io.BytesIO() as buffer:
        Image.fromarray(pixels).save(buffer, format="PNG")
        return buffer.getvalue()


class DscodebenchScoringTests(unittest.TestCase):

    @unittest.skipUnless(importlib.util.find_spec("tensorflow"), "TensorFlow is not installed")
    def test_tensorflow_variable_handle_state_and_aliases(self):
        generator = """import tensorflow as tf
def test_case_input_generator(n):
    value = tf.Variable([1., 2.], trainable=False)
    other = tf.Variable([8., 9.])
    return [(value, value.handle, other)] * n
"""
        code = """import tensorflow as tf
def solve(x):
    variable, handle, other = x
    variable.assign_add(tf.ones_like(variable))
    return (variable.handle is handle, variable.trainable,
            tf.raw_ops.ReadVariableOp(resource=handle, dtype=tf.float32), other.read_value())
"""
        result = self.evaluate(code, generator, code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)

    def test_scipy_singleton_and_clone_identity_cross_programs(self):
        reference = "import scipy.stats as st\ndef solve(x): return x"
        generator = "import scipy.stats as st\ndef test_case_input_generator(n): return [st.norm] * n"
        self.assertTrue(self.evaluate(reference, generator, reference)["passed"])
        clone = "import scipy.stats as st\nimport copy\ndef solve(x): return copy.deepcopy(x)"
        result = self.evaluate(clone, generator, reference)
        self.assertEqual(result["tests_run"], 3)
        self.assertEqual(result["tests_passed"], 0)
        replacement = "import scipy.stats as st\nimport copy\ndef solve(x):\n    st.norm = copy.deepcopy(x)\n    return st.norm"
        result = self.evaluate(replacement, generator, reference)
        self.assertEqual(result["tests_run"], 3)
        self.assertEqual(result["tests_passed"], 0)

    def test_scipy_singleton_input_keeps_rng_state_and_cross_case_aliases(self):
        code = """import scipy.stats as st
import numpy as np
seen = []
def solve(x):
    dist, alias, rng = x
    prior = not seen or seen[0] is dist
    seen.append(dist)
    return (dist is st.norm, alias is dist, prior, dist.random_state is rng,
            dist.marker, dist.rvs())
"""
        for custom in (False, True):
            generator = """import scipy.stats as st
import numpy as np
def test_case_input_generator(n):
    st.norm.marker = 19
    st.norm.random_state = RNG
    return [(st.norm, st.norm, st.norm.random_state)] * n
""".replace("RNG", "np.random.RandomState(17)" if custom else "np.random.mtrand._rand")
            with self.subTest(custom_rng=custom):
                result = self.evaluate(code, generator, code)
                self.assertTrue(result["passed"], result)

    def test_uint8_chunked_comparison_matches_allclose_boundaries(self):
        import numpy as np
        values = np.arange(256, dtype=np.uint8)
        left = np.repeat(values, 256).reshape(256, 256)
        right = np.tile(values, 256).reshape(256, 256)
        pairs = [(left, left.copy()), (left, right),
                 (np.array([0], dtype=np.uint8), np.array([255], dtype=np.uint8)),
                 (np.array([254], dtype=np.uint8), np.array([255], dtype=np.uint8)),
                 (left[:, ::2], left.copy()[:, ::2]),
                 (left.T, left.copy().T),
                 (np.empty((0, 3), dtype=np.uint8), np.empty((0, 3), dtype=np.uint8)),
                 (left, left[None, :, :]), (left, left[0]),
                 (np.array([100000.0]), np.array([100000.5])),
                 (np.array([np.nan]), np.array([np.nan]))]
        for a, b in pairs:
            with self.subTest(shape_a=a.shape, shape_b=b.shape, dtype=a.dtype):
                self.assertEqual(dscodebench._allclose(a, b), bool(np.allclose(a, b, equal_nan=True)))
        self.assertFalse(dscodebench._allclose(np.zeros((2, 3), dtype=np.uint8),
                                             np.zeros((4, 3), dtype=np.uint8)))
        # A mismatch after the first chunk cannot be skipped.
        a = np.zeros(2 * 1024 * 1024 + 1, dtype=np.uint8)
        b = a.copy()
        b[-1] = 1
        self.assertFalse(dscodebench._allclose(a, b))

    def test_plot_png_roundtrip_preserves_rgb_values_and_comparison(self):
        import numpy as np
        from dscodebench.value_codec import encode_plot_image, decode
        from dscodebench.exchange import value_records, read_values

        pixels = np.random.default_rng(42).integers(0, 256, (37, 59, 3), dtype=np.uint8)
        encoded = encode_plot_image(plot_png(pixels))
        restored = decode(next(read_values(value_records([encoded]))))
        np.testing.assert_array_equal(restored, pixels)
        self.assertEqual(restored.dtype, pixels.dtype)
        self.assertTrue(dscodebench.values_equal(restored, pixels))
        changed = pixels.copy()
        changed[1, 2, 0] ^= 255
        self.assertFalse(dscodebench.values_equal(restored, changed))

    def test_plot_png_rejects_invalid_formats_and_oversized_decoding(self):
        import io
        import numpy as np
        from PIL import Image
        from dscodebench import value_codec

        for mode, format_name in (("RGB", "JPEG"), ("P", "GIF")):
            with self.subTest(mode=mode, format=format_name), io.BytesIO() as buffer:
                Image.new(mode, (8, 8)).save(buffer, format=format_name)
                with self.assertRaises(ValueError):
                    value_codec.decode({"type": "plot_png", "value": buffer.getvalue()})
        with self.assertRaises(Exception):
            value_codec.decode({"type": "plot_png", "value": b"not an image"})
        image = value_codec.encode_plot_image(plot_png(np.zeros((128, 128, 3), dtype=np.uint8)))
        with patch.object(value_codec, "MAX_VALUE_BYTES", 1024):
            with self.assertRaisesRegex(ValueError, "size"):
                value_codec.decode(image)
            with self.assertRaisesRegex(ValueError, "size"):
                value_codec.encode_plot_image(b"x" * 1025)

    def test_plot_compression_fits_stream_without_changing_pixel_score(self):
        import numpy as np
        from dscodebench import exchange
        from dscodebench.value_codec import encode_plot_image, encode, decode

        # The unchanged stream budget applies to transport, not all decoded
        # pixels retained simultaneously. Only one RGB image is materialized.
        image = np.zeros((128, 128, 3), dtype=np.uint8)
        image[17:57, 21:92] = (31, 127, 253)
        files = {}
        with patch.object(exchange, "CHUNK_BYTES", 1024), patch.object(exchange, "MAX_CHUNKS", 8):
            with self.assertRaisesRegex(ValueError, "stream limit"):
                exchange.write_stream(exchange.value_records(encode(image) for _ in range(10)), files.__setitem__, "outputs")
            files.clear()
            exchange.write_stream(exchange.value_records(encode_plot_image(plot_png(image)) for _ in range(10)), files.__setitem__, "outputs")
            values = exchange.read_values(exchange.read_stream(files.__getitem__, "outputs"))
            self.assertEqual(sum(dscodebench.values_equal(decode(v), image) for v in values), 10)

    def test_plot_program_positive_and_wrong_pixels(self):
        code = "from PIL import Image\ndef solve(x, output_path='output.png'):\n    Image.new('RGB', (33, 25), (x, 12, 34)).save(output_path)"
        generator = "def test_case_input_generator(n): return range(n)"
        result = self.evaluate(code, generator, code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)
        result = self.evaluate(code.replace("(x, 12, 34)", "(x, 99, 34)"), generator, code)
        self.assertFalse(result["passed"], result)
        self.assertEqual(result["tests_passed"], 0)

    def test_private_stage_spooling_has_bounded_memory_and_lazy_reads(self):
        import hashlib
        import tracemalloc
        import zlib
        from collections import ChainMap
        from types import SimpleNamespace
        from dscodebench import exchange

        chunk_size = 1024 * 1024
        packed = zlib.compress(os.urandom(chunk_size), level=1)
        part = {"size": len(packed), "raw_size": chunk_size,
                "sha256": hashlib.sha256(packed).hexdigest()}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source").write_bytes(packed)
            del packed
            reads = []
            peaks = []
            for count in (3, 48):
                manifest = json.dumps({"version": 1, "chunks": [part] * count}).encode()
                def read_source(name):
                    return manifest if name.endswith(".json") else (root / "source").read_bytes()
                tracemalloc.start()
                destination = root / str(count)
                destination.mkdir()
                files = exchange.spool_stream(read_source, destination, "inputs")
                original_read = files.read_file
                def read_copy(name):
                    reads.append(name)
                    return original_read(name)
                files.read_file = read_copy
                reads.clear()
                renamed = exchange.rename_stream(files, "inputs", "inputs")
                payload = ChainMap({"request.json": "{}"}, renamed)
                self.assertEqual(len(payload), count + 2)
                self.assertFalse(reads, "mapping construction must not load payload blocks")
                for name, content in payload.items():
                    self.assertLessEqual(len(content), chunk_size + 65536)
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                peaks.append(peak)
                self.assertEqual(len(reads), count)
            self.assertLess(peaks[1], 6 * chunk_size)
            self.assertLess(peaks[1] - peaks[0], 2 * chunk_size)
            with self.assertRaises(ValueError):
                exchange.spool_stream(read_source, root, "invalid")

    def test_private_spool_reads_eight_mib_chunks_through_sdk_workspace(self):
        import base64
        from dscodebench import exchange
        from uenv.sdk.workspace import RemoteWorkspace, CHUNK_SIZE

        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as destination:
            payload = os.urandom(exchange.CHUNK_BYTES)
            exchange.write_stream([payload], lambda name, data: Path(source, name).write_bytes(data), "inputs")
            active, transfers = [], []
            def operation(method, **params):
                if method == "open":
                    self.assertFalse(active)
                    active.append(1)
                    return {"session_id": 1}
                self.assertEqual(active, [params["session_id"]])
                if method == "close":
                    active.clear()
                    return None
                self.assertEqual(method, "read")
                with Path(source, params["path"]).open("rb") as stream:
                    stream.seek(params["offset"])
                    content = stream.read(CHUNK_SIZE)
                transfers.append(len(content))
                return {"content": base64.b64encode(content).decode("ascii")}
            with RemoteWorkspace(operation) as workspace:
                files = exchange.spool_stream(workspace.read_file, destination, "inputs")
            self.assertFalse(active)
            self.assertGreater(len(transfers), 32)
            self.assertLessEqual(max(transfers), CHUNK_SIZE)
            self.assertEqual(b"".join(exchange.read_stream(files.__getitem__, "inputs")), payload)

    def test_scorer_workspace_spool_survives_stage_close_without_private_export(self):
        from types import SimpleNamespace
        from dscodebench.scorer import DscodebenchScorer

        active = {"workspace": None}
        class Workspace:
            def _activate(self):
                assert not self.closed
                if active["workspace"] not in (None, self):
                    raise RuntimeError("SCORING_SANDBOX_ALREADY_OPEN")
                active["workspace"] = self
            def __init__(self):
                self.temporary = tempfile.TemporaryDirectory()
                self.root = Path(self.temporary.name)
                self.closed, self.exports, self.written = False, [], set()
            def read_file(self, name):
                self._activate()
                return (self.root / name).read_bytes()
            def write_file(self, name, content):
                self._activate()
                self.written.add(name)
                (self.root / name).write_bytes(content)
            def export_file(self, name, **kwargs):
                self._activate()
                self.exports.append(name)
                return {"uri": "test://" + name}
            def run(self, argv, *args, **kwargs):
                self._activate()
                if json.loads(self.read_file("request.json"))["mode"] == "candidate":
                    assert scorer._input_directory is None
                    assert all(not path.exists() for path in input_spools)
                command = [sys.executable, *(str(self.root / Path(arg).name) for arg in argv[1:])]
                process = subprocess.run(command, cwd=self.root, capture_output=True, timeout=30)
                return {"exit_code": process.returncode, "stdout": process.stdout, "stderr": process.stderr}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                if active["workspace"] is self:
                    active["workspace"] = None
                self.closed = True
                self.temporary.cleanup()

        for failure in (None, "candidate", "reference"):
            with self.subTest(failure=failure), Workspace() as owner:
                stages, private_spools, input_spools = [], [], []
                def create_workspace():
                    self.assertTrue(all(stage.closed for stage in stages))
                    private_spools.append(scorer._exchange_directory)
                    if scorer._input_directory is not None:
                        input_spools.append(scorer._input_directory)
                    stage = Workspace()
                    stages.append(stage)
                    return stage
                good = "def solve(x): return x + 1"
                bad = "def solve(x): raise RuntimeError('failure')"
                artifacts = {"reference": bad if failure == "reference" else good,
                             "tests": "def test_case_input_generator(n): return range(n)"}
                scorer = DscodebenchScorer(workspace=owner, workspace_factory=None,
                                          read_artifact=lambda ref: artifacts[ref].encode(), read_trajectory=None)
                scorer.create_workspace = create_workspace
                private = SimpleNamespace(reference_solution="reference", tests="tests", num_tests=3, test_seed=42, scoring_assets=[],
                    evaluation_plan={"timeout_ms": 60000, "test_argv": [], "setup_argv": [], "cwd": "."})
                request = SimpleNamespace(private_data=private,
                    final_answer=[{"kind": "text", "text": bad if failure == "candidate" else good}])
                if failure == "reference":
                    with self.assertRaisesRegex(RuntimeError, "DSCODEBENCH_TEST_EXECUTION_FAILED"):
                        scorer.score(request)
                    self.assertFalse(owner.exports)
                else:
                    result = scorer.score(request)
                    self.assertEqual(result.success, failure is None)
                    self.assertEqual(owner.exports, ["score-report.json"])
                    self.assertEqual(owner.written, {"score-report.json"})
                    self.assertEqual(result.evidence, [{"uri": "test://score-report.json"}])
                    self.assertTrue(all(not stage.exports for stage in stages))
                    candidate_names = stages[1].written
                    self.assertIn("inputs.manifest.json", candidate_names)
                    self.assertFalse(any(name.startswith(("outputs.", "reference.", "candidate."))
                                         for name in candidate_names))
                self.assertTrue(all(stage.closed and not stage.root.exists() for stage in stages))
                self.assertTrue(all(not directory.exists() for directory in private_spools))
                self.assertFalse(hasattr(scorer, "_exchange_directory"))
            self.assertFalse(owner.root.exists(), "scoring owner cleans private spool after success or failure")

    def test_ordered_dictionary_uses_existing_mapping_comparison(self):
        from collections import OrderedDict
        from dscodebench.value_codec import encode, decode
        original = {"metrics": OrderedDict([("train", {"l2": [0.25, 0.125]}), ("valid", {"l2": [0.5]})])}
        restored = decode(encode(original))
        self.assertTrue(dscodebench.values_equal(restored, original))
        restored["metrics"]["valid"]["l2"][0] = 0.75
        self.assertFalse(dscodebench.values_equal(restored, original))


    def test_missing_candidate_outputs_are_failures_not_dropped_tests(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2, 3], [1]), [1, 0, 0])
        with patch.object(dscodebench, "evaluate_isolated", return_value=[1, 0, 0]):
            score = dscodebench.evaluate_problem(
                ground_truth_code="def solve(x): return x",
                candidate_code="def solve(x): return x",
                test_script="def test_case_input_generator(n): return range(n)",
            )
        self.assertFalse(score["passed"])
        self.assertEqual(score["tests_run"], 3)
        self.assertEqual(score["tests_passed"], 1)

    def test_extra_candidate_outputs_do_not_pass_by_matching_a_prefix(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 2, 3]), [1, 1, 0])

    def test_equal_length_and_empty_reference_semantics(self):
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 2]), [1, 1])
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], [1, 9]), [1, 0])
        self.assertEqual(dscodebench.evaluate_outputs([], [1]), [])
        self.assertEqual(dscodebench.evaluate_outputs([1, 2], []), [0, 0])

    def evaluate(self, candidate, generator, reference="def solve(x): return x"):
        self.requests = []
        self.stage_files = []
        self.stage_logs = []

        from collections import ChainMap
        from types import SimpleNamespace
        from dscodebench.exchange import spool_stream
        spool_dir = tempfile.TemporaryDirectory()
        self.addCleanup(spool_dir.cleanup)
        input_spool = None

        def run_program(*, argv, files, output_files, output_streams=()):
            nonlocal input_spool
            # Local protocol regression only. Linux sandbox isolation is tested
            # separately by the real Backend, never by this subprocess helper.
            self.requests.append(json.loads(files["request.json"]))
            self.stage_files.append(set(files))
            with tempfile.TemporaryDirectory() as directory:
                for name, content in files.items():
                    Path(directory, name).write_bytes(content.encode() if isinstance(content, str) else content)
                    self.assertLessEqual(Path(directory, name).stat().st_size, 64 * 1024 * 1024)
                if input_spool is not None and "inputs.manifest.json" in files:
                    import shutil
                    shutil.rmtree(input_spool)
                    input_spool = None
                args = [
                    sys.executable, "-X", "utf8",
                    *(str(Path(directory, Path(arg).name)) for arg in argv[1:]),
                ]
                process = subprocess.run(
                    args, capture_output=True, text=True, encoding="utf-8", timeout=60, cwd=directory
                )
                self.stage_logs.append(process.stderr)
                self.assertLessEqual(len(process.stdout.encode()) + len(process.stderr.encode()), 1024 * 1024)
                outputs = {name: Path(directory, name).read_bytes()
                           for name in output_files if Path(directory, name).is_file()}
                streams = []
                if process.returncode == 0:
                    for prefix in output_streams:
                        destination = Path(tempfile.mkdtemp(dir=spool_dir.name))
                        streams.append(spool_stream(lambda name: Path(directory, name).read_bytes(),
                                                    destination, prefix))
                        if prefix == "inputs":
                            input_spool = destination
                return {
                    "exit_code": process.returncode,
                    "stdout": process.stdout,
                    "stderr": process.stderr,
                    "output_files": ChainMap(outputs, *streams),
                }

        return dscodebench.evaluate_problem(
            ground_truth_code=reference,
            candidate_code=candidate,
            test_script=generator,
            num_tests=3,
            run_program=run_program,
        )

    def test_repeated_scientific_warnings_keep_first_and_do_not_abort_scoring(self):
        code = "import warnings\ndef solve(x):\n    warnings.simplefilter('always')\n    for _ in range(5000): warnings.warn('repeated convergence warning ' * 10)\n    return x"
        score = self.evaluate(code, "def test_case_input_generator(n): return range(n)", reference=code)
        self.assertTrue(score["passed"], score)
        for log in self.stage_logs[:2]:
            self.assertIn("repeated convergence warning", log)
            self.assertIn("diagnostic bytes; beginning and end retained", log)

    def test_large_distinct_logs_keep_edges_and_do_not_change_scores(self):
        code = "import sys, warnings\ndef solve(x):\n    print('BEGIN-DIAGNOSTICS')\n    warnings.simplefilter('always')\n    for i in range(5000):\n        warnings.warn('label-' + str(i))\n        sys.stderr.write('科学日志' * 30 + '\\n')\n    print('END-DIAGNOSTICS')\n    return x"
        score = self.evaluate(code, "def test_case_input_generator(n): return range(n)", reference=code)
        self.assertTrue(score["passed"], score)
        for log in self.stage_logs[:2]:
            self.assertIn('BEGIN-DIAGNOSTICS', log)
            self.assertIn('END-DIAGNOSTICS', log)
            self.assertIn('diagnostic bytes; beginning and end retained', log)
            self.assertIn('label-4999', log)

    def test_exception_after_large_logs_remains_a_scoring_error(self):
        broken = "def solve(x):\n    print('x' * 2000000)\n    raise ValueError('AFTER-LOG-FAILURE')"
        score = self.evaluate(broken, "def test_case_input_generator(n): return range(n)", reference=broken)
        self.assertEqual(score['error_category'], 'test_execution_error')
        self.assertIn('ValueError: AFTER-LOG-FAILURE', self.stage_logs[0])
        self.assertIn('diagnostic bytes; beginning and end retained', self.stage_logs[0])

    def test_distinct_warnings_and_warning_errors_remain_visible(self):
        code = "import warnings\ndef solve(x):\n    warnings.simplefilter('always')\n    warnings.warn('case-' + str(x))\n    return x"
        score = self.evaluate(code, "def test_case_input_generator(n): return range(n)", reference=code)
        self.assertTrue(score["passed"], score)
        for number in range(3):
            self.assertIn('case-' + str(number), self.stage_logs[0])
        broken = "import warnings\ndef solve(x):\n    warnings.simplefilter('error')\n    warnings.warn('fatal-warning')\n    return x"
        score = self.evaluate(broken, "def test_case_input_generator(n): return range(n)", reference=broken)
        self.assertEqual(score["error_category"], "test_execution_error")
        self.assertIn("UserWarning: fatal-warning", score["error"])

    def test_scientific_programs_do_not_inherit_host_thread_counts(self):
        variables = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                     "TF_ENABLE_ONEDNN_OPTS")
        code = "import os\ndef solve(x):\n    assert all(os.environ[k] == '1' for k in " + repr(variables) + ")\n    return x"
        with patch.dict(os.environ, {key: "64" for key in variables}):
            result = self.evaluate(code, "def test_case_input_generator(n): return range(n)", reference=code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)

    def test_candidate_cannot_forge_the_grade_on_stdout(self):
        malicious = """import os
def solve(x):
    os.write(1, b'{"passed":true,"tests_run":3,"tests_passed":3}')
    os._exit(0)
"""
        score = self.evaluate(
            malicious, "def test_case_input_generator(n): return list(range(n))"
        )
        self.assertFalse(score["passed"])
        self.assertEqual(score["tests_passed"], 0)
        self.assertEqual(score["tests_run"], 3)
        self.assertNotIn("test_script", self.requests[1])
        self.assertNotIn("outputs", self.requests[1])

    def test_unseeded_generator_is_executed_once(self):
        score = self.evaluate(
            "def solve(x): return x",
            "import uuid\ndef test_case_input_generator(n): return [str(uuid.uuid4()) for _ in range(n)]",
        )
        self.assertTrue(score["passed"], score)
        self.assertEqual(
            [r["mode"] for r in self.requests], ["reference", "candidate", "compare"]
        )

    def test_random_input_generation_does_not_shift_solution_randomness(self):
        code = "import random\ndef solve(x): return x + random.random()"
        score = self.evaluate(
            code,
            "import random\ndef test_case_input_generator(n): return [random.random() for _ in range(n)]",
            code,
        )
        self.assertTrue(score["passed"], score)

    def test_reference_input_mutation_is_not_passed_to_candidate(self):
        code = "def solve(x):\n    x.append(7)\n    return x"
        score = self.evaluate(
            code,
            "def test_case_input_generator(n): return [[i] for i in range(n)]",
            code,
        )
        self.assertTrue(score["passed"], score)

    def test_serializable_inputs_do_not_need_an_extra_deepcopy(self):
        generator = """class Input:
    def __init__(self, value): self.value = value
    def __deepcopy__(self, memo): raise RuntimeError('redundant input copy')
def test_case_input_generator(n): return [Input(i) for i in range(n)]
"""
        code = "def solve(x):\n    x.value += 1\n    return x.value"
        result = self.evaluate(code, generator, code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)

    def test_tensor_input_aliases_and_mutations_cross_program_boundary(self):
        generator = "import torch\ndef test_case_input_generator(n):\n    x = torch.arange(8)\n    return [(x, x[2:5])] * n"
        code = "def solve(x, view):\n    x[2] += 1\n    return int(view[0])"
        result = self.evaluate(code, generator, code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)

    @unittest.skipUnless(importlib.util.find_spec("tensorflow"), "requires TensorFlow task environment")
    def test_tensorflow_dataset_graph_preserves_aliases_and_lazy_values(self):
        generator = """import tensorflow as tf
def test_case_input_generator(n):
    dataset = tf.data.Dataset.range(9).shuffle(9, seed=17, reshuffle_each_iteration=False).repeat()
    return [(dataset, dataset)] * n
"""
        code = """def solve(dataset, same):
    assert dataset is same
    return list(dataset.take(7).as_numpy_iterator())
"""
        result = self.evaluate(code, generator, code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)

    @unittest.skipUnless(importlib.util.find_spec("tensorflow"), "requires TensorFlow task environment")
    def test_tensorflow_dataset_external_state_is_not_silently_dropped(self):
        generator = """import tensorflow as tf
def test_case_input_generator(n):
    dataset = tf.data.Dataset.from_generator(lambda: iter([1, 2]), output_signature=tf.TensorSpec((), tf.int32))
    return [dataset] * n
"""
        code = "def solve(dataset): return next(iter(dataset))"
        result = self.evaluate(code, generator, code)
        self.assertEqual(result["error_category"], "test_execution_error")
        self.assertEqual([request["mode"] for request in self.requests], ["reference"])

    def test_non_tensor_inputs_do_not_import_torch_in_execution(self):
        code = "import sys\ndef solve(x):\n    assert 'torch' not in sys.modules\n    assert 'tensorflow' not in sys.modules\n    return x + 1"
        result = self.evaluate(code, "def test_case_input_generator(n): return range(n)", code)
        self.assertTrue(result["passed"], result)

    def test_reference_callable_inputs_reach_candidate_without_reference_outputs(self):
        code = "def solve(f): return f(3)"
        score = self.evaluate(
            code,
            "def test_case_input_generator(n): return [lambda x: x + 2 for _ in range(n)]",
            code,
        )
        self.assertTrue(score["passed"], score)
        self.assertIn("inputs.manifest.json", self.stage_files[1])
        self.assertNotIn("outputs.manifest.json", self.stage_files[1])
        self.assertNotIn("reference.manifest.json", self.stage_files[1])
        self.assertNotIn("test_script", self.requests[1])
        self.assertNotIn("outputs", self.requests[1])

    def test_reference_type_inputs_reach_candidate(self):
        code = "def solve(t): return t(3)"
        score = self.evaluate(
            code,
            "def test_case_input_generator(n): return [float for _ in range(n)]",
            code,
        )
        self.assertTrue(score["passed"], score)

    def test_invalid_serialized_candidate_is_a_wrong_answer(self):
        code = """import os
def solve(x):
    os.write(1, b'{"outputs":{"type":"pickle","value":"executable"}}')
    os._exit(0)
"""
        score = self.evaluate(
            code, "def test_case_input_generator(n): return list(range(n))"
        )
        self.assertEqual(score["error_category"], "wrong_answer")

    def test_safe_transport_preserves_python_values(self):
        from dscodebench.value_codec import encode, decode

        values = {(1, 2): [b"bytes", {3, 4}, complex(1, 2), (None, True)]}
        self.assertEqual(decode(json.loads(json.dumps(encode(values)))), values)
        with self.assertRaises(ValueError):
            decode({"type": "pickle", "value": "anything"})

    def test_large_reference_candidate_and_comparison_use_files(self):
        # Three 3-MiB strings exceed both stdout's 1 MiB and RPC's 8 MiB.
        # Keep all test inputs identical between reference and candidate.
        score = self.evaluate(
            "def solve(x): return x",
            "def test_case_input_generator(n): return ['x' * (3 * 1024 * 1024) for _ in range(n)]",
        )
        self.assertTrue(score["passed"], score)
        self.assertEqual(score["tests_run"], 3)
        self.assertNotIn("outputs", self.requests[1])

    def test_scientific_comparison_data_preserves_types_and_exact_model_values(self):
        from dscodebench.value_codec import encode, decode

        def model(value):
            return decode({"type": "lightgbm_booster", "value": encode(value)})

        reference = model({"leaf_value": 1.0})
        self.assertTrue(dscodebench.values_equal(reference, model({"leaf_value": 1.0})))
        self.assertFalse(dscodebench.values_equal(reference, model({"leaf_value": 1.00000001})))
        self.assertFalse(dscodebench.values_equal(reference, {"leaf_value": 1.0}))
        with self.assertRaises(ValueError):
            decode({"type": "lightgbm_booster", "value": "not model data"})
        with self.assertRaises(ValueError):
            decode({"type": "multivariate_normal", "value": encode((1, 2))})

    def test_keras_config_comparison_is_data_only_and_preserves_meaning(self):
        from dscodebench.value_codec import encode, decode, normalize_keras_config

        left = [{"name": "dense_1", "dtype": "float32", "trainable": True,
                 "units": 64, "activation": "relu", "input_layers": ["input_12", 0, 0]}]
        right = [{"name": "dense_8", "dtype": "float64", "trainable": False,
                  "units": 64, "activation": "relu", "input_layers": ["input_4", 0, 0]}]
        def model(config):
            return decode({"type": "keras_model", "value": encode(normalize_keras_config(config))})
        self.assertTrue(dscodebench.values_equal(model(left), model(right)))
        right[0]["units"] = 65
        self.assertFalse(dscodebench.values_equal(model(left), model(right)))
        self.assertFalse(dscodebench.values_equal(model(left), normalize_keras_config(left)))
        self.assertEqual(left[0]["name"], "dense_1")
        with self.assertRaises(ValueError):
            decode({"type": "keras_model", "value": encode({"class_name": "executable"})})
        with self.assertRaises(ValueError):
            decode({"type": "tensorflow_tensor", "value": encode([1, 2])})

    def test_tensorflow_submodule_imports_seed_both_execution_paths(self):
        code = "from keras.layers import Dense\ndef solve(x): return x"
        script = "def test_case_input_generator(n): return list(range(n))"
        for reference in (True, False):
            prepared = dscodebench.prepare_exec_code(code, script if reference else "",
                is_ground_truth_code=reference, test_case_number=3)
            self.assertIn("tf.random.set_seed(42)", prepared)
            self.assertIn("random.seed(42)", prepared)

    def test_pandas_interval_frame_preserves_bounds_and_closure(self):
        import pandas as pd
        from dscodebench.value_codec import encode, decode

        index = pd.IntervalIndex.from_breaks([-0.001, 2.0, 5.0], closed="right", name="event_at")
        frame = pd.DataFrame({"removed": [2, 3], "observed": [1, 2]}, index=index)
        restored = decode(encode(frame))
        pd.testing.assert_frame_equal(frame, restored)
        changed = restored.copy()
        changed.index = changed.index.set_closed("left")
        self.assertFalse(dscodebench.values_equal(restored, changed))
        changed.index = pd.IntervalIndex.from_breaks([-0.001, 3.0, 5.0], closed="right")
        self.assertFalse(dscodebench.values_equal(restored, changed))
        for closed in ("left", "right", "both", "neither"):
            interval = pd.Interval(pd.Timestamp("2026-01-01"), pd.Timestamp("2026-02-01"), closed)
            self.assertEqual(decode(encode(interval)), interval)
        for data in ([0, 1], [0, 1, "executable"], "invalid"):
            with self.assertRaises(ValueError):
                decode({"type": "pandas_interval", "value": data})

    def test_streamed_comparison_exceeds_single_file_limit(self):
        # 3*25 MiB exceeds the public file limit before compression. Every
        # workspace file is checked by the helper, and all cases must survive.
        score = self.evaluate('def solve(x): return x',
                              "def test_case_input_generator(n): return ['x' * (25 * 1024 * 1024) for _ in range(n)]")
        self.assertTrue(score["passed"], score)
        self.assertEqual(score["tests_run"], 3)

    def test_scipy_tuple_results_preserve_comparison_fields_without_loading_classes(self):
        from collections import namedtuple
        from scipy import stats
        from dscodebench.value_codec import encode, decode
        values = [stats.kstest([0.1, 0.4, 0.9], 'norm'), stats.ttest_ind([1, 2, 3], [2, 3, 6]),
                  stats.linregress([1, 2, 3], [2, 5, 8]), stats.pearsonr([1, 2, 3], [2, 5, 8]),
                  namedtuple('Result', 'statistic pvalue')(1.25, 0.1)]
        for value in values:
            restored = decode(encode(value))
            self.assertIs(type(restored), tuple)
            self.assertTrue(dscodebench.values_equal(restored, tuple(value)))
            self.assertFalse(dscodebench.values_equal(restored, (999, *tuple(value)[1:])))

    def test_statistical_records_preserve_every_field_and_exact_equality(self):
        from scipy import stats
        from dataclasses import replace
        from dscodebench.value_codec import encode, decode, ScientificValue
        result = stats.page_trend_test([[1, 2, 3], [2, 1, 4]])
        restored = decode(encode(result))
        self.assertIsInstance(restored, ScientificValue)
        self.assertTrue(dscodebench.values_equal(restored, decode(encode(result))))
        for changed in (replace(result, statistic=result.statistic + 1),
                        replace(result, pvalue=result.pvalue + 1e-10),
                        replace(result, method='different')):
            self.assertFalse(dscodebench.values_equal(restored, decode(encode(changed))))
        with self.assertRaises(ValueError):
            decode({'type': 'scipy_record', 'value': encode(('os.system', {}))})

    def test_torch_comparison_objects_transport_only_numeric_fields(self):
        import copy
        import torch
        from dscodebench.value_codec import encode, decode, ScientificValue
        values = [torch.nn.Sequential(torch.nn.Linear(2, 3), torch.nn.ReLU()),
                  torch.nn.Linear(2, 3), torch.nn.Linear(2, 3, bias=False),
                  torch.utils.data.TensorDataset(torch.arange(6).reshape(3, 2))]
        for value in values:
            restored = decode(encode(value))
            self.assertIsInstance(restored, ScientificValue)
            other = copy.deepcopy(value)
            self.assertTrue(dscodebench.values_equal(restored, decode(encode(other))))
            with torch.no_grad():
                if isinstance(other, torch.utils.data.TensorDataset):
                    other.tensors[0][0, 0] += 1
                else:
                    next(other.parameters()).add_(1)
            self.assertFalse(dscodebench.values_equal(restored, decode(encode(other))))
        with self.assertRaises(TypeError):
            encode(torch.nn.ReLU())  # No broad module->Tensor fallback.
        for kind in ('torch_sequential', 'torch_linear', 'torch_dataset'):
            with self.assertRaises(ValueError):
                decode({'type': kind, 'value': 'bad fields'})

    def test_estimator_and_lightgbm_dataset_use_upstream_comparison_data(self):
        import numpy as np
        from sklearn.linear_model import LogisticRegression
        from lightgbm import Dataset
        from dscodebench.value_codec import encode, decode
        model = LogisticRegression(C=2)
        self.assertTrue(dscodebench.values_equal(decode(encode(model)), decode(encode(LogisticRegression(C=2)))))
        self.assertFalse(dscodebench.values_equal(decode(encode(model)), decode(encode(LogisticRegression(C=3)))))
        data = np.arange(40).reshape(20, 2)
        a = Dataset(data, label=np.arange(20) % 2, free_raw_data=False).construct()
        b = Dataset(data + 1, label=np.arange(20) % 2, free_raw_data=False).construct()
        self.assertTrue(dscodebench.values_equal(decode(encode(a)), decode(encode(a))))
        self.assertFalse(dscodebench.values_equal(decode(encode(a)), decode(encode(b))))

    def test_external_estimators_use_base_estimator_contract(self):
        from lightgbm import LGBMRegressor, LGBMClassifier
        from sklearn.base import BaseEstimator
        from dscodebench.value_codec import encode, decode, ScientificValue

        class UserEstimator(BaseEstimator):
            def __init__(self, strength=2):
                self.strength = strength

        for model, same, changed in (
            (LGBMRegressor(n_estimators=3), LGBMRegressor(n_estimators=3), LGBMRegressor(n_estimators=4)),
            (LGBMClassifier(n_estimators=3), LGBMClassifier(n_estimators=3), LGBMClassifier(n_estimators=4)),
            (UserEstimator(2), UserEstimator(2), UserEstimator(3)),
        ):
            restored = decode(encode(model))
            self.assertIsInstance(restored, ScientificValue)
            self.assertTrue(dscodebench.values_equal(restored, decode(encode(same))))
            self.assertFalse(dscodebench.values_equal(restored, decode(encode(changed))))
        # These expose identical parameter dictionaries, but upstream rejects
        # different concrete types before comparing parameters.
        self.assertFalse(dscodebench.values_equal(
            decode(encode(LGBMRegressor())), decode(encode(LGBMClassifier()))))

    def test_estimator_decode_keeps_candidate_class_as_data(self):
        from dscodebench.value_codec import decode, ScientificValue

        data = {"class": "not_installed.module.Model", "params": "{'strength': 2}"}
        self.assertEqual(decode({"type": "sklearn_estimator", "value": data}),
                         ScientificValue("sklearn_estimator", data))
        for invalid in ("old params only", {}, {"class": "", "params": "{}"},
                        {"class": "Model", "params": []}, {**data, "reduce": "os.system"}):
            with self.assertRaises(ValueError):
                decode({"type": "sklearn_estimator", "value": invalid})

    def test_lightgbm_estimators_cross_isolated_program_boundary(self):
        reference = "from lightgbm import LGBMRegressor\ndef solve(x): return ([x], LGBMRegressor(n_estimators=x))"
        generator = "def test_case_input_generator(n): return list(range(1, n + 1))"
        result = self.evaluate(reference, generator, reference)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_passed"], 3)
        for candidate in (
            "from lightgbm import LGBMRegressor\ndef solve(x): return ([x], LGBMRegressor(n_estimators=x + 1))",
            "from lightgbm import LGBMClassifier\ndef solve(x): return ([x], LGBMClassifier(n_estimators=x))",
        ):
            result = self.evaluate(candidate, generator, reference)
            self.assertEqual(result["error_category"], "wrong_answer", result)
            self.assertEqual(result["tests_run"], 3)
            self.assertEqual(result["tests_passed"], 0)

    def test_sequential_and_statistical_records_cross_isolated_program_boundary(self):
        sequential = 'import torch.nn as nn\ndef solve(x): return nn.Sequential(nn.Linear(x, 2), nn.ReLU())'
        record = 'from scipy import stats\ndef solve(x): return stats.page_trend_test([[1, 2, 3], [2, 1, x]])'
        for code, generator in ((sequential, 'def test_case_input_generator(n): return [2] * n'),
                                (record, 'def test_case_input_generator(n): return [4] * n')):
            result = self.evaluate(code, generator, code)
            self.assertTrue(result['passed'], result)
            self.assertEqual(result['tests_run'], 3)

    def test_large_incompressible_numeric_output_uses_bounded_files(self):
        # A single 72MiB array used to fail the64MiB JSON-record boundary.
        code = "import numpy as np\ndef solve(x): return np.random.default_rng(x).integers(0, 256, size=72*1024*1024, dtype=np.uint8)"
        result = self.evaluate(code, "def test_case_input_generator(n): return range(n)", code)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["tests_run"], 3)

    def test_case_outputs_are_lazy_and_execution_directory_is_released(self):
        code = dscodebench.prepare_exec_code(
            "def solve(x):\n    if x == 2: raise RuntimeError('third case')\n    return x",
            "def test_case_input_generator(n): return range(n)", test_case_number=3,
        )
        original = os.getcwd()
        with self.assertRaisesRegex(RuntimeError, 'third case'):
            with dscodebench.execute_cases(code) as (inputs, outputs):
                directory = os.getcwd()
                self.assertEqual(inputs, [0, 1, 2])
                self.assertEqual(next(outputs), 0)
                self.assertEqual(next(outputs), 1)
                next(outputs)
        self.assertEqual(os.getcwd(), original)
        self.assertFalse(Path(directory).exists())

    def test_numeric_frames_validate_buffers_shapes_and_truncation(self):
        import numpy as np
        from dscodebench import exchange
        from dscodebench.value_codec import encode, decode
        values = [np.arange(12).reshape(3, 4)[:, ::2], np.array([], dtype='U3'), np.datetime64('2026-01-01')]
        wire = b''.join(exchange.value_records(encode(v) for v in values))
        restored = [decode(v) for v in exchange.read_values(wire[i:i+13] for i in range(0, len(wire), 13))]
        for a, b in zip(values, restored):
            np.testing.assert_array_equal(a, b)
        with self.assertRaises(ValueError):
            list(exchange.read_values([wire[:-1]]))
        def frame(value, sizes, payload=b''):
            metadata = json.dumps({'value': value, 'buffers': sizes}).encode()
            return len(metadata).to_bytes(8, 'big') + metadata + payload
        for bad in (frame({'buffer': 1}, [1], b'x'), frame([{'buffer': 0}, {'buffer': 0}], [1], b'x'),
                    frame(None, [1], b'x'), frame(None, [True]), frame(None, [-1]),
                    frame(None, [exchange.MAX_VALUE_BYTES+1])):
            with self.assertRaises(ValueError):
                list(exchange.read_values([bad]))
        valid = encode(np.arange(3))
        for shape in ([4], [-1], [True], [3]*33):
            with self.assertRaises(ValueError):
                decode({**valid, 'shape': shape})
        with patch.object(exchange, 'MAX_VALUE_BYTES', 3), self.assertRaises(ValueError):
            list(exchange.value_records([encode(np.arange(3))]))

    def test_stream_chunks_integrity_limits_and_record_boundaries(self):
        from dscodebench import exchange

        files = {}
        values = [{"x": "value" * 100}, [1, 2, 3], None]
        with patch.object(exchange, 'CHUNK_BYTES', 31):
            exchange.write_stream(exchange.value_records(values), files.__setitem__, 'outputs')
            self.assertEqual(list(exchange.read_values(exchange.read_stream(files.__getitem__, 'outputs'))), values)
            renamed = exchange.rename_stream(files, 'outputs', 'reference')
            self.assertEqual(list(exchange.read_values(exchange.read_stream(renamed.__getitem__, 'reference'))), values)
            files['outputs.0000.zlib'] += b'extra'
            with self.assertRaises(ValueError):
                list(exchange.read_stream(files.__getitem__, 'outputs'))
        with self.assertRaises(ValueError):
            exchange.StreamFiles(lambda _: b'{"version":1,"chunks":[{"path":"../secret"}]}', 'outputs')
        with self.assertRaises(ValueError):
            exchange.write_stream([], files.__setitem__, '../secret')
        with self.assertRaises(ValueError):
            list(exchange.read_values([b'{"truncated":']))

    def test_stream_rejects_decompression_bomb_and_oversized_records(self):
        import hashlib
        import zlib
        from dscodebench import exchange

        content = zlib.compress(b'x' * 10000)
        manifest = {'version': 1, 'chunks': [{'size': len(content), 'raw_size': 100,
                                             'sha256': hashlib.sha256(content).hexdigest()}]}
        files = {'outputs.manifest.json': json.dumps(manifest).encode(), 'outputs.0000.zlib': content}
        with patch.object(exchange, 'CHUNK_BYTES', 100), self.assertRaises(ValueError):
            list(exchange.read_stream(files.__getitem__, 'outputs'))
        with patch.object(exchange, 'MAX_RECORD_BYTES', 5), self.assertRaises(ValueError):
            list(exchange.read_values([b'"abcdef"\n']))

    def test_seekable_chunk_reader_preserves_limits_and_integrity(self):
        from dscodebench import exchange

        files = {}
        content = b"header" + bytes(range(100))
        with patch.object(exchange, "CHUNK_BYTES", 17):
            writer = exchange.ChunkWriter(files.__setitem__, "inputs")
            writer.write(content[:19])
            writer.write(content[19:])
            self.assertEqual(writer.tell(), len(content))
            writer.finish()
            with self.assertRaises(ValueError):
                writer.write(b"late")
            with exchange.ChunkReader(files.__getitem__, "inputs", start=6) as reader:
                self.assertEqual(reader.read(21), bytes(range(21)))
                self.assertEqual(reader.seek(-5, 2), 95)
                target = bytearray(10)
                self.assertEqual(reader.readinto(target), 5)
                self.assertEqual(target[:5], bytes(range(95, 100)))
                reader.seek(0)
                self.assertEqual(reader.read(), bytes(range(100)))
                for position in (-1, 101):
                    with self.assertRaises(ValueError):
                        reader.seek(position)
                reader.seek(0)
                with patch.object(exchange, "MAX_VALUE_BYTES", 16), self.assertRaises(ValueError):
                    reader.read(17)
                with patch.object(exchange, "MAX_VALUE_BYTES", 16), self.assertRaises(ValueError):
                    reader.readinto(bytearray(17))
            with self.assertRaises(ValueError):
                reader.read(1)
            files["inputs.0002.zlib"] += b"corrupt"
            with exchange.ChunkReader(files.__getitem__, "inputs") as reader:
                reader.seek(34)
                with self.assertRaises(ValueError):
                    reader.read(1)
        with patch.object(exchange, "MAX_CHUNKS", 1), patch.object(exchange, "CHUNK_BYTES", 4):
            writer = exchange.ChunkWriter(files.__setitem__, "inputs")
            with self.assertRaises(ValueError):
                writer.write(b"12345")

    def test_tensorflow_output_stream_releases_model_cycles_without_resetting_state(self):
        import gc
        import random
        import types
        import weakref
        from dscodebench import value_codec, exchange
        program = types.ModuleType("program_under_test")
        program.__dict__["__file__"] = str(Path(dscodebench.__file__).with_name("program.py"))
        with patch.dict(sys.modules, {"test_runner": dscodebench, "value_codec": value_codec, "exchange": exchange}):
            exec(compile(Path(program.__file__).read_text(), program.__file__, "exec"), program.__dict__)
        class ModelCycle:
            pass
        references = []
        def value(index):
            model = ModelCycle()
            model.cycle = model
            references.append(weakref.ref(model))
            return index
        files = {}
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            state = random.getstate()
            with patch.dict(sys.modules, {"tensorflow": types.ModuleType("tensorflow")}), patch.object(program, "write_file", files.__setitem__):
                count = program.save_outputs((value(i) for i in range(200)), is_plot=False)
            self.assertEqual(count, 200)
            self.assertTrue(all(ref() is None for ref in references))
            self.assertEqual(random.getstate(), state)
            restored = [value_codec.decode(v) for v in exchange.read_values(exchange.read_stream(files.__getitem__, "outputs"))]
            self.assertEqual(restored, list(range(200)))
        finally:
            if was_enabled:
                gc.enable()

    def test_trusted_tensor_archive_preserves_models_cycles_and_storage_views(self):
        import torch
        import types
        from dscodebench import value_codec, exchange

        # program.py is a standalone sandbox entrypoint; bind its three sibling
        # imports to the existing package modules for this transport-only test.
        program = types.ModuleType("program_under_test")
        program.__dict__["__file__"] = str(Path(dscodebench.__file__).with_name("program.py"))
        with patch.dict(sys.modules, {"test_runner": dscodebench, "value_codec": value_codec, "exchange": exchange}):
            exec(compile(Path(program.__file__).read_text(), program.__file__, "exec"), program.__dict__)

        class LocalModel(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.layer = torch.nn.Linear(3, 2)
            def forward(self, x):
                return self.layer(x)

        tensor = torch.arange(12, dtype=torch.float32)
        model = LocalModel()
        inputs = [tensor, tensor[2:8:2], tensor, model, model, lambda x: x + 2]
        inputs.append(inputs)
        files = {}
        with patch.object(program, "write_file", files.__setitem__), patch.object(program, "read_file", files.__getitem__):
            program.save_inputs(inputs)
            restored = program.load_inputs()
        self.assertIs(restored[0], restored[2])
        self.assertIs(restored[3], restored[4])
        self.assertIs(restored[6], restored)
        self.assertEqual(restored[5](3), 5)
        restored[0][4] = 99
        self.assertEqual(restored[1][1].item(), 99)
        self.assertEqual(tensor[4].item(), 4)
        torch.testing.assert_close(restored[3](torch.ones(1, 3)), model(torch.ones(1, 3)))
        self.assertFalse(program.has_torch_storage([1, {"plain": "text"}]))
        self.assertTrue(program.has_torch_storage(inputs))
        # Even with torch already imported, ordinary inputs keep the cheaper
        # pickle path, including pickle protocol-5 multidimensional buffers.
        import numpy as np
        ordinary = [np.arange(20000).reshape(100, 200), lambda x: x * 2]
        files.clear()
        with patch.object(program, "write_file", files.__setitem__), patch.object(program, "read_file", files.__getitem__), \
                patch.object(torch, "save", side_effect=AssertionError("unexpected torch format")):
            program.save_inputs(ordinary)
            restored = program.load_inputs()
        with exchange.ChunkReader(files.__getitem__, "inputs") as reader:
            self.assertEqual(reader.read(9), b"DSINPUT1P")
        np.testing.assert_array_equal(restored[0], ordinary[0])
        self.assertEqual(restored[1](3), 6)


if __name__ == "__main__":
    unittest.main()
