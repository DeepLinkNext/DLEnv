"""Repeated metadata resolution must retain all publication validation rules."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import unittest

from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry
from uenv.sdk.data_preparation import validate_dataset_releases
from uenv.sdk.schema_registry import canonical_bytes

ROOT = Path(__file__).resolve().parents[3]


class DatasetReleaseValidationTests(unittest.TestCase):
    def setUp(self):
        self.release = json.loads((ROOT / 'tests/fixtures/contracts/episodes/gsm8k/dataset_release.json').read_text())
        validate_dataset_releases([self.release])

    def refresh_index_digest(self, release):
        payload = canonical_bytes(release['execution_index'])
        release['manifest']['execution_index'].update(
            digest='sha256:' + hashlib.sha256(payload).hexdigest(), size_bytes=len(payload))

    def test_copies_and_concurrent_callers_preserve_contents(self):
        copies = [deepcopy(self.release) for _ in range(8)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda item: validate_dataset_releases([item]), copies))
        for result in results:
            self.assertEqual(next(iter(result.values())), self.release)
        next(iter(results[0].values()))['execution_index']['samples'][0]['task_digest'] = 'sha256:' + 'b' * 64
        self.assertEqual(next(iter(validate_dataset_releases([self.release]).values())), self.release)

    def test_changed_content_with_unchanged_claimed_identity_is_rejected(self):
        damaged = deepcopy(self.release)
        damaged['execution_index']['samples'][0]['task_digest'] = 'sha256:' + 'b' * 64
        with self.assertRaisesRegex(ValueError, 'DATASET_INDEX_DIGEST_MISMATCH'):
            validate_dataset_releases([damaged])
        damaged = deepcopy(self.release)
        damaged['manifest']['execution_index']['size_bytes'] += 1
        with self.assertRaisesRegex(ValueError, 'DATASET_INDEX_DIGEST_MISMATCH'):
            validate_dataset_releases([damaged])

    def test_rehashed_invalid_schema_and_duplicate_samples_are_rejected(self):
        damaged = deepcopy(self.release)
        damaged['execution_index']['samples'][0]['unexpected'] = True
        self.refresh_index_digest(damaged)
        with self.assertRaises(ValidationError):
            validate_dataset_releases([damaged])
        damaged = deepcopy(self.release)
        damaged['execution_index']['samples'].append(deepcopy(damaged['execution_index']['samples'][0]))
        self.refresh_index_digest(damaged)
        with self.assertRaisesRegex(ValueError, 'DUPLICATE_SAMPLE_ID'):
            validate_dataset_releases([damaged])

    def test_custom_contract_is_not_replaced_by_bundled_cache(self):
        registry = SchemaRegistry.bundled()
        registry.core['$defs']['DatasetExecutionIndex'] = False
        with self.assertRaises(ValidationError):
            validate_dataset_releases([self.release], registry=registry)

    def test_binding_index_owns_its_snapshot(self):
        from uenv.sdk.data_preparation import validate_bound_sample
        batch = json.loads((ROOT / 'tests/fixtures/contracts/episodes/gsm8k/batch_request.json').read_text())
        episode = batch['episodes'][0]
        sample = {key: episode[key] for key in ('task', 'private_data') if key in episode}
        component = self.release['manifest']['dataset_package']
        releases = validate_dataset_releases([self.release])
        expected = validate_bound_sample(sample, component, releases)
        self.release['execution_index']['samples'].clear()
        exposed = next(iter(releases.values()))
        exposed['execution_index']['samples'].clear()
        actual = validate_bound_sample(sample, component, releases)
        self.assertEqual(expected, actual)
        actual['dataset']['id'] = 'changed-return-value'
        self.assertEqual(expected, validate_bound_sample(sample, component, releases))
        changed = deepcopy(sample)
        changed['task']['sample_id'] = 'absent'
        with self.assertRaisesRegex(ValueError, 'DATASET_SAMPLE_MISMATCH'):
            validate_bound_sample(changed, component, releases)

    def test_cross_release_conflicts_are_checked_after_individual_success(self):
        changed = deepcopy(self.release)
        changed['execution_index']['samples'][0]['task_digest'] = 'sha256:' + 'b' * 64
        self.refresh_index_digest(changed)
        validate_dataset_releases([changed])
        with self.assertRaisesRegex(ValueError, 'IMMUTABLE_DATASET_CONFLICT'):
            validate_dataset_releases([self.release, changed])
        changed = deepcopy(self.release)
        changed['manifest']['dataset']['id'] = 'another-dataset'
        changed['manifest']['dataset_package']['digest'] = 'sha256:' + 'c' * 64
        validate_dataset_releases([changed])
        with self.assertRaisesRegex(ValueError, 'IMMUTABLE_PACKAGE_CONFLICT'):
            validate_dataset_releases([self.release, changed])


if __name__ == '__main__':
    unittest.main()
