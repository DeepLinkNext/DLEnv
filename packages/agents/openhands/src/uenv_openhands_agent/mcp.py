"""OpenHands MCP 接入：使用官方客户端，保留 UEnv 的参数和返回内容。"""

from copy import deepcopy

from jsonschema import Draft202012Validator
from uenv.sdk import AgentRuntimeError, Observation
from uenv.sdk.errors import RpcError


def connect_tools(owner, definitions):
    """发现本次 Python 工具；调用通过真实 MCP HTTP 回到 Worker 的 step。"""
    from openhands.sdk.mcp.definition import MCPToolAction, MCPToolObservation
    from openhands.sdk.mcp.tool import MCPToolDefinition
    import httpx
    from fastmcp.client.transports import StreamableHttpTransport
    from openhands.sdk.mcp.client import MCPClient
    from openhands.sdk.tool import ToolExecutor

    class SelectedMcpTool(MCPToolDefinition):
        @property
        def name(self):
            return self.mcp_tool.name

        def action_from_arguments(self, arguments):
            # 官方默认转换会丢弃 null、补入默认值；这里保留模型原始参数，
            # 使 MCP 请求能匹配 Worker 已记录的那一次调用。
            Draft202012Validator(self.mcp_tool.inputSchema).validate(arguments)
            return MCPToolAction(data=deepcopy(arguments))

    class Executor(ToolExecutor):
        def __init__(self, name):
            self.name = name

        async def call(self, action, call):
            result = await owner.mcp_client.call_tool_mcp(
                name=self.name, arguments=action.to_mcp_arguments()
            )
            value = result.structuredContent
            if result.isError:
                error = value.get("error") if isinstance(value, dict) else None
                raise AgentRuntimeError(error or {"code": "MCP_TOOL_FAILED"})
            if not isinstance(value, dict) or "content" not in value:
                raise RpcError("MCP_OBSERVATION_INVALID")
            observation = Observation(**value)
            final = owner.record_observation(call, observation)
            # 不使用 SDK 自动添加的“已执行工具”前缀；模型看到的内容必须
            # 与 Worker 记录的 Observation 一致，包括图片和终止标记。
            return MCPToolObservation(
                tool_name=self.name,
                # No further model turn consumes a final result. Preserve the
                # ArtifactRef in the recorded answer, without rendering its bytes.
                content=[] if final else owner.content.to_native(observation.content),
                is_error=False,
            )

        def __call__(self, action, conversation=None):
            try:
                call = owner.claim(self.name, action.to_mcp_arguments())
                # Worker 是执行超时的唯一来源；这里不增加工具重试或预算。
                return owner.mcp_client.call_async_from_sync(
                    self.call, action=action, call=call, timeout=None
                )
            except (RpcError, AgentRuntimeError) as error:
                owner.failure = error
                raise
            except Exception as error:
                owner.failure = RpcError("MCP_TRANSPORT_FAILED")
                raise owner.failure from error

    if not definitions:
        return {}

    def http_client(**kwargs):
        # MCP 默认 HTTP 读取超时是 300 秒；关闭该隐藏限制，让 Worker
        # 按本次调用的实际预算中断。回环连接不使用宿主的 HTTP 代理。
        kwargs.update(timeout=httpx.Timeout(30.0, read=None), trust_env=False)
        return httpx.AsyncClient(**kwargs)

    connection = owner.context.mcp_config["mcpServers"]["uenv"]
    owner.mcp_client = MCPClient(
        StreamableHttpTransport(**connection, httpx_client_factory=http_client)
    )

    async def discover():
        await owner.mcp_client.connect()
        return await owner.mcp_client.list_tools()

    try:
        discovered = {
            item.name: item
            for item in owner.mcp_client.call_async_from_sync(discover, timeout=30)
        }
        if set(discovered) != set(definitions):
            raise RpcError("AGENT_TOOL_TABLE_MISMATCH")
        selected = {}
        for name, item in discovered.items():
            if item.inputSchema != definitions[name].input_schema:
                raise RpcError("AGENT_TOOL_SCHEMA_MISMATCH")
            tool = SelectedMcpTool.create(item, owner.mcp_client)[0]
            selected[name] = tool.set_executor(Executor(name))
        return selected
    except BaseException:
        owner.mcp_client.sync_close()
        raise
