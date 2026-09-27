"""Regression tests for candidate/reference cardinality in DSCodeBench."""

from pathlib import Path
from uenv.sdk.package_loader import load_package

load_package(Path(__file__).resolve().parents[1] / "packages/datasets/dscodebench")


import unittest
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

from dscodebench import test_runner as dscodebench


class DscodebenchScoringTests(unittest.TestCase):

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

        def run_program(*, argv, files, output_files, output_streams=()):
            from dscodebench.exchange import collect_stream
            # Local protocol regression only. Linux sandbox isolation is tested
            # separately by the real Backend, never by this subprocess helper.
            self.requests.append(json.loads(files["request.json"]))
            self.stage_files.append(set(files))
            with tempfile.TemporaryDirectory() as directory:
                for name, content in files.items():
                    Path(directory, name).write_bytes(content.encode() if isinstance(content, str) else content)
                    self.assertLessEqual(Path(directory, name).stat().st_size, 64 * 1024 * 1024)
                args = [
                    sys.executable,
                    *(str(Path(directory, Path(arg).name)) for arg in argv[1:]),
                ]
                process = subprocess.run(
                    args, capture_output=True, text=True, timeout=60, cwd=directory
                )
                self.stage_logs.append(process.stderr)
                self.assertLessEqual(len(process.stdout.encode()) + len(process.stderr.encode()), 1024 * 1024)
                outputs = {name: Path(directory, name).read_bytes()
                           for name in output_files if Path(directory, name).is_file()}
                if process.returncode == 0:
                    for prefix in output_streams:
                        outputs.update(collect_stream(lambda name: Path(directory, name).read_bytes(), prefix))
                return {
                    "exit_code": process.returncode,
                    "stdout": process.stdout,
                    "stderr": process.stderr,
                    "output_files": outputs,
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
        variables = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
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
            exchange.collect_stream(lambda _: b'{"version":1,"chunks":[{"path":"../secret"}]}', 'outputs')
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


if __name__ == "__main__":
    unittest.main()
