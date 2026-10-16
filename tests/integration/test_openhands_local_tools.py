"""Real OpenHands executors and a real Conversation; only the model is scripted.

This checks same-process execution. Linux sandbox and Rust admission are covered
separately by test_unified_services and the Worker pipeline tests.
"""
from uenv.sdk import Observation

import asyncio
from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages/agents/openhands/src"))


def official_tools_available():
    try:
        return importlib.util.find_spec("openhands.tools") is not None
    except ModuleNotFoundError:
        return False


@unittest.skipUnless(
    official_tools_available(), "Requires pinned official OpenHands tools"
)
class OpenHandsLocalTools(unittest.TestCase):
    def test_typed_context_refusal_enters_actual_official_condensation_then_resumes(self):
        from copy import deepcopy
        from uenv.sdk import SchemaRegistry
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        from openhands.sdk.event import CondensationRequest, Condensation
        identity={"id":"agents/openhands","version":"1.0.5","digest":"sha256:"+"1"*64}
        definition=native_tools.finish
        binding={"name":"finish","implementation":{**identity,"id":"agents/openhands/tools/finish"},
            "native_agent":identity,"execution_scope":definition.execution_scope,
            "required_capabilities":[],"config":{"schema_ref":"uenv://schemas/vnext/EmptyConfig","data":{}}}
        requests=[]
        class Peer:
            def request(self,method,value):
                requests.append((method,deepcopy(value)))
                assert method=="generate", "Text-only answer must not execute a tool"
                if len(requests)==1: raise RpcError("MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED")
                summary=isinstance(value,dict) and value.get("enable_tools") is False
                messages=value["messages"] if summary else value
                event={"generation_id":"recovered-"+str(len(requests)),"model_id":"test-model","source":"real",
                    "messages":messages,"response":[{"kind":"text","text":"summary" if summary else "done"}],
                    "output_token_count":3,"input_token_count":121,"tools_enabled":not summary,
                    "finish_reason":"stop","duration_ms":1}
                SchemaRegistry.bundled().validate("GenerationEvent",event)
                return event
        with tempfile.TemporaryDirectory() as directory:
            integration=OpenHandsIntegration(WorkerAgentContext(Peer(),SchemaRegistry.bundled(),[binding]),[binding],
                {binding["implementation"]["id"]:definition.native_factory},{},directory,"test-model",context_condensation=True)
            try:
                for i in range(6):integration.conversation.send_message("History " + str(i))
                answer=asyncio.run(integration.run_async({"content":[{"kind":"text","text":"Continue original task"}],
                    "terminated":False,"episode_truncated":False}))
                self.assertEqual(answer,[{"kind":"text","text":"done"}])
                self.assertEqual(len(requests),3)
                self.assertIsInstance(requests[0][1],list)
                self.assertIs(requests[1][1]["enable_tools"],False)
                self.assertIsInstance(requests[2][1],list)
                self.assertIsNone(integration.failure)
                self.assertEqual(integration.pending,{})
                self.assertEqual(integration.all_calls,{})
                self.assertTrue(any(isinstance(e,CondensationRequest) for e in integration.conversation.state.events))
                self.assertTrue(any(isinstance(e,Condensation) for e in integration.conversation.state.events))
            finally:integration.close()

    def test_generic_http400_remains_sticky_without_condensation(self):
        from uenv.sdk import SchemaRegistry
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        identity={"id":"agents/openhands","version":"1.0.5","digest":"sha256:"+"1"*64}
        definition=native_tools.finish
        binding={"name":"finish","implementation":{**identity,"id":"agents/openhands/tools/finish"},
            "native_agent":identity,"execution_scope":definition.execution_scope,
            "required_capabilities":[],"config":{"schema_ref":"uenv://schemas/vnext/EmptyConfig","data":{}}}
        requests=[]
        class Peer:
            def request(self,method,value):
                requests.append(method)
                raise RpcError("MODEL_HTTP_ERROR_400")
        with tempfile.TemporaryDirectory() as directory:
            integration=OpenHandsIntegration(WorkerAgentContext(Peer(),SchemaRegistry.bundled(),[binding]),[binding],
                {binding["implementation"]["id"]:definition.native_factory},{},directory,"test-model",context_condensation=True)
            try:
                with self.assertRaisesRegex(Exception,"MODEL_HTTP_ERROR_400"):
                    asyncio.run(integration.run_async({"content":[{"kind":"text","text":"Continue"}],
                        "terminated":False,"episode_truncated":False}))
                self.assertEqual(requests,["generate"])
                self.assertEqual(integration.failure.code,"MODEL_HTTP_ERROR_400")
            finally:integration.close()

    def test_actual_official_summary_uses_counted_generate_without_tools_or_answer_mutation(self):
        from copy import deepcopy
        from uenv.sdk import SchemaRegistry
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        from openhands.sdk.context.condenser import LLMSummarizingCondenser
        identity={"id":"agents/openhands","version":"1.0.5","digest":"sha256:"+"1"*64}
        definition=native_tools.finish
        binding={"name":"finish","implementation":{**identity,"id":"agents/openhands/tools/finish"},
                 "native_agent":identity,"execution_scope":definition.execution_scope,
                 "required_capabilities":[],"config":{"schema_ref":"uenv://schemas/vnext/EmptyConfig","data":{}}}
        requests=[]
        class Peer:
            def request(self,method,value):
                requests.append((method,deepcopy(value)))
                assert method=="generate" and value["enable_tools"] is False
                event={"generation_id":"summary-1","model_id":"test-model","source":"real",
                       "messages":value["messages"],"response":[{"kind":"text","text":"summary"}],
                       "output_token_count":3,"input_token_count":121,"tools_enabled":False,
                       "finish_reason":"stop","duration_ms":1}
                SchemaRegistry.bundled().validate("GenerationEvent",event)
                return event
        with tempfile.TemporaryDirectory() as directory:
            context=WorkerAgentContext(Peer(),SchemaRegistry.bundled(),[binding])
            integration=OpenHandsIntegration(context,[binding],
                {binding["implementation"]["id"]:definition.native_factory},{},directory,"test-model")
            original=[{"kind":"text","text":"original answer"}]
            integration.final_answer=deepcopy(original)
            integration.pending={"earlier":{"name":"finish"}}
            integration.all_calls={"earlier":{"name":"finish"}}
            async def summarize():
                integration._context_loop=asyncio.get_running_loop()
                try:
                    conversation=integration.conversation
                    conversation.send_message("One real conversation event, scripted model only")
                    events=list(conversation.state.events)
                    condenser=LLMSummarizingCondenser(llm=conversation.agent.llm)
                    return await asyncio.to_thread(condenser._generate_condensation,[events[-1]],summary_offset=0)
                finally: integration._context_loop=None
            try:
                result=asyncio.run(summarize())
                self.assertEqual(result.summary,"summary")
                self.assertEqual(len(requests),1)
                self.assertEqual(requests[0][0],"generate")
                self.assertEqual(integration.final_answer,original)
                self.assertEqual(integration.pending,{"earlier":{"name":"finish"}})
                self.assertEqual(integration.all_calls,{"earlier":{"name":"finish"}})
                with self.assertRaisesRegex(RpcError,"AGENT_TOOL_TABLE_MISMATCH"):
                    integration.conversation.agent.llm.completion([],tools=[])
                self.assertEqual(len(requests),1)
            finally: integration.close()

    def test_provider_measured_input_usage_reaches_actual_official_llm_response(self):
        from uenv.sdk import SchemaRegistry
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        from openhands.sdk.llm import Message, TextContent
        from copy import deepcopy

        generated, rpc = [], []
        identity = {"id": "agents/openhands", "version": "1.0.5", "digest": "sha256:"+"1"*64}
        definition = native_tools.finish
        binding = {"name": "finish", "implementation": {**identity,"id":identity["id"]+"/tools/finish"},
                   "native_agent":identity,"execution_scope":definition.execution_scope,
                   "required_capabilities":[],"config":{"schema_ref":"uenv://schemas/vnext/EmptyConfig","data":{}}}
        class Peer:
            def request(self, method, value):
                rpc.append(method)
                raise AssertionError("Text-only usage test must not execute a tool")
        class Context(WorkerAgentContext):
            measured = True
            async def generate(self, messages):
                generated.append(deepcopy(messages))
                event = {"generation_id":"usage-"+str(len(generated)),"model_id":"test-model",
                         "source":"real","messages":messages,"response":[{"kind":"text","text":"done"}],
                         "output_token_count":4,"finish_reason":"stop","duration_ms":1}
                if self.measured: event["input_token_count"] = 137
                SchemaRegistry.bundled().validate("GenerationEvent",event)
                return event
        with tempfile.TemporaryDirectory() as directory:
            context = Context(Peer(),SchemaRegistry.bundled(),[binding])
            integration = OpenHandsIntegration(context,[binding],
                {binding["implementation"]["id"]:definition.native_factory},{},directory,"test-model")
            async def complete():
                integration._context_loop = asyncio.get_running_loop()
                try:
                    return await asyncio.to_thread(integration.conversation.agent.llm.completion,
                        [Message(role="user",content=[TextContent(text="Measure prompt usage")])],
                        tools=list(integration.conversation.agent._tools.values()))
                finally: integration._context_loop = None
            try:
                response = asyncio.run(complete())
                self.assertEqual(response.raw_response.usage.prompt_tokens,137)
                self.assertEqual(response.raw_response.usage.completion_tokens,4)
                self.assertEqual(response.raw_response.usage.total_tokens,141)
                context.measured = False
                legacy = asyncio.run(complete())
                self.assertEqual(legacy.raw_response.usage.prompt_tokens,0)
                self.assertEqual(legacy.raw_response.usage.total_tokens,4)
                self.assertEqual(len(generated),2)
                self.assertEqual(rpc,[])
                self.assertEqual(integration.pending,{})
            finally: integration.close()

    def test_native_claim_retains_generated_discriminator_and_rejects_changed_action(self):
        from copy import deepcopy
        import threading
        from openhands.sdk.tool import ToolDefinition
        from openhands.tools.terminal.definition import TerminalAction
        from uenv.sdk.errors import RpcError
        from uenv_openhands_agent.agent import OpenHandsIntegration

        definition = SimpleNamespace(action_type=TerminalAction)
        definition.action_from_arguments = lambda value: ToolDefinition.action_from_arguments(definition, value)
        call = {"tool_call_id": "generated-call", "generation_id": "generation",
                "name": "terminal", "implementation": {"id": "agents/openhands/tools/terminal", "version": "1.0.1"},
                "arguments": {"kind": "TerminalAction", "command": "pwd"}}
        owner = OpenHandsIntegration.__new__(OpenHandsIntegration)
        owner.lock = threading.Lock()
        owner.pending = {call["tool_call_id"]: deepcopy(call)}
        owner.native_definitions = {"terminal": definition}
        changed = TerminalAction.model_validate({"kind": "TerminalAction", "command": "echo changed"})
        with self.assertRaisesRegex(RpcError, "TOOL_CALL_NOT_GENERATED"):
            owner.claim("terminal", changed, native=True)
        self.assertEqual(owner.pending[call["tool_call_id"]], call)
        action = TerminalAction.model_validate(deepcopy(call["arguments"]))
        self.assertEqual(owner.claim("terminal", action, native=True), call)
        self.assertEqual(owner.pending, {})
        with self.assertRaisesRegex(RpcError, "TOOL_CALL_NOT_GENERATED"):
            owner.claim("terminal", action, native=True)

    def test_terminal_rejection_is_recorded_and_model_can_correct_without_hiding_failures(self):
        from copy import deepcopy
        from uenv.sdk import SchemaRegistry, AgentRuntimeError
        from uenv.sdk.errors import RpcError
        from uenv.worker.tool_host import ToolHost
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        from openhands.tools.terminal.impl import TerminalExecutor

        for scenario in ("recover", "unexpected-value-error", "rpc-error"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                identity = {"id": "agents/openhands", "version": "1.0.4", "digest": "sha256:" + "1" * 64}
                selected = {name: getattr(native_tools, name) for name in ("terminal", "finish")}
                bindings = [{"name": name, "implementation": {**identity, "id": identity["id"] + "/tools/" + name},
                             "native_agent": identity, "execution_scope": definition.execution_scope,
                             "required_capabilities": [], "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}}}
                            for name, definition in selected.items()]
                calls, completions, generations, executed = [], [], [], []
                script = [("terminal", {"command": "", "reset": True, "is_input": True}),
                          ("terminal", {"command": "printf corrected > corrected.txt", "timeout": 5}),
                          ("finish", {"message": "done"})]
                if scenario != "recover":
                    script = [("terminal", {"command": "pwd"})]
                class Peer:
                    def request(self, method, value):
                        if method == "step.begin":
                            calls.append(deepcopy(value))
                            return {"call": deepcopy(value)}
                        assert method == "step.complete", method
                        completions.append(deepcopy(value))
                        return deepcopy(value)
                class Context(WorkerAgentContext):
                    async def generate(self, messages):
                        if generations and scenario == "recover":
                            if len(generations) == 1:
                                self_test.assertIn("Cannot use reset=True with is_input=True", str(messages[-1]["content"]))
                        index = len(generations)
                        generations.append(deepcopy(messages))
                        name, arguments = script[index]
                        binding = next(b for b in bindings if b["name"] == name)
                        call = {"tool_call_id": "call-" + str(index), "generation_id": "gen-" + str(index),
                                "name": name, "implementation": binding["implementation"],
                                "arguments": arguments, "timeout_ms": 10000}
                        return {"generation_id": call["generation_id"], "response": [], "tool_calls": [call],
                                "finish_reason": "tool_calls", "output_token_count": 1, "model_id": "test-model"}
                self_test = self
                host = ToolHost(SchemaRegistry.bundled())
                context = Context(Peer(), SchemaRegistry.bundled(), bindings, execute_tool=host.execute)
                integration = OpenHandsIntegration(context, bindings,
                    {b["implementation"]["id"]: selected[b["name"]].native_factory for b in bindings},
                    {}, directory, "test-model")
                definitions = integration.tool_definitions()
                host.prepare(bindings, {b["implementation"]["id"]: definitions[b["name"]] for b in bindings},
                             {b["name"]: SimpleNamespace(config={}, environment=None) for b in bindings}, identity)
                original = TerminalExecutor.__call__
                def execute(executor, action, conversation=None):
                    executed.append(action.model_dump())
                    if scenario == "unexpected-value-error":
                        raise ValueError("synthetic internal failure")
                    if scenario == "rpc-error":
                        raise RpcError("SYNTHETIC_INTERNAL_FAILURE")
                    return original(executor, action, conversation)
                try:
                    with patch.object(TerminalExecutor, "__call__", execute):
                        operation = integration.run_async({"content": [{"kind": "text", "text": "Use the requested tools."}],
                                                           "terminated": False, "episode_truncated": False})
                        if scenario == "recover":
                            self.assertEqual(asyncio.run(operation), [{"kind": "text", "text": "done"}])
                            self.assertEqual(Path(directory, "corrected.txt").read_text(), "corrected")
                            self.assertEqual(len(generations), 3)
                            self.assertEqual(len(calls), 3)
                            self.assertEqual(len(completions), 3)
                            self.assertIn("Cannot use reset=True with is_input=True", str(completions[0]["observation"]["content"]))
                            self.assertTrue(executed[0]["reset"] and executed[0]["is_input"])
                            self.assertEqual(calls[0]["arguments"], script[0][1])
                            self.assertEqual(integration.tool_observations["call-0"].content,
                                             completions[0]["observation"]["content"])
                            self.assertIsNone(context._tool_failure)
                        else:
                            with self.assertRaises(AgentRuntimeError):
                                asyncio.run(operation)
                            self.assertEqual(len(generations), 1)
                            self.assertEqual(len(calls), 1)
                            self.assertEqual(completions, [])
                            self.assertEqual(integration.final_answer, [])
                            self.assertIsNotNone(context._tool_failure)
                finally:
                    integration.close()
                    asyncio.run(host.freeze())

    def test_unknown_proposals_use_official_feedback_and_never_execute_native_aliases(self):
        from copy import deepcopy
        from uenv.sdk import SchemaRegistry
        from uenv.worker.tool_host import ToolHost
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools
        from openhands.tools.terminal.impl import TerminalExecutor

        for alias in ("terminal", "run_shell"):
            with self.subTest(alias=alias), tempfile.TemporaryDirectory() as directory:
                identity = {"id": "agents/openhands", "version": "1.0.5", "digest": "sha256:" + "1" * 64}
                selected = {alias: native_tools.terminal, "finish": native_tools.finish}
                bindings = [{"name": name, "implementation": {**identity, "id": identity["id"] + "/tools/" + ("terminal" if name == alias else name)},
                             "native_agent": identity, "execution_scope": definition.execution_scope,
                             "required_capabilities": [], "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}}}
                            for name, definition in selected.items()]
                unknown_name = "not_selected" if alias == "terminal" else "terminal"
                generations, admitted, completed, executed = [], [], [], []
                class Peer:
                    def request(self, method, value):
                        if method == "step.begin":
                            admitted.append(deepcopy(value))
                            assert "implementation" in value
                            assert value["name"] in selected
                            return {"call": deepcopy(value)}
                        assert method == "step.complete", method
                        completed.append(deepcopy(value))
                        return deepcopy(value)
                class Context(WorkerAgentContext):
                    async def generate(self, messages):
                        index = len(generations)
                        generations.append(deepcopy(messages))
                        call = {"tool_call_id": f"call-{index}", "generation_id": f"gen-{index}",
                                "name": unknown_name if index == 0 else alias if index == 1 else "finish",
                                "arguments": {"command": "printf denied > denied.txt"} if index == 0 else
                                             {"command": "printf corrected > corrected.txt", "timeout": 5} if index == 1 else {"message": "done"}}
                        if index:
                            b = next(b for b in bindings if b["name"] == call["name"])
                            call.update(implementation=b["implementation"], timeout_ms=10000)
                        event = {"generation_id": call["generation_id"], "model_id": "test-model", "source": "real", "messages": messages,
                                 "response": [], "tool_calls": [call], "finish_reason": "tool_calls", "duration_ms": 1,
                                 "output_token_count": 1, "output_token_ids": [42], "input_token_ids": [1,2],
                                 "output_logprobs": [-0.5], "loss_mask": [1], "parameter_version": 7}
                        SchemaRegistry.bundled().validate("GenerationEvent", event)
                        return event
                host = ToolHost(SchemaRegistry.bundled())
                context = Context(Peer(), SchemaRegistry.bundled(), bindings, execute_tool=host.execute)
                integration = OpenHandsIntegration(context, bindings,
                    {b["implementation"]["id"]: selected[b["name"]].native_factory for b in bindings},
                    {}, directory, "test-model")
                definitions = integration.tool_definitions()
                host.prepare(bindings, {b["implementation"]["id"]: definitions[b["name"]] for b in bindings},
                             {b["name"]: SimpleNamespace(config={}, environment=None) for b in bindings}, identity)
                original = TerminalExecutor.__call__
                def execute(executor, action, conversation=None):
                    executed.append(action.command)
                    return original(executor, action, conversation)
                try:
                    with patch.object(TerminalExecutor, "__call__", execute):
                        answer = asyncio.run(integration.run_async({"content": [{"kind":"text", "text":"Correct invalid tool choices."}],
                                                                   "terminated": False, "episode_truncated": False}))
                    self.assertEqual(answer, [{"kind":"text", "text":"done"}])
                    self.assertEqual(len(generations), 3)
                    self.assertEqual(len(admitted), 2)
                    self.assertEqual(len(completed), 2)
                    self.assertEqual(executed, ["printf corrected > corrected.txt"])
                    self.assertFalse(Path(directory, "denied.txt").exists())
                    self.assertEqual(Path(directory, "corrected.txt").read_text(), "corrected")
                    proposal = next(m for m in generations[1] if m.get("tool_calls"))["tool_calls"][0]
                    self.assertEqual(proposal, integration.all_calls["call-0"])
                    self.assertNotIn("implementation", proposal)
                    error = next(m for m in generations[1] if m.get("tool_call_id") == "call-0")
                    self.assertEqual(error["role"], "tool")
                    self.assertIn(unknown_name, str(error["content"]))
                    self.assertNotIn("call-0", integration.pending)
                    self.assertIsNone(integration.failure)
                    self.assertIsNone(context._tool_failure)
                finally:
                    integration.close()
                    asyncio.run(host.freeze())

    def test_mixed_invalid_calls_preserve_one_assistant_message(self):
        from copy import deepcopy
        from uenv.sdk import SchemaRegistry
        from uenv.worker.tool_host import ToolHost
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools

        for invalid_position in range(3):
            with self.subTest(invalid_position=invalid_position), tempfile.TemporaryDirectory() as directory:
                identity = {"id": "agents/openhands", "version": "1.0.8", "digest": "sha256:" + "1" * 64}
                selected = {"terminal": native_tools.terminal, "task_tracker": native_tools.task_tracker,
                            "finish": native_tools.finish}
                bindings = [{"name": name, "implementation": {**identity, "id": identity["id"] + "/tools/" + name},
                             "native_agent": identity, "execution_scope": definition.execution_scope,
                             "required_capabilities": [], "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}}}
                            for name, definition in selected.items()]
                generations, admitted, completed = [], [], []
                original_calls = []

                class Peer:
                    def request(self, method, value):
                        if method == "step.begin":
                            admitted.append(deepcopy(value))
                            return {"call": deepcopy(value)}
                        assert method == "step.complete", method
                        completed.append(deepcopy(value))
                        return deepcopy(value)

                class Context(WorkerAgentContext):
                    async def generate(self, messages):
                        index = len(generations)
                        generations.append(deepcopy(messages))
                        if index == 0:
                            proposals = [("terminal", {"command": "printf first > first.txt", "timeout": 5}),
                                         ("terminal", {"command": "printf second > second.txt", "timeout": 5})]
                            proposals.insert(invalid_position, ("task_tracker", {
                                "command": "plan", "task_list": '[{"title":"repair", "status":"in_progress", "todo"}]'}))
                        else:
                            assert index == 1, "Invalid call must not break the next generation"
                            proposals = [("finish", {"message": "done"})]
                        calls = []
                        for position, (name, arguments) in enumerate(proposals):
                            binding = next(b for b in bindings if b["name"] == name)
                            calls.append({"tool_call_id": f"call-{index}-{position}", "generation_id": f"gen-{index}",
                                          "name": name, "arguments": arguments, "implementation": binding["implementation"],
                                          "timeout_ms": 10000})
                        if index == 0:
                            original_calls.extend(deepcopy(calls))
                        event = {"generation_id": f"gen-{index}", "model_id": "test-model", "source": "real", "messages": messages,
                                 "response": [], "tool_calls": calls, "finish_reason": "tool_calls", "duration_ms": 1,
                                 "output_token_count": 1, "output_token_ids": [42], "input_token_ids": [1, 2],
                                 "output_logprobs": [-0.5], "loss_mask": [1], "parameter_version": 7}
                        SchemaRegistry.bundled().validate("GenerationEvent", event)
                        return event

                host = ToolHost(SchemaRegistry.bundled())
                context = Context(Peer(), SchemaRegistry.bundled(), bindings, execute_tool=host.execute)
                integration = OpenHandsIntegration(context, bindings,
                    {b["implementation"]["id"]: selected[b["name"]].native_factory for b in bindings},
                    {}, directory, "test-model")
                definitions = integration.tool_definitions()
                host.prepare(bindings, {b["implementation"]["id"]: definitions[b["name"]] for b in bindings},
                             {b["name"]: SimpleNamespace(config={}, environment=None) for b in bindings}, identity)
                try:
                    answer = asyncio.run(integration.run_async({"content": [{"kind": "text", "text": "Handle invalid planning arguments."}],
                                                               "terminated": False, "episode_truncated": False}))
                    self.assertEqual(answer, [{"kind": "text", "text": "done"}])
                    self.assertEqual(len(generations), 2)
                    assistant = [m for m in generations[1] if m.get("tool_calls")]
                    self.assertEqual(len(assistant), 1)
                    self.assertEqual(assistant[0]["tool_calls"], original_calls)
                    invalid_id = f"call-0-{invalid_position}"
                    feedback = [m for m in generations[1] if m.get("tool_call_id") == invalid_id]
                    self.assertEqual(len(feedback), 1)
                    self.assertEqual(feedback[0]["role"], "tool")
                    self.assertTrue(feedback[0]["content"])
                    self.assertEqual([c["name"] for c in admitted], ["terminal", "terminal", "finish"])
                    self.assertEqual(len(completed), 3)
                    self.assertEqual(Path(directory, "first.txt").read_text(), "first")
                    self.assertEqual(Path(directory, "second.txt").read_text(), "second")
                    self.assertIsNone(integration.failure)
                    self.assertIsNone(context._tool_failure)
                finally:
                    integration.close()
                    asyncio.run(host.freeze())

    def test_partial_initialization_closes_unregistered_native_executors(self):
        from uenv_openhands_agent.agent import OpenHandsAgent
        from uenv.sdk.errors import RpcError
        closed = []
        identity = {"id":"agents/openhands", "version":"1.0.1", "digest":"sha256:" + "1" * 64}
        binding = {"name":"bad", "implementation":{**identity,"id":"agents/openhands/tools/bad"},
                   "native_agent":identity, "config":{"data":{}}}
        class Factory:
            @staticmethod
            def create(state, **config):
                return [SimpleNamespace(executor=SimpleNamespace(close=lambda i=i: closed.append(i)))
                        for i in range(2)]
        agent = OpenHandsAgent({"system_prompt":"", "final_answer_tool":""})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RpcError, "NATIVE_TOOL_EXPORT_MUST_BE_SINGLE"):
                agent.prepare(SimpleNamespace(), [binding], {binding["implementation"]["id"]:Factory},
                              {}, directory, "test-model")
        agent.close()
        agent.close()
        self.assertCountEqual(closed, [0, 1])

    def test_native_and_python_tools_share_process_workspace_and_step(self):
        from uenv.sdk import SchemaRegistry, Observation, tool
        from uenv.worker.tool_host import ToolHost
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv_openhands_agent import tools as native_tools

        @tool
        def read_created_file(path: str, ignored: str | None = None) -> Observation:
            self.assertEqual(os.getpid(), parent_pid)
            self.assertIsNone(ignored)
            return Observation(content=Path(path).read_text())

        parent_pid = os.getpid()
        identity = {
            "id": "agents/openhands",
            "version": "1.0.0",
            "digest": "sha256:" + "1" * 64,
        }
        selected = {
            name: getattr(native_tools, name)
            for name in ("terminal", "file_editor", "task_tracker", "think", "finish")
        }
        selected["read_created_file"] = read_created_file
        bindings = []
        for name, definition in selected.items():
            binding = {
                "name": name,
                "implementation": {**identity, "id": identity["id"] + "/tools/" + name},
                "execution_scope": definition.execution_scope,
                "required_capabilities": [],
                "config": {
                    "schema_ref": "uenv://schemas/vnext/EmptyConfig",
                    "data": {},
                },
            }
            if definition.native_factory:
                binding["native_agent"] = identity
            bindings.append(binding)

        with tempfile.TemporaryDirectory() as directory:
            target = str(Path(directory) / "candidate.txt")
            script = [
                (
                    "file_editor",
                    {"command": "create", "path": target, "file_text": "before"},
                ),
                (
                    "file_editor",
                    {
                        "command": "str_replace",
                        "path": target,
                        "old_str": "before",
                        "new_str": "after",
                    },
                ),
                ("read_created_file", {"path": target, "ignored": None}),
                ("terminal", {"command": "pwd; cat candidate.txt", "timeout": 5}),
                ("think", {"thought": "The same task file is visible."}),
                ("task_tracker", {"command": "view"}),
                ("finish", {"message": "done"}),
            ]
            host = ToolHost(SchemaRegistry.bundled())
            returned = []

            from uenv.worker.agent_context import WorkerAgentContext
            from uenv.worker.interfaces.mcp_server import McpToolServer

            class Context(WorkerAgentContext):
                async def generate(self, messages):
                    index = len(returned)
                    if index == 3:
                        assert messages[-1]["content"] == [
                            {"kind": "text", "text": "after"}
                        ], messages[-1]
                    name, args = script[index]
                    b = next(b for b in bindings if b["name"] == name)
                    call = {
                        "tool_call_id": f"call-{index}",
                        "generation_id": f"gen-{index}",
                        "name": name,
                        "implementation": b["implementation"],
                        "arguments": args,
                        "timeout_ms": 10000,
                    }
                    self._mcp_pending = {call["tool_call_id"]: call}
                    return {
                        "generation_id": f"gen-{index}",
                        "response": [],
                        "tool_calls": [call],
                        "finish_reason": "tool_calls",
                        "output_token_count": 1,
                        "model_id": "test-model",
                    }

                async def call_tool(self, call, *, execute=None):
                    result = await host.execute(call, execute)
                    returned.append(result)
                    return Observation(**result["observation"])

            context = Context(None, SchemaRegistry.bundled(), bindings)
            mcp_calls = []

            async def call_mcp(name, arguments):
                mcp_calls.append((name, arguments))
                return await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(
                        context.call_mcp_tool(name, arguments),
                        integration._context_loop,
                    )
                )

            mcp_server = McpToolServer(
                {"read_created_file": read_created_file}, call_mcp
            )
            context._mcp_factory = lambda: mcp_server.client_config
            self.addCleanup(mcp_server.close)
            integration = OpenHandsIntegration(
                context,
                bindings,
                {
                    b["implementation"]["id"]: selected[b["name"]].native_factory
                    for b in bindings
                    if "native_agent" in b
                },
                {"read_created_file": read_created_file},
                directory,
                "test-model",
            )
            # Exercise the real framework guard, not a test-only SDK validator.
            from uenv.sdk.errors import RpcError

            actual_tools = list(integration.conversation.agent._tools.values())
            for altered in (
                [],
                actual_tools[:-1],
                [*actual_tools, SimpleNamespace(name="hidden_default")],
            ):
                with self.assertRaisesRegex(RpcError, "AGENT_TOOL_TABLE_MISMATCH"):
                    integration.conversation.agent.llm.completion([], tools=altered)
            definitions = {**selected, **integration.tool_definitions()}
            host.prepare(
                bindings,
                {b["implementation"]["id"]: definitions[b["name"]] for b in bindings},
                {
                    b["name"]: SimpleNamespace(config={}, environment=None)
                    for b in bindings
                },
                identity,
            )
            # Observe real executors from tests instead of adding counters to
            # production sessions. Also verify that the exact native result
            # object reaches the framework, rather than a reconstructed copy.
            native_results, framework_results = [], []

            def record_returns(method, results):
                def observed(executor, *args, **kwargs):
                    value = method(executor, *args, **kwargs)
                    results.append(value)
                    return value

                return observed

            spies = ExitStack()
            self.addCleanup(spies.close)
            for executor_type in {
                type(definition.executor)
                for definition in integration.native_definitions.values()
            }:
                spies.enter_context(
                    patch.object(
                        executor_type,
                        "__call__",
                        record_returns(executor_type.__call__, native_results),
                    )
                )
            wrapper_type = type(
                integration.conversation.agent._tools["finish"].executor
            )
            spies.enter_context(
                patch.object(
                    wrapper_type,
                    "__call__",
                    record_returns(wrapper_type.__call__, framework_results),
                )
            )
            try:
                result = asyncio.run(
                    integration.run_async(
                        {
                            "content": [
                                {"kind": "text", "text": "Execute each requested tool, then finish."}
                            ],
                            "terminated": False,
                            "episode_truncated": False,
                        }
                    )
                )
                self.assertEqual(result, [{"kind": "text", "text": "done"}])
                self.assertEqual(len(returned), len(script))
                self.assertEqual(
                    returned[2]["observation"]["content"], [{"kind": "text", "text": "after"}]
                )
                self.assertIn(
                    directory, returned[3]["observation"]["content"][0]["text"]
                )
                self.assertEqual(len(native_results), 6)
                self.assertEqual(len(framework_results), 6)
                for original, returned_to_framework in zip(
                    native_results, framework_results
                ):
                    self.assertIs(returned_to_framework, original)
                self.assertEqual(
                    mcp_calls,
                    [("read_created_file", {"path": target, "ignored": None})],
                )
            finally:
                integration.close()
                asyncio.run(host.freeze())

    def test_final_tool_must_be_selected_before_starting_conversation(self):
        from uenv_openhands_agent.agent import OpenHandsIntegration
        from uenv.sdk.errors import RpcError
        with self.assertRaisesRegex(RpcError, "FINAL_ANSWER_TOOL_NOT_SELECTED"):
            OpenHandsIntegration(None, [], {}, {}, "/tmp", "test-model", final_answer_tool="missing")

    def test_final_tool_artifact_and_error_boundaries_through_real_mcp(self):
        from uenv.sdk import SchemaRegistry, AgentRuntimeError, tool
        from uenv.sdk.errors import RpcError
        from uenv.worker.tool_host import ToolHost
        from uenv.worker.agent_context import WorkerAgentContext
        from uenv.worker.interfaces.mcp_server import McpToolServer
        from uenv_openhands_agent.agent import OpenHandsIntegration
        import hashlib

        raw = b"diff with trailing context\n \n"
        reference = {"uri": "uenv-file://sha256:" + hashlib.sha256(raw).hexdigest(), "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                     "size_bytes": len(raw), "media_type": "text/x-diff"}
        answer = [{"kind": "artifact", "artifact": reference}]
        for scenario in ("artifact", "not-last", "error"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                calls, generations = [], []
                @tool
                def submit_patch() -> Observation:
                    calls.append("submit_patch")
                    if scenario == "error":
                        raise ValueError("synthetic export failure")
                    return Observation(reference)
                @tool
                def later_action() -> Observation:
                    calls.append("later_action")
                    return Observation("later")
                selected = {"submit_patch": submit_patch, "later_action": later_action}
                identity = {"id": "agents/openhands", "version": "1.0.3", "digest": "sha256:" + "1" * 64}
                bindings = [{"name": name, "implementation": {**identity, "id": "tools/test/" + name},
                             "execution_scope": definition.execution_scope, "required_capabilities": [],
                             "config": {"schema_ref": "uenv://schemas/vnext/EmptyConfig", "data": {}}}
                            for name, definition in selected.items()]
                host = ToolHost(SchemaRegistry.bundled())
                class Context(WorkerAgentContext):
                    async def generate(self, messages):
                        assert not generations, "final result reached another model generation"
                        generations.append(messages)
                        names = ["submit_patch", "later_action"] if scenario == "not-last" else ["submit_patch"]
                        requested = [{"tool_call_id": name, "generation_id": "gen", "name": name,
                                      "implementation": next(b["implementation"] for b in bindings if b["name"] == name),
                                      "arguments": {}, "timeout_ms": 5000} for name in names]
                        self._mcp_pending = {c["tool_call_id"]: c for c in requested}
                        return {"generation_id": "gen", "response": [], "tool_calls": requested,
                                "finish_reason": "tool_calls", "output_token_count": 1, "model_id": "test-model"}
                    async def call_tool(self, call, *, execute=None):
                        result = await host.execute(call, execute)
                        if result["status"] == "error":
                            raise AgentRuntimeError(result["error"])
                        return Observation(**result["observation"])
                context = Context(None, SchemaRegistry.bundled(), bindings)
                async def call_mcp(name, arguments):
                    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                        context.call_mcp_tool(name, arguments), integration._context_loop))
                server = McpToolServer(selected, call_mcp)
                context._mcp_factory = lambda: server.client_config
                integration = None
                try:
                    integration = OpenHandsIntegration(context, bindings, {}, selected, directory,
                                                       "test-model", final_answer_tool="submit_patch")
                    host.prepare(bindings, {b["implementation"]["id"]: selected[b["name"]] for b in bindings},
                                 {b["name"]: SimpleNamespace(config={}, environment=None) for b in bindings}, identity)
                    operation = integration.run_async({"content": [{"kind": "text", "text": "Submit the artifact."}],
                                                       "terminated": False, "episode_truncated": False})
                    if scenario == "not-last":
                        with self.assertRaisesRegex(RpcError, "FINAL_ANSWER_TOOL_MUST_BE_LAST"):
                            asyncio.run(operation)
                        self.assertEqual(calls, [])
                    elif scenario == "error":
                        with self.assertRaises(AgentRuntimeError):
                            asyncio.run(operation)
                        self.assertEqual(integration.final_answer, [])
                    else:
                        self.assertEqual(asyncio.run(operation), answer)
                        recorded = integration.tool_observations["submit_patch"].content
                        self.assertEqual(recorded, answer)
                        self.assertIsNot(recorded, integration.final_answer)
                        self.assertEqual(calls, ["submit_patch"])
                    self.assertEqual(len(generations), 1)
                finally:
                    if integration is not None:
                        integration.close()
                    server.close()
                    asyncio.run(host.freeze())

    def test_publication_does_not_start_native_executors(self):
        from unittest.mock import patch
        from openhands.tools.terminal.definition import (
            TerminalTool,
            TerminalAction,
            TOOL_DESCRIPTION,
        )
        from uenv_openhands_agent.agent import export_native_tool

        with patch.object(
            TerminalTool,
            "create",
            side_effect=AssertionError("publication started terminal"),
        ):
            exported = export_native_tool(
                TerminalTool, TerminalAction, TOOL_DESCRIPTION
            )
        self.assertEqual(exported.input_schema, TerminalAction.model_json_schema())
        self.assertIs(exported.native_factory, TerminalTool)
