"""Tool used by the real OpenHands/MCP service integration test."""
from uenv.sdk import UEnvModel, bind_schema, tool, Observation, structured_part

class Sum(UEnvModel):
    total: int

bind_schema(Sum, "uenv://integration/Sum")

@tool(execution_scope="agent_state")
def add(left: int, right: int) -> Observation:
    """Add two integers."""
    return Observation(content=[structured_part(Sum(total=left + right))])
