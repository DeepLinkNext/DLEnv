"""Independent tools use the same decorator as dataset-owned tools."""
from uenv.sdk.tools import tool


@tool(execution_scope="sandbox", side_effect="read_only")
def add(left: int, right: int) -> int:
    """Add two integers."""
    return left + right


from uenv.sdk import UEnvModel


class MultiplicationConfig(UEnvModel):
    """Package-specific configuration, separate from model-visible arguments."""
    scale: int = 1


@tool(execution_scope="sandbox", side_effect="read_only", config_model=MultiplicationConfig)
def multiply(left: int, right: int, *, context) -> int:
    """Multiply two integers and apply the configured scale."""
    return left * right * context.config["scale"]
