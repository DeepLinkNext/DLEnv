from uenv.sdk import Observation, SandboxToolContext, ToolContext, UEnvModel
from uenv.sdk.tools import tool

@tool(side_effect="read_only")
def add(left: int, right: int) -> Observation:
    """计算两个整数之和。"""
    return Observation(content=str(left + right))

class GreetingConfig(UEnvModel):
    prefix: str = "你好，"


@tool(
    execution_scope="agent_state",
    side_effect="read_only",
    config_model=GreetingConfig,
)
def greet(name: str, *, context: ToolContext) -> Observation:
    """按固定问候语称呼指定对象。"""
    return Observation(content=context.config['prefix'] + name)

@tool(execution_scope="sandbox", side_effect="read_only")
def read_text(path: str, *, context: SandboxToolContext) -> Observation:
    """读取当前任务工作区中的 UTF-8 文本文件。"""
    content = context.workspace.read_file(path)
    return Observation(content=content.decode('utf-8'))
