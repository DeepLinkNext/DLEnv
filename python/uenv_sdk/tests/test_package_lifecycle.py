import unittest
from jsonschema import ValidationError
from unittest.mock import patch
from uenv.sdk.hub import HubClient

class PackageLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.client = HubClient("http://localhost:1")
    def test_archive_validates_and_preserves_exact_identity(self):
        value = dict(id="datasets/x", version="1.0.2", reason="superseded")
        with patch.object(self.client, "_json", return_value=value) as call:
            self.assertEqual(self.client.archive_package("datasets/x", "1.0.2", reason="superseded"), value)
            call.assert_called_once_with("/packages/archive", value)
        with patch.object(self.client, "_json", return_value={**value,"version":"1.0.3"}):
            with self.assertRaises(ValueError): self.client.archive_package("datasets/x","1.0.2",reason="superseded")
        with patch.object(self.client, "_json") as call:
            with self.assertRaises(ValidationError): self.client.archive_package("datasets/x","1.0.2",reason="")
            call.assert_not_called()
    def test_catalog_pagination_and_no_implicit_version(self):
        value = {"packages":[{"id":"datasets/x","version_count":3}],"next_offset":1}
        with patch.object(self.client,"_json",return_value=value) as call:
            self.assertEqual(self.client.package_catalog(role="dataset",limit=1),value)
            call.assert_called_once_with("/packages/catalog",dict(role="dataset",search="",offset=0,limit=1))
        with patch.object(self.client,"_json",return_value={**value,"next_offset":2}):
            with self.assertRaises(ValueError): self.client.package_catalog(limit=1)
