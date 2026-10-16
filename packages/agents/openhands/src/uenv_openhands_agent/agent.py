"""OpenHands SDK 1.15 integration: real Conversation and original executors.

Agent._initialize, alias validation and step event ordering are version-pinned
and covered by real-session tests. The original loop remains in use.
Defaults, extra LLMs and parallel execution are disabled.
The Worker retains the sole generation/tool budget and event writer.
"""

# 阅读说明：这是 OpenHands 与 UEnv 的接入文件，不负责实现数据集业务或评分规则。
# OpenHands 决定如何组织对话、继续生成和选择工具；Worker 统一管理调用准入、预算与轨迹。
# 模型服务仍由 Worker 的模型调用链访问，这里不加载模型权重，也不另开模型请求通道。
#
# 主要调用关系：
# Worker → OpenHandsAgent.prepare() → OpenHandsIntegration → 创建本次 Conversation。
# Worker → OpenHandsAgent.run() → Conversation 的交互循环：
#   生成：WorkerLLM.completion() → UEnv context.generate() → Worker 模型调用链。
#   官方工具：WorkerExecutor → claim() 核对调用 → step() → context.call_tool()。
#   Python 工具：mcp.py 官方 MCP 客户端 → Worker MCP 服务 → 同一个 context.call_tool()。
#   返回：官方工具结果保留给 OpenHands；统一 Observation 交给 Worker 记录。
# 工具在任务进程内执行；浏览器等配套容器的生命周期由 Worker/Backend 管理。

import asyncio
import json
import os
import threading
from copy import deepcopy
from importlib.metadata import version

from jsonschema import Draft202012Validator, ValidationError
from uenv.sdk import AgentRunner, AgentRuntimeError, Observation, model_json_schema
from .models import OpenHandsAgentConfig
from uenv.sdk.content import text_content
from uenv.sdk.errors import RpcError
from uenv.sdk.tools import ToolDefinition


# 用来主动结束交互循环，例如模型因长度限制停止输出；不把它伪装成一次工具返回。
class InteractionStopped(BaseException):
    """Internal loop exit; not a fabricated tool result or final answer."""


def _context_kwargs(system_prompt, current_datetime):
    """Preserve the SDK clock default unless the caller supplies a fixed value."""
    values = {"system_message_suffix": system_prompt}
    if current_datetime:
        values["current_datetime"] = current_datetime
    return values


# 管理一次 OpenHands 会话的接入状态。下方三个内部类共用本对象的工具表与调用记录。
# 不同任务各自创建此对象，不共享对话历史、浏览器会话或待执行调用。
class OpenHandsIntegration:
    def __init__(
        self,
        context,
        bindings,
        native_factories,
        python_definitions,
        workspace,
        model_id,
        system_prompt="",
        final_answer_tool="",
        context_condensation=False,
        current_datetime="",
    ):
        # Applied only when starting a task session, never while publishing
        # package metadata. tmux must not inherit the sandbox's /bin/false.
        # 未指定 SHELL 时，为官方终端工具提供 bash。
        os.environ.setdefault("SHELL", "/bin/bash")
        # WorkerAgent 会接入官方 _initialize 初始化方法，因此显式固定并检查 SDK 版本。
        if version("openhands-sdk") != "1.15.0":
            raise RpcError("OPENHANDS_VERSION_NOT_VALIDATED")
        from litellm import ModelResponse
        from openhands.sdk import LLM, Agent, Conversation

        # 这里的 AgentContext 是 OpenHands 的提示词配置对象；与参数 context 不同。
        # 参数 context 是 UEnv 提供的任务接口，用于生成、工具调用和访问授权文件。
        from openhands.sdk.context import AgentContext
        from openhands.sdk.llm import LLMResponse, Message, MessageToolCall, TextContent
        from openhands.sdk.llm.exceptions import LLMContextWindowExceedError
        from openhands.sdk.context.condenser import LLMSummarizingCondenser
        from openhands.sdk.llm.utils.metrics import MetricsSnapshot
        from openhands.sdk.tool import ToolExecutor as OpenHandsToolExecutor

        # bindings 是本次已解析的工具选择：包含名称、实现和配置，不在这里增添默认工具。
        # native_factories 提供官方工具工厂；python_definitions 提供用户的 UEnv Python 工具。
        self.context, self.bindings = context, {b["name"]: b for b in bindings}
        if final_answer_tool and final_answer_tool not in self.bindings:
            raise RpcError("FINAL_ANSWER_TOOL_NOT_SELECTED")
        self.final_answer_tool = final_answer_tool
        self.native_factories = native_factories
        # pending 只保存当前模型生成后尚未领取的调用；执行时领取一次，防止重复或额外调用。
        # all_calls 保存本会话调用历史，用于把 OpenHands 消息还原为 UEnv 的完整调用记录。
        self.pending = {}
        self.all_calls = {}
        self.tool_observations = {}
        self.native_definitions = {}
        self.mcp_client = None
        self._closed_native = set()
        self._native_executors = {}
        self._closed = False
        self.conversation = None
        # 用户可给工具起名称，这两个映射负责在 UEnv 名称与官方工具名称之间转换。
        self.native_to_name = {}
        self.name_to_native = {}
        self.lock = threading.Lock()
        self.final_answer = []
        self.stopped = False
        self.failure = None
        self._context_loop = None
        from .content import ContentConverter

        # 文本和图片转换集中在 content.py；图片沿用 UEnv 文件引用与授权读取机制。
        self.content = ContentConverter(context)
        # 仅在本会话内复用执行器，例如多个浏览器工具共用一个浏览器连接。
        self.shared_executors = {}
        owner = self

        # 对 OpenHands 表现为模型对象，实际生成请求全部交回 UEnv。
        class WorkerLLM(LLM):
            def completion(self, messages, tools=None, **kwargs):
                if owner.failure:
                    raise owner.failure
                if owner.stopped:
                    raise InteractionStopped()
                # 确认框架看到的工具表与本次授权表一致，避免框架自动增加其他工具。
                actual_names = {t.name for t in tools or []}
                if tools is not None and actual_names != set(owner.native_to_name):
                    raise RpcError("AGENT_TOOL_TABLE_MISMATCH")
                # 把官方消息对象转换成统一消息，保留工具调用身份、推理内容及图片引用。
                wire = []
                for message in messages:
                    recorded = owner.tool_observations.get(message.tool_call_id)
                    parts = (
                        deepcopy(recorded.content)
                        if recorded is not None
                        else owner.content.from_native(message.content)
                    )
                    value = {"role": message.role, "content": parts}
                    if message.tool_call_id:
                        value["tool_call_id"] = message.tool_call_id
                    if message.tool_calls:
                        value["tool_calls"] = [
                            deepcopy(owner.all_calls[call.id])
                            for call in message.tool_calls
                        ]
                    if message.reasoning_content is not None:
                        value["reasoning_content"] = message.reasoning_content
                    wire.append(value)
                try:
                    # 唯一生成入口：Worker 在这条链路上检查预算、调用模型并记录生成事件。
                    request = (owner.context.generate(wire, enable_tools=False)
                               if tools is None else owner.context.generate(wire))
                    generation = owner.wait_context(request)
                except (RpcError, AgentRuntimeError) as error:
                    if error.code == "MODEL_CONTEXT_WINDOW_EXCEEDED_UNSTARTED":
                        # Only the trusted, typed refusal may enter SDK recovery.
                        # Arbitrary HTTP errors remain sticky and do not release usage.
                        raise LLMContextWindowExceedError() from error
                    owner.failure = error
                    raise
                # 保存本次生成的回答内容；若之后执行 finish，其显式提交内容会覆盖这里。
                if tools is not None:
                    owner.final_answer = generation["response"]
                calls = generation.get("tool_calls", [])
                # Reject before dispatch: a final result must not discard later actions.
                if owner.final_answer_tool and any(
                    call["name"] == owner.final_answer_tool for call in calls[:-1]
                ):
                    owner.failure = RpcError("FINAL_ANSWER_TOOL_MUST_BE_LAST")
                    raise owner.failure
                with owner.lock:
                    if tools is not None:
                        owner.pending = {c["tool_call_id"]: deepcopy(c) for c in calls
                                         if "implementation" in c}
                        owner.all_calls.update(
                            {c["tool_call_id"]: deepcopy(c) for c in calls}
                        )
                # 将 Worker 返回的结构化调用交给官方循环；不从文本中再解析一套工具调用。
                native_calls = [
                    MessageToolCall(
                        id=c["tool_call_id"],
                        name=owner.name_to_native.get(c["name"], c["name"]),
                        arguments=json.dumps(c["arguments"]),
                        origin="completion",
                    )
                    for c in calls
                ]
                if generation["finish_reason"] == "length":
                    raise InteractionStopped()
                message = Message(
                    role="assistant",
                    content=[TextContent(text=text_content(generation["response"]))],
                    tool_calls=native_calls or None,
                    reasoning_content=generation.get("reasoning_content"),
                )
                # 构造 SDK 所需的返回对象，让官方循环继续运行；这不是第二次模型调用。
                # 此处填写 SDK 需要的用量字段，不替代 Worker 已记录的统一用量和预算。
                raw = ModelResponse(
                    id=generation["generation_id"],
                    model=generation["model_id"],
                    choices=[
                        {
                            "finish_reason": generation["finish_reason"],
                            "message": {
                                "role": "assistant",
                                "content": text_content(generation["response"]),
                                "reasoning_content": generation.get(
                                    "reasoning_content"
                                ),
                                "tool_calls": [c.to_chat_dict() for c in native_calls]
                                or None,
                            },
                        }
                    ],
                    usage={
                        "completion_tokens": generation["output_token_count"],
                        "prompt_tokens": generation.get("input_token_count", 0),
                        "total_tokens": generation.get("input_token_count", 0)
                        + generation["output_token_count"],
                    },
                )
                return LLMResponse(
                    message=message,
                    raw_response=raw,
                    metrics=MetricsSnapshot(model_name=generation["model_id"]),
                )

            # 当前只接入上面的 completion 路径；明确拒绝尚未接通的另一种 SDK 模型入口。
            def responses(self, *args, **kwargs):
                raise RpcError("OPENHANDS_RESPONSES_API_NOT_SUPPORTED")

        # 官方工具保留原执行器，在统一 step 准入后运行；Python 工具由 MCP 接入。
        class WorkerExecutor(OpenHandsToolExecutor):
            def __init__(self, name, original):
                self.name, self.original = name, original

            def __call__(self, action, conversation=None):
                # 只接受当前模型实际生成过的名称与参数，不能由框架自行构造额外调用。
                call = owner.claim(self.name, action, native=True)
                native_result = None
                native_error = None

                # 这个回调仍在任务进程内执行。Worker 准入后才运行官方工具，
                # 结果转换为 Observation 供统一记录，同时保留原生对象供 OpenHands 继续使用。
                def execute(arguments, context):
                    nonlocal native_result, native_error
                    try:
                        native_result = self.original(action, conversation)
                    except ValueError as error:
                        from openhands.tools.terminal.definition import TerminalAction

                        # The pinned official terminal rejects this combination
                        # before reset/input. Other exceptions remain fatal.
                        if not (
                            self.original.name == "terminal"
                            and isinstance(action, TerminalAction)
                            and action.reset
                            and action.is_input
                            and str(error) == "Cannot use reset=True with is_input=True"
                        ):
                            raise
                        from openhands.sdk.event.llm_convertible import AgentErrorEvent

                        native_error = error
                        event = AgentErrorEvent(
                            error=f"Error executing tool '{self.name}': {error}",
                            tool_name=self.name,
                            tool_call_id=call["tool_call_id"],
                        )
                        # Record the official feedback before letting its Agent
                        # handle the original rejection; never fabricate a command result.
                        return Observation(owner.content.from_native(event.to_llm_message().content))
                    return owner.observation_from_native(native_result)

                owner.step(call, execute=execute)
                if native_error is not None:
                    raise native_error
                if native_result is None:
                    raise RpcError("NATIVE_TOOL_NOT_EXECUTED")
                # finish 是官方的结束工具，其 message 就是智能体显式提交的最终回答。
                if self.original.name == "finish" and self.name != owner.final_answer_tool:
                    owner.final_answer = [{"kind": "text", "text": action.message}]
                return native_result

            def close(self):
                if self.original is not None:
                    owner.close_native(self.name)

            # 部分官方执行器支持中断，部分没有；仅在提供该方法时调用。
            def interrupt(self):
                interrupt = getattr(
                    getattr(self.original, "executor", None), "interrupt", None
                )
                if interrupt:
                    interrupt()

        # 保留官方 Agent 的交互循环，只替换工具装配：加载已选项并包上 WorkerExecutor。
        class WorkerAgent(Agent):
            # 子类定义在 UEnv 包中，但基础提示词模板仍从官方 Agent 包读取。
            @property
            def prompt_dir(self):
                import inspect
                from pathlib import Path

                return str(Path(inspect.getfile(Agent)).parent / "prompts")

            def step(self, conversation, on_event, on_token=None):
                from openhands.sdk.event import ActionEvent, AgentErrorEvent

                # SDK 1.15 emits validation feedback between ActionEvents from
                # one response. Keep those calls contiguous so its serializer
                # retains the original assistant message and append-only history.
                # Validation and execution still belong to the original SDK loop.
                feedback = []

                def flush_feedback():
                    pending = feedback[:]
                    feedback.clear()
                    for event in pending:
                        on_event(event)

                def ordered_event(event):
                    if isinstance(event, AgentErrorEvent):
                        feedback.append(event)
                    else:
                        if not isinstance(event, ActionEvent):
                            flush_feedback()
                        on_event(event)

                try:
                    return super().step(conversation, ordered_event, on_token)
                finally:
                    # Also retain feedback when every proposed call is invalid.
                    flush_feedback()

            def _get_action_event(
                self, tool_call, conversation, llm_response_id, on_event,
                security_analyzer=None, thought=None, reasoning_content=None,
                thinking_blocks=None, responses_reasoning_item=None,
            ):
                call = owner.all_calls.get(tool_call.id)
                if (call is not None and "implementation" not in call
                        and tool_call.name in self.tools_map):
                    # A native name can collide with a user alias. It is still
                    # an unselected UEnv proposal, never an authorized executor.
                    # Use the pinned SDK's unknown-tool event types and preserve
                    # its call ID/history; do not rename the actual model output.
                    from openhands.sdk.event import ActionEvent, AgentErrorEvent

                    on_event(ActionEvent(
                        source="agent", thought=thought or [],
                        reasoning_content=reasoning_content,
                        thinking_blocks=thinking_blocks or [],
                        responses_reasoning_item=responses_reasoning_item,
                        tool_call=tool_call, tool_name=tool_call.name,
                        tool_call_id=tool_call.id, llm_response_id=llm_response_id,
                        action=None,
                    ))
                    on_event(AgentErrorEvent(
                        error=f"Tool '{call['name']}' not selected. Available: {list(owner.bindings)}",
                        tool_name=tool_call.name, tool_call_id=tool_call.id,
                    ))
                    return None
                # Normal unknown names and argument errors use the original
                # SDK validation/feedback. Valid tools keep the sole Worker step.
                return super()._get_action_event(
                    tool_call, conversation, llm_response_id, on_event,
                    security_analyzer=security_analyzer, thought=thought,
                    reasoning_content=reasoning_content,
                    thinking_blocks=thinking_blocks,
                    responses_reasoning_item=responses_reasoning_item,
                )

            # 在任务准备阶段创建真正的工具执行器；发布包时不会进入此方法。
            def _initialize(self, state):
                if self._initialized:
                    return
                super()._initialize(state)
                selected = {}
                for name, binding in owner.bindings.items():
                    if "native_agent" not in binding:
                        continue
                    factory = native_factories[binding["implementation"]["id"]]
                    # 浏览器等接入需要 Worker 注入的服务地址，使用 create_for_context；
                    # 普通官方工具沿用 create。两者随后都进入同一个 WorkerExecutor。
                    if hasattr(factory, "create_for_context"):
                        created = factory.create_for_context(
                            state,
                            context,
                            owner.shared_executors,
                            name,
                            binding["config"]["data"],
                        )
                    else:
                        created = factory.create(state, **binding["config"]["data"])
                    # Own every returned executor before validating export cardinality.
                    # Failed preparation must also release an unregistered native tool.
                    for original in created:
                        if original.executor is not None:
                            owner._native_executors[id(original.executor)] = original.executor
                    if len(created) != 1:
                        raise RpcError("NATIVE_TOOL_EXPORT_MUST_BE_SINGLE")
                    original = created[0]
                    if original.name in selected:
                        raise RpcError("DUPLICATE_NATIVE_TOOL_NAME")
                    owner.native_definitions[name] = original
                    selected[original.name] = original.set_executor(
                        WorkerExecutor(name, original)
                    )
                    owner.native_to_name[original.name] = name
                    owner.name_to_native[name] = original.name
                # 官方客户端从 Worker 自动创建的 MCP 服务发现 Python 工具。
                # 不再为每个 Python 工具构造另一套本地执行器。
                from .mcp import connect_tools

                for name, native in connect_tools(owner, python_definitions).items():
                    if name in selected:
                        raise RpcError("DUPLICATE_TOOL_NAME")
                    selected[name] = native
                    owner.native_to_name[name] = name
                    owner.name_to_native[name] = name
                if set(owner.name_to_native) != set(owner.bindings):
                    raise RpcError("AGENT_TOOL_TABLE_MISMATCH")
                self._tools = selected

        # Identity is derived from the sole plan.model; SDK prompt selection
        # must see the same model as the Worker transport.
        # 关闭框架默认工具、模型自动重试及会引入额外模型调用的功能，避免绕过 UEnv 配置。
        # 工具按顺序执行，保持共享工作区状态和统一调用记录的一致性。
        llm = WorkerLLM(model=model_id, num_retries=0)
        condenser = (
            LLMSummarizingCondenser(llm=llm, hard_context_reset_max_retries=1)
            if context_condensation else None
        )
        agent = WorkerAgent(
            llm=llm,
            tools=[],
            include_default_tools=[],
            # MCP 由上面的 connect_tools 装配并持有客户端，确保关闭时释放连接。
            mcp_config={},
            condenser=condenser,
            critic=None,
            tool_concurrency_limit=1,
            agent_context=AgentContext(**_context_kwargs(system_prompt, current_datetime)),
        )
        # 不另存一套框架轨迹；正式轨迹由 Worker 记录。
        # 将 SDK 自身轮数上限设得足够大，实际生成次数、时间和工具次数仍受 UEnv 限制。
        try:
            self.conversation = Conversation(
                agent=agent,
                workspace=workspace,
                visualizer=None,
                persistence_dir=None,
                stuck_detection=False,
                max_iteration_per_run=2**31 - 1,
            )
            self.conversation.agent._initialize(self.conversation.state)
        except BaseException:
            self.close()
            raise

    # 从当前待执行表领取匹配的调用。官方 Action 先按同一参数模型规范化后比较，
    # 因而默认参数等不会因为 JSON 与对象表示不同而误判；领取后立即从 pending 移除。
    def claim(self, name, arguments, native=False):
        with self.lock:
            for key, call in self.pending.items():
                if call["name"] != name:
                    continue
                expected = call["arguments"]
                if native:
                    expected = self.native_definitions[name].action_from_arguments(
                        # Official schema validators may consume discriminator
                        # keys in place. Admission must retain the original
                        # generated call, not that normalized comparison input.
                        deepcopy(expected)
                    )
                    matches = expected == arguments
                else:
                    matches = expected == arguments
                if matches:
                    return self.pending.pop(key)
        raise RpcError("TOOL_CALL_NOT_GENERATED")

    # 本文件的工具调用统一入口。execute 仅指定本地执行方式，预算与准入仍归 Worker。
    # 环境返回终止或截断标志后，停止后续生成；错误保存下来，便于还原原始原因。
    def step(self, call, *, execute=None):
        try:
            observation = self.wait_context(
                self.context.call_tool(call, execute=execute)
            )
            self.record_observation(call, observation)
            return observation
        except (RpcError, AgentRuntimeError) as error:
            self.failure = error
            raise

    def record_observation(self, call, observation):
        """Keep the admitted result intact for both native and MCP tool paths."""
        self.tool_observations[call["tool_call_id"]] = deepcopy(observation)
        self.stopped |= observation.terminated or observation.episode_truncated
        if self.final_answer_tool and call["name"] == self.final_answer_tool:
            self.final_answer = deepcopy(observation.content)
            self.stopped = True
            return True
        return False

    # OpenHands 的同步代码在一个线程内运行，UEnv 接口使用异步调用。
    # 此方法把操作提交回同一个任务事件循环并等待结果，避免为每次调用新建事件循环。
    # 这里只跨线程，不会新建 Agent 进程或另一条 Worker 执行链路。
    def wait_context(self, operation):
        # The synchronous framework runs in a thread; every async UEnv call
        # returns to the same task loop, including user tools with async state.
        if self._context_loop is None:
            operation.close()
            raise RpcError("AGENT_EVENT_LOOP_NOT_RUNNING")
        return asyncio.run_coroutine_threadsafe(operation, self._context_loop).result()

    # 记录 UEnv 当前事件循环，再在线程中运行同步的官方 Conversation，避免阻塞异步任务。
    async def run_async(self, observation):
        self._context_loop = asyncio.get_running_loop()
        try:
            return await asyncio.to_thread(self.run, observation)
        finally:
            self._context_loop = None

    # 只取官方工具提供给模型的内容，转换为系统统一的 Observation。
    def observation_from_native(self, native):
        return Observation(self.content.from_native(native.to_llm_content))

    # 向 UEnv ToolHost 提供本次原生工具的 schema 和关闭回调。
    # 真正执行时必须经过上面的原生回调，以保留官方返回对象；不能再调用一次官方工具。
    def tool_definitions(self):
        # Metadata only. The original native executor is invoked by the local
        # step callback and its native return object stays on that call's stack.
        def requires_native_call(*args):
            raise RpcError("NATIVE_TOOL_REQUIRES_FRAMEWORK_CALL")

        return {
            name: ToolDefinition(
                original.description,
                original.action_type.model_json_schema(),
                requires_native_call,
                shutdown=lambda name=name: self.close_native(name),
            )
            for name, original in self.native_definitions.items()
            if "native_agent" in self.bindings[name]
        }

    # 按执行器对象去重关闭：多个浏览器工具共享一个执行器，只能关闭一次。
    # 这里释放工具连接；任务容器与配套容器的最终回收仍由 Backend 执行。
    def close_native(self, name):
        executor = self.native_definitions[name].executor
        self._close_executor(executor)

    def _close_executor(self, executor):
        if id(executor) in self._closed_native:
            return
        # Mark before invoking external cleanup: even failure must not duplicate
        # side effects when tool freeze and Agent.close both reach this executor.
        self._closed_native.add(id(executor))
        if executor:
            interrupt = getattr(executor, "interrupt", None)
            try:
                if interrupt:
                    interrupt()
            finally:
                executor.close()

    # 初始 Observation 作为用户消息交给官方循环；任务已经终止时不再调用模型。
    def run(self, observation):
        if observation["terminated"] or observation["episode_truncated"]:
            return []
        from openhands.sdk.llm import Message

        self.conversation.send_message(
            Message(role="user", content=self.content.to_native(observation["content"]))
        )
        try:
            self.conversation.run()
            if self.failure:
                raise self.failure
        except InteractionStopped:
            pass
        except Exception:
            # OpenHands wraps executor/LLM exceptions in ConversationRunError.
            # Use the original Worker failure, not the framework's error text.
            if self.failure is None:
                raise
            # 这几种预算结束允许返回已经得到的回答；其他故障保留原始错误交给 Worker。
            if self.failure.code not in {
                "GENERATION_LIMIT",
                "OUTPUT_TOKEN_LIMIT",
                "TOOL_CALL_LIMIT",
                "FINALIZE_RESERVE_REACHED",
            }:
                raise self.failure
        return self.final_answer

    def close(self):
        if self._closed:
            return
        self._closed = True
        errors = []
        # A factory may have populated shared_executors before it failed. A
        # partially initialized Conversation may not own all returned tools yet.
        executors = [*self._native_executors.values(), *self.shared_executors.values()]
        callbacks = [lambda executor=executor: self._close_executor(executor)
                     for executor in executors]
        if self.conversation is not None:
            callbacks.append(self.conversation.close)
        if self.mcp_client is not None:
            callbacks.append(self.mcp_client.sync_close)
        for callback in callbacks:
            try:
                callback()
            except BaseException as error:
                errors.append(error)
        if errors:
            # Preserve the original error without logging framework data or credentials.
            if len(errors) > 1:
                errors[0].add_note(f"{len(errors) - 1} additional cleanup steps failed")
            raise errors[0]


# UEnv 对外识别的 AgentRunner 实现，也是 Worker 加载此 Agent 包时使用的入口类。
# prepare 负责装配本次会话，run 负责执行；框架专用细节封装在上面的 Integration 内。
class OpenHandsAgent(AgentRunner):
    """The same public AgentRunner interface as a user-defined agent."""

    def prepare(
        self,
        context,
        bindings,
        native_factories,
        python_definitions,
        workspace,
        model_id,
    ) -> dict[str, ToolDefinition]:
        # Package-owned config; model, tools and budgets remain in the resolved plan.
        schema = model_json_schema(OpenHandsAgentConfig)
        # Defaults are filled at submission; this boundary validates the complete result.
        # Optional context settings keep legacy complete configs valid; existing
        # fields retain their submission-time default filling and strict validation.
        schema["required"] = [name for name in schema["properties"]
                              if name not in {"context_condensation", "current_datetime"}]
        try:
            Draft202012Validator(schema).validate(self.config)
        except ValidationError as error:
            raise RpcError("OPENHANDS_CONFIG_NOT_SUPPORTED") from error
        self.integration = OpenHandsIntegration(
            context,
            bindings,
            native_factories,
            python_definitions,
            workspace,
            model_id,
            self.config["system_prompt"],
            self.config["final_answer_tool"],
            self.config.get("context_condensation", False),
            self.config.get("current_datetime", ""),
        )

        return self.integration.tool_definitions()

    def close(self):
        integration = getattr(self, "integration", None)
        if integration is not None:
            self.integration = None
            integration.close()

    async def run(self, context):
        from uenv.sdk import to_wire

        return await self.integration.run_async(to_wire(context.observation))


# 供 tools.py 在导入或发布时调用：将官方参数模型与工厂登记为 UEnv 工具声明。
# execute=None 表示现在不执行；真正的官方执行器将在任务准备阶段创建。
def export_native_tool(
    factory,
    action_type,
    description,
    *,
    execution_scope="sandbox",
    side_effect="non_idempotent",
):
    """Read official metadata without starting terminals/browsers at publication."""
    return ToolDefinition(
        description,
        action_type.model_json_schema(),
        execute=None,
        execution_scope=execution_scope,
        side_effect=side_effect,
        native_factory=factory,
    )
