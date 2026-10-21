"""Execution-plan model binding and credential-bearing HTTP boundaries."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from uenv.sdk import SchemaRegistry
from uenv.worker.model_host import ModelHost
from uenv.worker.openai_model_provider import open_model_request
from uenv.worker.rpc import RpcError


ROOT = Path(__file__).resolve().parents[3]


class ModelAccessTests(unittest.TestCase):
    def setUp(self):
        self.model = json.loads((ROOT / "tests/fixtures/contracts/episodes/gsm8k/run_spec.json").read_text())["model"]

    def test_model_host_pins_target_credential_and_parameters_but_allows_budget_clipping(self):
        host = ModelHost(SchemaRegistry.bundled(), {}, authorized_model=self.model)
        host.provider.generate = Mock(return_value={"generated": True})
        command = {"model":deepcopy(self.model), "messages":[], "tools":[]}
        command["model"]["generation"]["max_output_tokens"] = 1
        self.assertEqual(host.generate(command), {"generated": True})
        host.provider.generate.reset_mock()
        for field, replacement in (("endpoint", "https://other.example/v1"),
                                   ("credential_ref", "other-reference"), ("model_id", "other-model"),
                                   ("tokenization", {"provider":"vllm","endpoint":"https://other.example/tokenize"})):
            request = deepcopy(command);request["model"][field]=replacement
            with self.subTest(field=field), self.assertRaises(RpcError) as error:
                host.generate(request)
            self.assertEqual(error.exception.code,"MODEL_EXECUTION_PLAN_MISMATCH")
        for field,value in (("max_output_tokens", self.model["generation"]["max_output_tokens"]+1), ("temperature", 2)):
            request=deepcopy(command);request["model"]["generation"][field]=value
            with self.assertRaises(RpcError):
                host.generate(request)
        host.provider.generate.assert_not_called()

    def test_bootstrap_consumes_secret_environment_and_uses_pinned_model(self):
        from uenv.worker.bootstrap import create_model
        self.model["credential_ref"]="selected"
        with patch.dict(os.environ, {"UENV_BOOTSTRAP":json.dumps({"schemas":[],"model":self.model}),
                                    "UENV_MODEL_CREDENTIALS":json.dumps({"selected":"private-key"})}):
            host=create_model()
            self.assertNotIn("UENV_BOOTSTRAP",os.environ)
            self.assertNotIn("UENV_MODEL_CREDENTIALS",os.environ)
            self.assertEqual(host.provider.resolve_credential("selected"),"private-key")
            self.assertEqual(host.provider.resolve_credential("other"),"")
            self.assertEqual(host.authorized_model,self.model)

    def test_authenticated_posts_never_follow_redirects_or_ambient_proxies(self):
        requests=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length",0)))
                self.send_response(int(self.path.strip("/")))
                self.send_header("Location","/credential-sink")
                self.send_header("Content-Length","0")
                self.end_headers()
            def log_message(self,*args):
                pass
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with patch.dict(os.environ,{"http_proxy":"http://127.0.0.1:1","no_proxy":""}):
                for status in (301,302,303,307,308):
                    request=Request(f"http://127.0.0.1:{server.server_port}/{status}",data=b"{}",headers={"Authorization":"Bearer private-key"})
                    with self.assertRaises(HTTPError) as error:
                        open_model_request(request,timeout=2,context=ssl.create_default_context())
                    self.assertEqual(error.exception.code,status)
                    error.exception.close()
            self.assertEqual(requests,["/301","/302","/303","/307","/308"])
        finally:
            server.shutdown();thread.join();server.server_close()
