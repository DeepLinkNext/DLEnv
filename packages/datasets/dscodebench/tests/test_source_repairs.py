from contextlib import ExitStack
import hashlib
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "source_repairs", Path(__file__).parents[1] / "src/dscodebench/source_repairs.py")
repairs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repairs)


class InitialAccumulatorRepairTest(unittest.TestCase):
    # Public synthetic fixture; no benchmark reference implementation is embedded.
    source = "a = torch.empty(3)\nb = torch.empty(3)\n"
    corrected = "a = torch.zeros(3)\nb = torch.zeros(3)\n"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {
            'REPAIRS': {},
            'INITIAL_ACCUMULATOR_SOURCE_SHA': hashlib.sha256(self.source.encode()).hexdigest(),
            'INITIAL_ACCUMULATOR_CORRECTED_SHA': hashlib.sha256(self.corrected.encode()).hexdigest(),
        }.items():
            self.stack.enter_context(patch.object(repairs, name, value))

    def rows(self):
        return [{'problem_id': 'target', 'ground_truth_code': self.source,
                 'test_script': 'unchanged', 'code_problem': 'unchanged'},
                {'problem_id': 'other', 'ground_truth_code': 'unrelated'}]

    def test_new_publication_only_changes_pinned_reference(self):
        source = self.rows()
        result, changes = repairs.repair_rows(source)
        self.assertEqual(source, self.rows())
        self.assertEqual(result[0], {**source[0], 'ground_truth_code': self.corrected})
        self.assertEqual(result[1], source[1])
        self.assertEqual(changes, [{'sample_id': 'target', 'field': 'ground_truth_code',
                                  'before_sha256': repairs.INITIAL_ACCUMULATOR_SOURCE_SHA,
                                  'after_sha256': repairs.INITIAL_ACCUMULATOR_CORRECTED_SHA}])

    def test_changed_upstream_is_rejected(self):
        rows = self.rows()
        rows[0]['ground_truth_code'] += '# upstream changed\n'
        with self.assertRaisesRegex(ValueError, 'INITIAL_ACCUMULATOR_SOURCE_CHANGED'):
            repairs.repair_rows(rows)

    def test_duplicate_reference_is_rejected(self):
        rows = self.rows()
        rows.append({**rows[0], 'problem_id': 'duplicate'})
        with self.assertRaisesRegex(ValueError, 'INITIAL_ACCUMULATOR_SOURCE_CHANGED'):
            repairs.repair_rows(rows)

    def test_already_corrected_publication_is_not_repaired_again(self):
        rows = self.rows()
        rows[0]['ground_truth_code'] = self.corrected
        with self.assertRaisesRegex(ValueError, 'INITIAL_ACCUMULATOR_SOURCE_CHANGED'):
            repairs.repair_rows(rows)

    def test_unexpected_repair_bytes_are_rejected(self):
        with patch.object(repairs, 'INITIAL_ACCUMULATOR_CORRECTED_SHA', '0' * 64):
            with self.assertRaisesRegex(ValueError, 'INITIAL_ACCUMULATOR_REPAIR_CHANGED'):
                repairs.repair_rows(self.rows())


if __name__ == '__main__':
    unittest.main()
