"""CPU tests of native plugin injection/lifetime, without claiming GPU acceptance."""
import ast
import asyncio
from contextlib import nullcontext
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from omegaconf import OmegaConf
from uenv.bridge.client_settings import ClientSettings


def extract(test, relative, name, namespace, owner=None, source=None):
    root = os.environ.get("UENV_VERL_SOURCE")
    if not root:
        test.skipTest("Set UENV_VERL_SOURCE to pinned VeRL v0.9.0")
    path = Path(root)/relative
    tree = ast.parse(source if source is not None else path.read_text(encoding="utf-8"))
    scope = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner).body if owner else tree.body
    node = next(n for n in scope if getattr(n, "name", None) == name)
    node.decorator_list = []
    if isinstance(node, ast.ClassDef):
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                item.decorator_list = []
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    return namespace[name]


class NativeSourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_partial_resume_preserves_real_tokens_and_range(self):
        class Output:
            def __init__(self, token_ids, log_probs=None, num_preempted=0, stop_reason=None, extra_fields=None):
                self.token_ids,self.log_probs=token_ids,log_probs
                self.num_preempted,self.stop_reason=num_preempted,stop_reason
                self.extra_fields,self.routed_experts=extra_fields or {},None
        class Base:
            def __init__(self, **kwargs):
                self.config=NS(async_training=NS(partial_rollout=True));self.requests=[]
                self.segments=[Output([11],[-.1],stop_reason="aborted",extra_fields={"global_steps":4}),
                    Output([12],[-.2],stop_reason="completed",extra_fields={"global_steps":5})]
            async def generate(self, request_id, **kwargs):
                self.requests.append((list(kwargs["prompt_ids"]),dict(kwargs["sampling_params"])))
                return self.segments.pop(0)
        cls=extract(self,"verl/workers/rollout/llm_server.py",
            "FullyAsyncLLMServerClient",{"LLMServerClient":Base,"TokenOutput":Output,
            "normalize_token_ids":list,"asyncio":asyncio})
        manager=cls(config=NS())
        actual=await manager.generate("task",prompt_ids=[10],sampling_params={"max_tokens":10})
        self.assertEqual((actual.token_ids,actual.log_probs),([11,12],[-.1,-.2]))
        self.assertEqual(actual.extra_fields,{"global_steps":5,"min_global_steps":4,"max_global_steps":5})
        self.assertEqual(manager.requests[1],([10,11],{"max_tokens":9}))

    async def test_unmodified_native_worker_injects_its_sampler(self):
        injected={};result=object()
        class Plugin:
            async def run(self, sampling_params, **kwargs):
                self_test.assertEqual(kwargs["task"],"sample")
                return result
        self_test=self
        def instantiate(**kwargs):
            injected.update(kwargs);return Plugin()
        method=extract(self,"verl/experimental/agent_loop/agent_loop.py","_run_agent_loop",{
            "rollout_trace_attr":lambda **kw:nullcontext(),"_agent_loop_registry":{"uenv":{"_target_":"plugin"}},
            "hydra":NS(utils=NS(instantiate=instantiate)),"DictConfigWrap":lambda config:config,
            "ToolListWrap":list},owner="AgentLoopWorker")
        worker=NS(config=NS(data={}),llm_client=object(),tokenizer=object(),processor=None,dataset_cls=object,tools=[])
        worker._agent_loop_postprocess=AsyncMock(side_effect=lambda output,*args,**kw:output)
        actual=await method(worker,{},dict(step=0,sample_index=0,rollout_n=0,validate=False),agent_name="uenv",task="sample")
        self.assertIs(actual,result)
        self.assertIs(injected["server_manager"],worker.llm_client)

    def test_dispatch_fix_preserves_explicit_and_default_plugins(self):
        from importlib.resources import files
        spec=json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
        root=os.environ.get("UENV_VERL_SOURCE")
        if not root:self.skipTest("Pinned VeRL source required")
        relative="verl/experimental/fully_async_policy/detach_utils.py"
        source=(Path(root)/relative).read_text(encoding="utf-8")
        for old,new in spec["files"][relative]["replacements"]:source=source.replace(old,new)
        class Batch:
            def __init__(self,row):self.batch={};self.non_tensor_batch=dict(row)
            def __len__(self):return 1
            def repeat(self,**kwargs):return self
        method=extract(self,relative,"prepare_single_generation_data",{
            "DataProto":NS(from_single_dict=Batch),"np":NS(array=lambda value,**kw:value)},source=source)
        config=NS(actor_rollout_ref=NS(rollout=NS(n=2,agent=NS(default_agent_loop="uenv"))))
        for row,expected in [({"task":[1]},["uenv"]),({"task":[1],"agent_name":["custom"]},["custom"])]:
            self.assertEqual(method(row,config).non_tensor_batch["agent_name"],expected)

    def test_async_checkpoint_periodic_forced_expiry_disabled_and_deduplicated(self):
        from importlib.resources import files
        spec=json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
        root=os.environ.get("UENV_VERL_SOURCE")
        if not root:self.skipTest("Pinned VeRL source required")
        relative="verl/experimental/fully_async_policy/fully_async_trainer.py"
        source=(Path(root)/relative).read_text(encoding="utf-8")
        for old,new in spec["files"][relative]["replacements"]:source=source.replace(old,new)
        expiry=Mock(return_value=False)
        method=extract(self,relative,"_fit_save_checkpoint",{
            "should_save_ckpt_esi":expiry,"marked_timer":lambda *a,**kw:nullcontext()},
            owner="FullyAsyncTrainer",source=source)
        for version,freq,force,expiring,expected in [
            (1,2,False,False,0),(2,2,False,False,1),
            (3,2,True,False,1),(3,2,False,True,1),
            (3,0,True,True,0),(3,-1,True,True,0)]:
            with self.subTest(version=version,freq=freq,force=force,expiring=expiring):
                expiry.return_value=expiring
                trainer=NS(current_param_version=version,last_ckpt_version=0,local_trigger_step=1,timing_raw={},
                    max_steps_duration=1,config=NS(trainer=NS(save_freq=freq,esi_redundant_time=0)),
                    _save_checkpoint=Mock())
                method(trainer,force=force)
                method(trainer,force=force)
                self.assertEqual(trainer._save_checkpoint.call_count,expected)
                self.assertEqual(trainer.last_ckpt_version,version if expected else 0)


class PluginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        class Base:
            def __init__(self, trainer_config, server_manager, tokenizer, processor=None, **kwargs):
                self.config=trainer_config.config;self.server_manager=server_manager
                self.tokenizer,self.processor=tokenizer,processor
                self.rollout_config=self.config.actor_rollout_ref.rollout
                self.apply_chat_template_kwargs = {}
        fake=ModuleType("verl.experimental.agent_loop.agent_loop");fake.AgentLoopBase=Base
        name="uenv.bridge.integrations.verl.agent_loop"
        with patch.dict(sys.modules,{"verl.experimental.agent_loop.agent_loop":fake}):
            sys.modules.pop(name,None);self.module=importlib.import_module(name)
        self.addCleanup(sys.modules.pop,name,None)
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.authored={"schema_version":"vnext.3","purpose":"training","model":{"model_id":"model","source":"real","generation":{"max_output_tokens":8}},
            "training":{"require_token_trace":True},"scoring":{"enabled":True},"agent":{"implementation":{"id":"agents/plain"}},"tools":[],"limits":{"max_generations":1}}
        (root/"run.json").write_text(json.dumps(self.authored),encoding="utf-8")
        config=OmegaConf.create({"uenv":{"run_spec_path":str(root/"run.json"),"output_dir":str(root/"output"),
            "client_config":None,"listen_host":"127.0.0.1","advertise_host":"127.0.0.1","max_concurrent":1,"timeout":5},
            "actor_rollout_ref":{"model":{"path":"model"},"rollout":{"prompt_length":16,"response_length":8}}})
        self.manager=Mock()
        tokenizer=NS(is_fast=True,chat_template="t",special_tokens_map={},backend_tokenizer=NS(to_str=lambda:"v"))
        with patch.object(self.module,"load_client_settings",return_value=ClientSettings(server="http://localhost:1",hub="http://localhost:2")):
            self.agent=self.module.UEnvAgentLoop(trainer_config=NS(config=config),server_manager=self.manager,tokenizer=tokenizer)
        self.agent.preparation.resolve=AsyncMock(return_value=(self.authored,{},None))

    async def test_success_and_failure_close_per_episode_resources(self):
        for failure in [None,ValueError("episode failed"),asyncio.CancelledError()]:
            with self.subTest(failure=failure):
                gateway=NS(start=AsyncMock(return_value="http://127.0.0.1:1234/v1"),close=AsyncMock())
                client=Mock()
                batch=AsyncMock(return_value=["native-output"],side_effect=failure)
                with patch.object(self.module,"ModelGateway",return_value=gateway) as factory, patch.object(self.module,"load_client_settings",return_value=NS(server="http://localhost:1",hub="http://localhost:2")), patch.object(self.module,"UEnvClient",return_value=client), patch.object(self.module.VerlAdapter,"run_batch",batch):
                    if failure:
                        with self.assertRaises(type(failure)):
                            await self.agent.run({"temperature":1,"top_p":1,"logprobs":True},task={"dataset":{}},private_data={"answer":1})
                    else:
                        self.assertEqual(await self.agent.run({"temperature":1,"top_p":1,"logprobs":True},task={"dataset":{}},private_data={"answer":1}),"native-output")
                self.assertIs(factory.call_args.args[0].__self__.manager,self.manager)
                self.assertEqual(batch.call_args.args[2],[{"task":{"dataset":{}},"private_data":{"answer":1}}])
                self.assertEqual(batch.call_args.args[1]["model"]["endpoint"],"http://127.0.0.1:1234/v1")
                client.close.assert_called_once();gateway.close.assert_awaited_once()
