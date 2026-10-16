"""Regression cases for retained features on the unified path."""

from pathlib import Path
from uenv.sdk.package_loader import load_package
load_package(Path(__file__).resolve().parents[1] / "packages/datasets/swe_verified")

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace
from copy import deepcopy
from uenv.sdk import SchemaRegistry
from uenv.worker.openai_model_provider import OpenAIModelProvider
from uenv.bridge.evaluation import evaluate_prepared

ROOT = Path(__file__).resolve().parents[1]

class FeatureCompletionTests(unittest.TestCase):
    def test_reasoning_remains_separate_and_is_replayed_without_token_changes(self):
        plan = json.loads((ROOT/"tests/fixtures/contracts/episodes/gsm8k/execution_plan.json").read_text())
        command = {"model":plan["model"], "messages":[{"role":"assistant","content":[{"kind": "text", "text": "answer"}],
                    "reasoning_content":"previous reasoning"}], "generation_id":"generation-1",
                    "seed":1,"tools":[],"remaining_timeout_ms":1000}
        response = {"model":plan["model"]["model_id"],"choices":[{"finish_reason":"stop",
                    "message":{"content":"2","reasoning_content":"compute"}}],
                    "usage":{"completion_tokens":7}}
        with patch("uenv.worker.openai_model_provider.urlopen",return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result = OpenAIModelProvider({}).generate(command)
        SchemaRegistry.bundled().validate("GenerationEvent",result)
        self.assertEqual(result["response"],[{"kind": "text", "text": "2"}])
        self.assertEqual(result["reasoning_content"],"compute")
        self.assertEqual(result["output_token_count"],7)
        self.assertEqual(json.loads(send.call_args.args[0].data)["messages"][0]["reasoning_content"],"previous reasoning")
        with self.assertRaises(Exception):
            SchemaRegistry.bundled().validate("Message",{"role":"user","content":[],"reasoning_content":"x"})

    def test_provider_reasoning_alias_is_normalized_and_conflicts_rejected(self):
        plan = json.loads((ROOT/"tests/fixtures/contracts/episodes/gsm8k/execution_plan.json").read_text())
        command = {"model":plan["model"], "messages":[{"role":"user","content":[{"kind": "text", "text": "question"}]}],
                   "generation_id":"generation-1", "seed":1,"tools":[],"remaining_timeout_ms":1000}
        message = {"content":"2","reasoning":"compute"}
        response = {"model":plan["model"]["model_id"],"choices":[{"finish_reason":"stop","message":message}],
                    "usage":{"completion_tokens":7}}
        def invoke():
            with patch("uenv.worker.openai_model_provider.urlopen",return_value=io.BytesIO(json.dumps(response).encode())):
                return OpenAIModelProvider({}).generate(command)
        result = invoke()
        self.assertEqual(result["reasoning_content"], "compute")
        self.assertNotIn("reasoning", result)
        message["reasoning_content"] = "compute"
        self.assertEqual(invoke()["reasoning_content"], "compute")
        message["reasoning_content"] = "different"
        with self.assertRaisesRegex(Exception, "CONFLICTING_MODEL_REASONING"):
            invoke()

    def test_evaluation_large_finite_rewards_and_failures_are_not_hidden(self):
        request={"batch_id":"batch","run_spec":{"run_id":"run"},"episodes":[{"episode_id":str(i), "task":{"sample_id":str(i), "dataset":{}}} for i in range(3)]}
        values=[{"execution_status":"completed","score":{"status":"ok","reward":1e308}},
                {"execution_status":"completed","score":{"status":"ok","reward":1e308}},
                {"execution_status":"failed"}]
        client=SimpleNamespace(registry=SimpleNamespace(validate=lambda *args:None),
                               submit_prepared=lambda chunk:{"batch_id":chunk["batch_id"],"episode_ids":[e["episode_id"] for e in chunk["episodes"]]}, results=lambda *args,**kw:[
                                   {"sequence":i+1,"result":dict(value,episode_id=str(i),run_id="run",sample_id=str(i),dataset={})}
                                   for i,value in enumerate(values) if i+1>kw.get("after_sequence",0)])
        with tempfile.TemporaryDirectory() as directory:
            result=evaluate_prepared(client,request,output=Path(directory)/"results.jsonl")
        self.assertEqual(result["mean_reward"],1e308)
        self.assertEqual(result["exit_code"],1)
        self.assertEqual(result["execution_status_counts"],{"completed":2,"failed":1})

    def test_evaluation_chunks_reuse_client_and_do_not_invent_missing_rewards(self):
        request={"batch_id":"batch","run_spec":{"run_id":"run"},
                 "episodes":[{"episode_id":str(i),"sample_index":i,"task":{"sample_id":str(i),"dataset":{}}} for i in range(3)]}
        submitted=[]
        def results(run_id, after_sequence=0):
            for i,episode in enumerate(request["episodes"], 1):
                if i <= after_sequence:
                    continue
                value={"episode_id":episode["episode_id"],"run_id":run_id,**episode["task"],"execution_status":"completed"}
                if episode["episode_id"]=="0":
                    value["score"]={"status":"ok","reward":1.0}
                yield {"sequence":i,"result":value}
        client=SimpleNamespace(registry=SimpleNamespace(validate=lambda *args:None),
                               submit_prepared=lambda chunk:(submitted.append(deepcopy(chunk)) or {"batch_id":chunk["batch_id"],
                                   "episode_ids":[e["episode_id"] for e in chunk["episodes"]]}),results=results)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"results.jsonl"
            summary=evaluate_prepared(client,request,batch_size=2,output=path)
            self.assertEqual([len(c["episodes"]) for c in submitted],[2,1])
            self.assertEqual(len(path.read_text().splitlines()),3)
            self.assertEqual(summary["scored_episodes"],1)
            self.assertEqual(summary["mean_reward"],1.0)
            self.assertEqual(summary["exit_code"],0)
            with self.assertRaises(FileExistsError):
                evaluate_prepared(client,request,output=path)
            self.assertEqual(len(submitted),2)

    def test_requested_scoring_cannot_report_success_without_a_score(self):
        request = {"batch_id": "batch", "run_spec": {"run_id": "run", "scoring": {"enabled": True}},
                   "episodes": [{"episode_id": "one", "task":{"sample_id":"one","dataset":{}}}]}
        client = SimpleNamespace(registry=SimpleNamespace(validate=lambda *args: None),
            submit_prepared=lambda chunk: {"batch_id":chunk["batch_id"],"episode_ids":[e["episode_id"] for e in chunk["episodes"]]},
            results=lambda *args, **kwargs: [{"sequence":1,"result":{"episode_id":"one","run_id":"run","sample_id":"one","dataset":{},"execution_status": "completed"}}])
        with tempfile.TemporaryDirectory() as directory:
            summary = evaluate_prepared(client, request, output=Path(directory) / "results.jsonl")
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["scored_episodes"], 0)

class SwePreparationTests(unittest.TestCase):

    def test_preparation_conflict_does_not_upload_and_setup_can_accompany_scoring_plan(self):
        from swe_verified.dataset_adapter import prepare_row
        upload = Mock(return_value={})
        adapter = SimpleNamespace(store_text=upload)
        row = {"instance_id":"example__repo-1", "repo":"example/repo", "base_commit":"a"*40,
               "problem_statement":"repair", "test_patch":"hidden", "evaluation_plan":{"setup_argv":[], "test_argv":["tests"]},
               "setup_cmd":"prepare repository", "setup_argv":[],
               "FAIL_TO_PASS":["test"],"PASS_TO_PASS":[]}
        with self.assertRaisesRegex(ValueError, "CONFLICTING_SWE_PROVISION"):
            prepare_row(row, adapter)
        upload.assert_not_called()
        del row["setup_argv"]
        prepared = prepare_row(row, adapter)
        self.assertEqual(prepared["setup_argv"], [["bash","-lc","prepare repository"]])
        self.assertEqual(prepared["evaluation_plan"], row["evaluation_plan"])
        upload.assert_called_once_with("hidden")

    def test_raw_swe_uploads_materials_and_uses_package_django_rules(self):
        import hashlib
        from uenv.sdk.package_loader import load_package
        package = load_package(ROOT/"packages/datasets/swe_verified")
        uploads=[]
        def upload(path, *, media_type):
            data=Path(path).read_bytes()
            digest="sha256:"+hashlib.sha256(data).hexdigest()
            uploads.append(data)
            return {"uri":"uenv-file://"+digest,"digest":digest,
                    "media_type":media_type,"size_bytes":len(data)}
        adapter=package["adapter"]().bind_preparation(upload_file=upload)
        test_patch = "diff --git a/tests/auth_tests/tests.py b/tests/auth_tests/tests.py\n"
        result=adapter.normalize({"instance_id":"django__django-1","repo":"django/django","version":"3.2",
            "base_commit":"a"*40,"problem_statement":"repair","test_patch":test_patch,
            "FAIL_TO_PASS":["test_a (auth_tests.tests.TestCase)"],"PASS_TO_PASS":[]})
        self.assertEqual(uploads,[test_patch.encode()])
        self.assertNotIn("harness", result.private_data.evaluation_plan)
        # Django runs the patched app; grading still uses the exact official ID.
        self.assertEqual(result.private_data.evaluation_plan["test_argv"][-1], "auth_tests")
        self.assertNotIn("auth_tests.tests.TestCase.test_a", result.private_data.evaluation_plan["test_argv"])
        from swe_verified.scorer import grade_report
        self.assertEqual(result.private_data.fail_to_pass, ["auth_tests.tests.TestCase.test_a"])
        self.assertTrue(grade_report("test_a (auth_tests.tests.TestCase) ... ok",
            result.private_data.fail_to_pass, result.private_data.pass_to_pass, parser="django")["success"])
        self.assertEqual(result.input.workspace_path,"/workspace/repo")
        self.assertEqual(result.input.setup_argv,[])

if __name__=="__main__":
    unittest.main()
