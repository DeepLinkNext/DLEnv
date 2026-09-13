import json
from pathlib import Path
import unittest
from copy import deepcopy

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_package
from uenv.sdk.data_preparation import normalize_rows, validate_sample

ROOT = Path(__file__).resolve().parents[3]


class DataPreparation(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.bundled()
        self.package = load_package(ROOT/'packages/datasets/gsm8k')
        self.dataset = {'id': 'own-math-data', 'revision': 'immutable-v1', 'split': 'train', 'subset': ''}
        self.row = {'id': 'item-1', 'question': '2+3?', 'answer': 'Reasoning.\n#### 5'}

    def prepare(self, rows=None):
        return list(normalize_rows(self.package, self.dataset, rows or [self.row], registry=self.registry))

    def test_adapter_produces_public_task_and_separate_answer_with_stable_identity(self):
        first = self.prepare()[0]
        self.assertEqual(first, self.prepare()[0])
        self.assertEqual(first['task']['dataset'], self.dataset)
        self.assertEqual(first['task']['input']['data'], {'instruction': '2+3?'})
        self.assertEqual(first['private_data']['data'], {'answer': '5'})
        self.assertNotIn('private_data', first['task'])
        self.assertNotIn('episode_id', first['task'])
        validate_sample(first, self.registry)

    def test_duplicate_samples_and_missing_revision_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.prepare([self.row, self.row])
        self.dataset['revision'] = ''
        with self.assertRaisesRegex(ValueError, 'revision'):
            self.prepare()

    def test_revision_changes_identity_and_modified_input_invalidates_digest(self):
        sample = self.prepare()[0]
        self.dataset['revision'] = 'immutable-v2'
        self.assertNotEqual(sample['task']['task_id'], self.prepare()[0]['task']['task_id'])
        sample['task']['input']['data']['instruction'] = 'Modified'
        with self.assertRaisesRegex(ValueError, 'input_digest'):
            validate_sample(sample, self.registry)

    def test_bridge_uses_same_submission_path_and_omits_unused_private_material(self):
        from uenv.bridge import UEnvClient
        batch = json.loads((ROOT/'tests/fixtures/contracts/episodes/gsm8k/batch_request.json').read_text())
        run = batch['run_spec']
        with UEnvClient('http://127.0.0.1:1', registry=self.registry) as client:
            normalized = self.prepare()
            raw = client.prepare_raw(run, [self.row], package_directory=self.package['directory'], dataset=self.dataset)
            standard = client.prepare(run, normalized)
            self.assertEqual(raw['episodes'][0]['task'], standard['episodes'][0]['task'])
            self.assertEqual(raw['run_spec'], standard['run_spec'])
            run['purpose'] = 'trajectory_collection'
            run['scoring'] = {'enabled': False}
            normalized[0]['private_data'] = {'malformed': 'irrelevant when not scoring'}
            public = client.prepare(run, normalized)
            self.assertNotIn('private_data', public['episodes'][0])
            mismatched = deepcopy(run)
            mismatched['dataset_package']['version'] = 'another-version'
            with self.assertRaisesRegex(ValueError, 'must match'):
                client.prepare_raw(mismatched, [self.row], package_directory=self.package['directory'], dataset=self.dataset)


if __name__ == '__main__':
    unittest.main()
