"""All publications use the same digest-checked cache, including schema files."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from uenv.sdk.hub import HubClient


class HubFileCacheTests(unittest.TestCase):
    def test_private_and_explicit_cache_reuse_and_repair_verified_bytes(self):
        payload = b'{"data":"same immutable bytes"}'
        ref = {'uri': 'sample.json', 'digest': 'sha256:' + hashlib.sha256(payload).hexdigest(),
               'size_bytes': len(payload), 'media_type': 'application/json'}
        dataset = {'id': 'example', 'revision': 'fixed', 'split': 'test', 'subset': ''}
        manifest = {'dataset': dataset, 'execution_index': ref, 'files': [], 'schemas': [], 'artifacts': []}
        with tempfile.TemporaryDirectory() as directory:
            for cache in (None, Path(directory) / 'cache'):
                with self.subTest(cache=cache):
                    hub = HubClient('http://127.0.0.1:1', cache=cache)
                    def download(query, destination):
                        Path(destination).write_bytes(payload)
                    with patch.object(hub, '_download', side_effect=download) as call:
                        with hub.cached_data_file(manifest, ref) as path:
                            self.assertEqual(path.read_bytes(), payload)
                        with hub.cached_data_file(manifest, ref) as path:
                            self.assertEqual(path.read_bytes(), payload)
                            path.write_bytes(b'corrupt')
                        self.assertEqual(call.call_count, 1)
                        with hub.cached_data_file(manifest, ref) as path:
                            self.assertEqual(path.read_bytes(), payload)
                        self.assertEqual(call.call_count, 2)
                        # Presence in the cache does not authorize another URI.
                        with self.assertRaisesRegex(ValueError, 'not declared'):
                            with hub.cached_data_file(manifest, {**ref, 'uri': 'undeclared'}):
                                pass

    def test_failed_download_never_publishes_partial_content(self):
        payload = b'complete'
        ref = {'uri': 'file', 'digest': 'sha256:' + hashlib.sha256(payload).hexdigest(),
               'size_bytes': len(payload), 'media_type': 'text/plain'}
        query = {'dataset': {'id': 'example', 'revision': 'fixed', 'split': 'test', 'subset': ''}, 'artifact': ref}
        with tempfile.TemporaryDirectory() as directory:
            hub = HubClient('http://127.0.0.1:1', cache=directory)
            def fail(query, destination):
                Path(destination).write_bytes(b'partial')
                raise ValueError('Hub file integrity mismatch')
            with patch.object(hub, '_download', side_effect=fail), self.assertRaisesRegex(ValueError, 'integrity'):
                with hub._cached_file(query):
                    pass
            self.assertFalse((Path(directory) / ref['digest'].split(':')[1]).exists())

    def test_https_trust_context_is_owned_by_one_client(self):
        with patch('uenv.sdk.tls.context') as context:
            hub = HubClient('https://example.invalid')
            self.assertEqual(context.call_count, 1)
            self.assertIs(hub._tls_context, context.return_value)
