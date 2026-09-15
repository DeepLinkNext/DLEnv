# GSM8K 的评分规则：Worker 的 ScorerHost 调用 Gsm8kScorer.score，
# 本文件提取智能体提交的答案，与私有标准答案比较，并返回统一 ScoreResult。
# 调用顺序：score → read_reference_text → score_gsm8k → numeric_equivalent → _numeric。
# 这里只比较已经产生的回答，不调用模型，也不运行外部测试程序。

from decimal import Decimal, InvalidOperation
from fractions import Fraction
import re

from uenv.sdk import (
    ScoreInput,
    Scorer,
    ScoreResult,
    ScoringContext,
    binary_score,
    read_reference_text,
)


# 读取一个已打开的花括号中的内容，供 LaTeX 分数解析使用。
# 参数 text 从左花括号之后开始；返回“括号内文本”和“右花括号之后的剩余文本”。
# 使用 depth 计数可以正确处理分数中再次嵌套分数的情况。
def _take_braced(text):
    depth = 1
    for index, character in enumerate(text):
        depth += (character == "{") - (character == "}")
        if depth == 0:
            return text[:index], text[index + 1 :]
    # 没找到配对的右花括号，交给 _numeric 将这种格式错误判为无法解析。
    raise ValueError("Unbalanced braces")


# 尝试把一段完整答案解析为数值；无法识别时返回 None，不从任意推理文本中猜数字。
# 支持整数、小数、科学计数法、正确的千位分隔符、a/b 和 LaTeX 分数等格式。
def _numeric(text, depth=0):
    # 限制解析深度和数字文本长度，避免异常输入消耗过多计算资源。
    if depth > 32 or len(text) > 4096:
        return None
    try:
        text = text.strip()
        if text.startswith("$"):
            # 支持金额前缀或数学公式两端的 $，但不删除数字中间出现的 $。
            text = text[1:].strip()
            if text.endswith("$"):
                text = text[:-1].strip()
        match = re.match(r"([+-]?)\\(?:dfrac|tfrac|frac)\{", text)
        if match:
            # 先分别取出分子、分母，再递归解析；分数后若还有其他内容则不接受。
            numerator, rest = _take_braced(text[match.end() :])
            if not rest.startswith("{"):
                return None
            denominator, tail = _take_braced(rest[1:])
            if tail.strip():
                return None
            a, b = _numeric(numerator, depth + 1), _numeric(denominator, depth + 1)
            if a is None or b is None:
                return None
            value = (-1 if match[1] == "-" else 1) * a / b
        elif text.count("/") == 1:
            # 普通分数，例如 1/2；分子或分母无法解析时，整个答案都无法作数值比较。
            a, b = (_numeric(part, depth + 1) for part in text.split("/"))
            if a is None or b is None:
                return None
            value = a / b
        else:
            # 只接受完整匹配的数字格式。例如 1,200 可以转为 1200，1,2 不可以转为 12。
            # 不能直接删除所有非数字字符，否则 1+2 可能被错误地判成 12。
            if not re.fullmatch(
                r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?",
                text,
            ):
                return None
            decimal = Decimal(text.replace(",", ""))
            # Decimal 按原文本保留精度，Fraction 使小数和分数共用精确比较。
            # 限制指数，避免类似 1e999999999 的输入申请巨量内存。
            if not decimal.is_finite() or abs(decimal.as_tuple().exponent) > 4096:
                return None
            value = Fraction(decimal)
        return value
    except (ValueError, InvalidOperation, ZeroDivisionError, OverflowError):
        # 格式错误、分母为零或数值溢出视为无法解析，不让这些答案中断整批评测。
        return None


# 比较两个答案的数值是否相等：True/False 表示可解析后的比较结果，
# None 表示至少一侧无法解析，交给上层规则决定评分。
def numeric_equivalent(left, right):
    a, b = _numeric(left), _numeric(right)
    if a is None or b is None:
        return None
    # 这里只统一数字写法，不允许答案本身有误差；例如 1/2 与 0.5 相等。
    return a == b


# 纯评分函数：answer 是智能体提交的文本，private_data["answer"] 是标准答案。
# 先比较文本，文本不同时再比较数值；binary_score 把对错转换成统一评分结果。
def score_gsm8k(answer, private_data):
    target = private_data["answer"].strip()
    # 与数据准备阶段采用相同的 #### 规则，提取回答明确给出的最终答案。
    # 没有分隔符时使用整段回答；这里不会另行寻找“最后一个数字”。
    predicted = answer.rsplit("####", 1)[-1].strip()
    if not target or not predicted:
        # 标准答案或预测答案为空时，不判为正确。
        return binary_score(False)
    if answer.strip() == target or predicted == target:
        # 文本完全一致即可通过，不必进行数值解析。
        return binary_score(True)
    numeric = numeric_equivalent(predicted, target)
    if numeric is not None:
        return binary_score(numeric)
    # 文本不一致且无法作数值比较时判错；不通过删除运算符来“修正”答案。
    return binary_score(False)


# 数据集声明中登记的评分入口，直接继承系统 Scorer 基类。
class Gsm8kScorer(Scorer):
    """Dataset-specific scoring; reuse rule functions without intermediate bases."""

    def score(self, request: ScoreInput, context: ScoringContext) -> ScoreResult:
        # SDK 从统一请求中读取 final_answer 和 private_data：
        # 多个文本内容块按顺序拼接；没有私有答案或混入非文本内容块时会报错，避免静默丢数据。
        # 本规则只需读取现有文本，所以不使用 context 发起测试或其他外部操作。
        answer, private_data = read_reference_text(request)
        return score_gsm8k(answer, private_data)
