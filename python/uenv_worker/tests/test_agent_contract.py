"""Agent lifecycle works through the SDK, without framework-private attributes."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uenv.sdk import AgentRunner, Observation, SchemaRegistry
from uenv.sdk.errors import RpcError
from uenv.sdk.tools import ToolDefinition
from uenv.worker.task_host import TaskHost

IDENTITY = {"id":"agents/test", "version":"1", "digest":"sha256:" + "1"*64}
CONFIG = {"schema_ref":"uenv://schemas/vnext/EmptyConfig", "data":{}}

class MinimalAgent(AgentRunner):
    async def run(self, context):
        return []

class AgentContractTests(unittest.TestCase):
    def host(self, agent, tools=(), **kwargs):
        host = TaskHost(SchemaRegistry.bundled(), kwargs.pop("python_definitions", {}), agent_types={IDENTITY["id"]:agent}, **kwargs)
        self.addCleanup(host.close)
        host.bind(SimpleNamespace())
        host.prepare_tools({"tools":list(tools)})
        return host

    def prepare(self, host, tools=()):
        return host.prepare_agent({"tools":list(tools), "agent":{"implementation":IDENTITY,"config":CONFIG},"model_id":"test"})

    def test_checkpoint_requires_every_component_and_no_live_tool_work(self):
        class SafeAgent(MinimalAgent):
            checkpoint_replay_safe = True
        host = self.host(SafeAgent)
        self.prepare(host)
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":False})
        host.environment_host = SimpleNamespace(environment=SimpleNamespace(checkpoint_replay_safe=True), close=lambda:None)
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":True})
        definition = ToolDefinition("Unsafe", {}, None)
        host.definitions = {"tool":definition}
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":False})
        from dataclasses import replace
        host.definitions["tool"] = replace(definition,checkpoint_replay_safe=True)
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":True})
        pending = SimpleNamespace(done=lambda:False)
        host.host._background_tasks = [pending]
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":False})
        host.host._background_tasks = []
        host.host._background_threads = [SimpleNamespace(is_alive=lambda:True)]
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":False})
        host.host._background_threads = []
        host.agent.checkpoint_replay_safe = False
        self.assertEqual(host.checkpoint_capability({}), {"replay_safe":False})

    def test_run_only_agent_inherits_optional_lifecycle(self):
        host=self.host(MinimalAgent)
        self.assertEqual(self.prepare(host), [])
        self.assertEqual(host.definitions,{})
        self.assertFalse(hasattr(host.agent,"integration"))
        host.close()
        host.close()

    def test_custom_framework_uses_public_hooks_and_closes_after_freeze(self):
        events=[]
        definition=ToolDefinition("Native", {"type":"object"}, lambda args, context:Observation([]))
        tool={"name":"native", "implementation":{**IDENTITY,"id":"agents/test/tools/native"},
              "native_agent":IDENTITY,"config":CONFIG,"execution_scope":"agent_state","required_capabilities":[]}
        class CustomAgent(MinimalAgent):
            def prepare(self, context, bindings, factories, python_definitions, workspace, model_id):
                events.append(("prepare",model_id))
                return {"native":definition}
            def close(self):
                events.append(("close",host.host.frozen))
        host=self.host(CustomAgent,[tool])
        self.prepare(host,[tool])
        self.assertIs(host.definitions["native"],definition)
        self.assertFalse(hasattr(host.agent,"integration"))
        host.close()
        host.close()
        self.assertEqual(events,[("prepare","test"),("close",True)])

    def test_partial_prepare_failure_is_closed(self):
        events=[]
        class FailedAgent(MinimalAgent):
            def prepare(self,*args):
                events.append("allocated")
                raise RuntimeError("setup failed")
            def close(self):
                events.append("closed")
        host=self.host(FailedAgent)
        with self.assertRaisesRegex(RuntimeError,"setup failed"):
            self.prepare(host)
        host.close()
        self.assertEqual(events,["allocated","closed"])
        self.assertFalse(host.host._prepared)

    def test_undeclared_native_definitions_are_rejected(self):
        class ExtraAgent(MinimalAgent):
            def prepare(self, *args):
                return {"unexpected":ToolDefinition("Extra", {}, None)}
        host=self.host(ExtraAgent)
        with self.assertRaisesRegex(RpcError,"NATIVE_TOOL_AGENT_MISMATCH"):
            self.prepare(host)

    def test_invalid_prepare_results_fail_before_tool_table_publication(self):
        for result in (None, [], "bad", {"native": object()}, {1: ToolDefinition("Bad", {}, None)}):
            with self.subTest(result=result):
                class InvalidAgent(MinimalAgent):
                    def prepare(self, *args):
                        return result
                host = self.host(InvalidAgent)
                with self.assertRaisesRegex(RpcError, "INVALID_AGENT_PREPARE_RESULT"):
                    self.prepare(host)
                self.assertFalse(host.host._prepared)

    def test_default_agent_does_not_gain_native_tool_support(self):
        native = {"name":"native", "implementation":{**IDENTITY,"id":"agents/test/tools/native"},
                  "native_agent":IDENTITY,"config":CONFIG,"execution_scope":"agent_state","required_capabilities":[]}
        host = self.host(MinimalAgent, [native])
        with self.assertRaisesRegex(RpcError, "NATIVE_TOOL_AGENT_MISMATCH"):
            self.prepare(host, [native])

    def test_native_result_cannot_override_python_selection(self):
        definition = ToolDefinition("Tool", {"type":"object"}, lambda a, c: Observation([]))
        python = {"name":"same", "implementation":{**IDENTITY,"id":"tools/python"},
                  "config":CONFIG,"execution_scope":"agent_state","required_capabilities":[]}
        native = {**python, "implementation":{**IDENTITY,"id":"agents/test/tools/native"}, "native_agent":IDENTITY}
        class ConflictingAgent(MinimalAgent):
            def prepare(self, *args):
                return {"same": definition}
        host = self.host(ConflictingAgent, [python, native], python_definitions={"tools/python":definition})
        with self.assertRaisesRegex(RpcError, "AGENT_TOOL_TABLE_MISMATCH"):
            self.prepare(host, [python, native])

    def test_close_attempts_every_stage_even_if_cleanup_fails(self):
        for failing in ("freeze", "agent", "mcp", "environment"):
            with self.subTest(failing=failing):
                events = []
                def cleanup(stage):
                    events.append(stage)
                    if stage == failing:
                        raise RuntimeError(stage)
                class Agent(MinimalAgent):
                    def close(self):
                        cleanup("agent")
                host = self.host(Agent)
                self.prepare(host)
                host.freeze_tools = lambda _: cleanup("freeze")
                host.mcp_server = SimpleNamespace(close=lambda: cleanup("mcp"))
                host.environment_host = SimpleNamespace(close=lambda: cleanup("environment"))
                with self.assertRaisesRegex(RuntimeError, failing):
                    host.close()
                self.assertEqual(events, ["freeze", "agent", "mcp", "environment"])
                self.assertFalse(host.loop_thread.is_alive())
                host.close()
                self.assertEqual(len(events), 4)

    def test_close_before_prepare_is_safe(self):
        host = self.host(MinimalAgent)
        host.close()
        self.assertIsNone(host.agent)
        self.assertFalse(host.loop_thread.is_alive())

    def test_context_capabilities_and_live_deadline_follow_execution_scope(self):
        observed = {}
        definition = ToolDefinition("Context", {"type":"object"}, lambda a, c: Observation([]))
        scopes = ("sandbox", "agent_state", "external_service")
        bindings = [{"name":scope, "implementation":{**IDENTITY,"id":scope},
                     "config":CONFIG,"execution_scope":scope,"required_capabilities":[]} for scope in scopes]
        session = SimpleNamespace(freeze_tools=lambda: None)
        environment = object()
        env = SimpleNamespace(environment=environment, session=session,
                              bind=lambda peer: {}, close=lambda: None)
        host = self.host(MinimalAgent, bindings, environment_host=env,
                         python_definitions={scope:definition for scope in scopes})
        self.prepare(host, bindings)
        for name, registered in host.host._tools.items():
            context = registered.context
            observed[name] = context
            self.assertEqual(hasattr(context, "workspace"), name == "sandbox")
            self.assertEqual(hasattr(context, "freeze"), name == "sandbox")
            self.assertIs(context.environment, environment if name == "sandbox" else None)
            self.assertIsNone(context.service_endpoint)
        self.assertIs(observed["sandbox"].workspace, session)
        host._tool_deadline = 10
        with patch("uenv.worker.task_host.time.monotonic", side_effect=[8, 9.5, 11]):
            self.assertEqual([observed["sandbox"].remaining_timeout_ms() for _ in range(3)], [2000, 500, 0])

    def test_custom_context_keeps_identity_and_absent_optional_attributes(self):
        definition = ToolDefinition("Custom", {"type":"object"}, lambda a, c: Observation([]))
        binding = {"name":"custom", "implementation":{**IDENTITY,"id":"tools/custom"},
                   "config":CONFIG,"execution_scope":"sandbox","required_capabilities":[]}
        context = SimpleNamespace(config={})
        host = self.host(MinimalAgent, [binding], contexts={"custom":context},
                         python_definitions={"tools/custom":definition})
        self.prepare(host, [binding])
        self.assertIs(host.host._tools["custom"].context, context)
        self.assertFalse(hasattr(context, "environment"))
        self.assertFalse(hasattr(context, "session"))
