"""Public-context retrieval uses only issue identifiers and the task HEAD."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from uenv.sdk.package_loader import load_package
ROOT = Path(__file__).resolve().parents[1]
load_package(ROOT / 'packages/datasets/swe_smith')
from swe_smith.context import collect_context, instruction_symbols, CONTEXT_CHAR_LIMIT


class SmithContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init')
        self.git('config', 'user.email', 'test@invalid')
        self.git('config', 'user.name', 'Context test')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, stderr=subprocess.STDOUT)

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-m', 'public task')

    def test_head_only_excludes_history_untracked_and_worktree_modifications(self):
        (self.root/'public.py').write_text('def calculate_total():\n    return 0\n')
        (self.root/'hidden_test.py').write_text('PRIVATE_SENTINEL calculate_total\n')
        self.commit()
        self.git('rm', 'hidden_test.py'); self.commit()
        (self.root/'public.py').write_text('PRIVATE_REPLACEMENT\n')
        (self.root/'untracked.py').write_text('PRIVATE_UNTRACKED calculate_total\n')
        found = collect_context(self.root, 'Fix `calculate_total` in public.py')
        text = json.dumps(found)
        self.assertIn('return 0', text)
        self.assertNotIn('PRIVATE_', text)
        self.assertNotIn('hidden_test.py', text)
        self.assertNotIn('untracked.py', text)

    def test_explicit_path_precedes_ambiguous_symbol_matches(self):
        (self.root/'a.py').write_text('def calculate_total():\n    return 1\n')
        (self.root/'b.py').write_text('def calculate_total():\n    return 2\n')
        self.commit()
        found = collect_context(self.root, 'Fix `calculate_total` in b.py')
        self.assertTrue(found['files'][0].startswith('File: b.py'))
        self.assertLessEqual(sum(map(len, found['files'])), CONTEXT_CHAR_LIMIT)

    def test_no_match_does_not_invent_context(self):
        (self.root/'a.py').write_text('value = 1\n'); self.commit()
        self.assertEqual(collect_context(self.root, 'Fix `nonexistent_identifier`')['files'], [])

    def test_explicit_filename_without_symbol_match_returns_source(self):
        (self.root/'a.py').write_text('value = 1\n'); self.commit()
        found = collect_context(self.root, 'Fix a.py')
        self.assertEqual(len(found['files']), 1)
        self.assertIn('value = 1', found['files'][0])

    def test_source_budget_reports_incomplete_retrieval(self):
        (self.root/'a.py').write_text('def calculate_total():\n    return 1\n'); self.commit()
        with patch('swe_smith.context.SCAN_BYTE_LIMIT', 4):
            found = collect_context(self.root, 'Fix `calculate_total`')
        self.assertTrue(found['retrieval_limited'])
        self.assertEqual(found['files'], [])

    def test_symlink_blob_is_not_read(self):
        (self.root/'a.py').write_text('def calculate_total():\n    return 1\n'); self.commit()
        oid = subprocess.check_output(['git', 'hash-object', '-w', '--stdin'],
                                      input=b'/etc/passwd', cwd=self.root).decode().strip()
        self.git('update-index', '--add', '--cacheinfo', '120000', oid, 'secret.py')
        self.git('commit', '-m', 'public symlink')
        self.assertEqual(collect_context(self.root, 'Read secret.py')['files'], [])

    def test_public_identifiers_only_and_bounded(self):
        names = instruction_symbols(' '.join(f'`name{i}`' for i in range(100)) + ' `self` `return`')
        self.assertEqual(len(names), 24)
        self.assertNotIn('self', names)


if __name__ == '__main__':
    unittest.main()
