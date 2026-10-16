"""Bounded transport retries preserve exact selections and error semantics."""
from copy import deepcopy
import json
import hashlib
import io
from pathlib import Path
import tempfile
from jsonschema.exceptions import ValidationError
import unittest
from unittest.mock import Mock, patch

from uenv.sdk.hub import HubClient, _SampleResponseTooLarge


class HubPagingTests(unittest.TestCase):
    def setUp(self):
        self.hub = HubClient("http://127.0.0.1")
        self.dataset = {"id": "test", "revision": "fixed", "split": "train", "subset": ""}
        self.rows = [{"task": {"dataset": self.dataset, "sample_id": str(i)}} for i in range(9)]

    def test_dataset_directory_rejects_mixed_identities_and_impossible_pages(self):
        package={"id":"datasets/test","version":"1.0.0","digest":"sha256:"+"a"*64}
        row={"id":"test","revision":"fixed","dataset_package":package,"publication_status":"complete",
             "expected_partitions":1,"partitions":[{"dataset":self.dataset,"sample_count":1}]}
        for page in ({"versions":[{**row,"id":"wrong"}]}, {"versions":[row,row]},
                     {"versions":[row],"next_offset":999}, {"versions":[{**row,"expected_partitions":2}]},
                     {"versions":[{**row,"publication_status":"legacy_unknown"}]}):
            with patch.object(self.hub,"_json",return_value=page), self.assertRaises(ValueError):
                self.hub.dataset_directory(id="test")
        with patch.object(self.hub,"_json",return_value={"versions":[row]}) as request:
            self.assertEqual(self.hub.dataset_directory(id="test"),{"versions":[row]})
            self.assertEqual(request.call_args.args[0],"/data/versions")

    def test_scoped_queries_require_acknowledgement_even_for_empty_scope(self):
        from uenv.sdk.schema_registry import canonical_bytes
        scope = {"versions": []}
        digest = "sha256:" + hashlib.sha256(canonical_bytes(scope)).hexdigest()
        for method, args, key in ((self.hub.dataset_directory, {}, "datasets"),
                (self.hub.dataset_directory, {"id":"test"}, "versions"),
                (self.hub.list_datasets, {}, "datasets"), (self.hub.package_catalog, {}, "packages"),
                (self.hub.list_packages, {}, "releases"),
                (self.hub.list_releases, {"kind":"data","id":"test"}, "releases")):
            for ack in ({}, {"scope_digest":"sha256:" + "0"*64}):
                with patch.object(self.hub, "_json", return_value={key:[], **ack}), self.assertRaisesRegex(ValueError, "HUB_SCOPE_NOT_SUPPORTED"):
                    method(**args, scope=scope)
            with patch.object(self.hub, "_json", return_value={key:[],"scope_digest":digest}) as request:
                method(**args, scope=scope)
                self.assertEqual(request.call_args.args[1]["scope"], scope)

    def fetch(self, **options):
        calls = []
        def request(path, query):
            calls.append(deepcopy(query))
            if "sample_ids" in query:
                rows = [self.rows[int(i)] for i in query["sample_ids"]]
            else:
                start = query.get("offset", 0)
                rows = self.rows[start:start + query["limit"]]
            # Uneven row sizes require multiple splits, including a singleton.
            if sum(4 if row["task"]["sample_id"] == "4" else 1 for row in rows) > 4:
                raise _SampleResponseTooLarge("SAMPLE_RESPONSE_TOO_LARGE")
            return rows
        with patch.object(self.hub, "data", return_value={}), patch.object(self.hub, "_register_data_schemas"), patch.object(self.hub, "_json", side_effect=request), patch("uenv.sdk.hub.validate_sample"):
            result = self.hub.samples(self.dataset, **options)
        return result, calls

    def test_explicit_order_and_uneven_pages(self):
        ids = ["8", "4", "1", "7", "0", "3", "5"]
        result, calls = self.fetch(sample_ids=ids, limit=len(ids))
        self.assertEqual([r["task"]["sample_id"] for r in result], ids)
        self.assertGreater(len(calls), 3)

    def test_offset_default_offset_and_short_tail(self):
        for offset in (None, 2):
            kwargs = {} if offset is None else {"offset": offset}
            result, calls = self.fetch(limit=12, **kwargs)
            self.assertEqual(result, self.rows[offset or 0:])
            self.assertGreater(len(calls), 1)

    def test_other_errors_and_single_oversize_sample_do_not_retry(self):
        for error in (ValueError("HUB_HTTP_403"), ValueError("HUB_HTTP_422"), TimeoutError(), _SampleResponseTooLarge("too large")):
            with self.subTest(error=error), patch.object(self.hub, "data", return_value={}), patch.object(self.hub, "_register_data_schemas"), patch.object(self.hub, "_json", side_effect=error) as request:
                ids = ["1"] if isinstance(error, _SampleResponseTooLarge) else ["1", "2"]
                with self.assertRaises(type(error)):
                    self.hub.samples(self.dataset, sample_ids=ids, limit=len(ids))
                self.assertEqual(request.call_count, 1)

    def test_http_boundary_only_recognizes_specific_bounded_error(self):
        for body, recognized in (({"error": {"message": "SAMPLE_RESPONSE_TOO_LARGE"}}, True),
                                 ({"error": {"message": "INVALID_SAMPLE"}}, False),
                                 ([], False), ({"error": "bad"}, False)):
            response = Mock(status=422)
            response.read.return_value = json.dumps(body).encode()
            connection = Mock()
            connection.getresponse.return_value = response
            with patch("http.client.HTTPConnection", return_value=connection):
                with self.assertRaises(ValueError) as raised:
                    self.hub._json("/data/samples", {})
                self.assertEqual(isinstance(raised.exception, _SampleResponseTooLarge), recognized)
            connection.close.assert_called_once()

    def test_wire_size_limit_uses_same_split_signal(self):
        connection, response = Mock(), Mock()
        response.read.return_value = b" " * (32 * 1024 * 1024 + 1)
        with patch.object(self.hub, "_open", return_value=(connection, response)):
            with self.assertRaises(_SampleResponseTooLarge):
                self.hub._json("/data/samples", {})
        connection.close.assert_called_once()

    def test_repeated_downloads_still_check_shape_and_file_integrity(self):
        content = b"hello"
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        query = {"dataset": self.dataset, "artifact": {
            "uri": "uenv-file://" + digest, "digest": digest,
            "size_bytes": len(content), "media_type": "text/plain",
        }}
        with tempfile.TemporaryDirectory() as tmp:
            for index, data in enumerate((content, b"wrong", content)):
                connection = Mock()
                with patch.object(self.hub, "_open", return_value=(connection, io.BytesIO(data))):
                    target = Path(tmp) / str(index)
                    if data == content:
                        self.hub._download(query, target)
                        self.assertEqual(target.read_bytes(), content)
                    else:
                        with self.assertRaisesRegex(ValueError, "integrity mismatch"):
                            self.hub._download(query, target)
                connection.close.assert_called_once()
            with patch.object(self.hub, "_open") as transport:
                with self.assertRaises(ValidationError):
                    self.hub._download({}, Path(tmp) / "invalid")
                transport.assert_not_called()

    def test_publication_wait_budget_does_not_change_read_timeouts(self):
        for publication_timeout in (None, 900):
            kwargs = {} if publication_timeout is None else {"publication_timeout": publication_timeout}
            hub = HubClient("http://127.0.0.1",  **kwargs)
            response = Mock(status=200)
            response.read.return_value = b"{}"
            connection = Mock()
            connection.getresponse.return_value = response
            with patch("http.client.HTTPConnection", return_value=connection) as transport, patch.object(hub._registry, "validate"):
                hub.publish_data_manifest({})
                self.assertEqual(transport.call_args.kwargs["timeout"], publication_timeout or 600)
                hub._json("/data/resolve", {})
                self.assertEqual(transport.call_args.kwargs["timeout"], 60)
        with self.assertRaises(ValueError):
            HubClient("http://127.0.0.1",  publication_timeout=0)


if __name__ == "__main__":
    unittest.main()
