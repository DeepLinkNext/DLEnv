"""Independent tools use the same decorator as dataset-owned tools."""

from uenv.sdk import Observation, UEnvModel
from uenv.sdk.tools import tool


@tool(checkpoint_replay_safe=True, execution_scope="sandbox", side_effect="read_only")
def add(left: int, right: int) -> Observation:
    """Add two integers."""
    return Observation(content=str(left + right))


class MultiplicationConfig(UEnvModel):
    """Package-specific configuration, separate from model-visible arguments."""
    scale: int = 1


@tool(checkpoint_replay_safe=True, execution_scope="sandbox", side_effect="read_only", config_model=MultiplicationConfig)
def multiply(left: int, right: int, *, context) -> Observation:
    """Multiply two integers and apply the configured scale."""
    return Observation(content=str(left * right * context.config['scale']))
