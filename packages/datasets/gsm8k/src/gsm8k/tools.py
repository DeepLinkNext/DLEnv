"""GSM8K 的整数计算工具；不读取标准答案，也不改变评分逻辑。"""
from fractions import Fraction
from uenv.sdk import Observation
from uenv.sdk.tools import tool


@tool(execution_scope="sandbox", side_effect="read_only", checkpoint_replay_safe=True)
def add(left: int, right: int) -> Observation:
    """计算两个整数的和。"""
    return Observation(content=str(left + right))


@tool(execution_scope="sandbox", side_effect="read_only", checkpoint_replay_safe=True)
def subtract(left: int, right: int) -> Observation:
    """计算 left 减去 right。"""
    return Observation(content=str(left - right))


@tool(execution_scope="sandbox", side_effect="read_only", checkpoint_replay_safe=True)
def multiply(left: int, right: int) -> Observation:
    """计算两个整数的积。"""
    return Observation(content=str(left * right))


@tool(execution_scope="sandbox", side_effect="read_only", checkpoint_replay_safe=True)
def divide(left: int, right: int) -> Observation:
    """计算整数相除的精确结果；不能整除时返回约分后的分数。"""
    if right == 0:
        return Observation(content='Cannot divide by zero. Choose a nonzero right argument.')
    return Observation(content=str(Fraction(left, right)))
