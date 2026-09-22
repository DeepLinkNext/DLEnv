"""Clients honor explicit HTTP/HTTPS origins without weakening TLS validation."""
import ssl
import unittest
from unittest.mock import Mock, patch

from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient


class ServiceTransportTests(unittest.TestCase):
    def test_bridge_uses_selected_transport_for_remote_server(self):
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme), \
                 patch("uenv.bridge.client.grpc.insecure_channel") as plain, \
                 patch("uenv.bridge.client.grpc.secure_channel") as secure, \
                 patch("uenv.bridge.client.grpc_roots", return_value=b"trusted-ca"), \
                 patch("uenv.bridge.client.grpc.ssl_channel_credentials") as credentials:
                UEnvClient(f"{scheme}://server.internal:19100", registry=Mock())
                if scheme == "http":
                    plain.assert_called_once_with("server.internal:19100")
                    secure.assert_not_called()
                    credentials.assert_not_called()
                else:
                    plain.assert_not_called()
                    credentials.assert_called_once_with(root_certificates=b"trusted-ca")
                    secure.assert_called_once_with("server.internal:19100", credentials.return_value)

    def test_hub_preserves_verified_tls_and_never_falls_back_to_http(self):
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme), \
                 patch("uenv.sdk.hub.http.client.HTTPConnection") as plain, \
                 patch("uenv.sdk.hub.http.client.HTTPSConnection") as secure:
                factory = secure if scheme == "https" else plain
                factory.return_value.getresponse.return_value.status = 200
                hub = HubClient(f"{scheme}://hub.internal:19120")
                connection, response = hub._open("GET", "/packages")
                connection.close()
                self.assertEqual(factory.call_args.args, ("hub.internal", 19120))
                if scheme == "https":
                    context = factory.call_args.kwargs["context"]
                    self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                    self.assertTrue(context.check_hostname)
                    secure.return_value.request.side_effect = ssl.SSLCertVerificationError("untrusted")
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        hub._open("GET", "/packages")
                    plain.assert_not_called()
                else:
                    secure.assert_not_called()
                    self.assertNotIn("context", factory.call_args.kwargs)

    def test_both_clients_keep_origin_validation(self):
        for endpoint in ("ftp://host", "http://user:secret@host", "http://host/path", "http://host?query=1"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    UEnvClient(endpoint, registry=Mock())
                with self.assertRaises(ValueError):
                    HubClient(endpoint)
