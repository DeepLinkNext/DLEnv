# 本文件规定 GSM8K 数据的字段结构，不负责读取文件或执行任务。
# 数据集作者在这里定义业务字段；包发布工具根据类型标注生成 JSON Schema 校验规则。
# Adapter 创建这些对象，系统负责把它们装入统一任务和评分请求。
# 类说明字符串及 Field 描述也参与 schema 生成，因此中文讲解单独放在注释中。

from typing import Annotated

from uenv.sdk import Field, UEnvModel


# 公开题目：由 Gsm8kAdapter 填写，由 Gsm8kEnvironment 读取并形成 Agent 可见的观察。
class Gsm8kInput(UEnvModel):
    """Model-visible GSM8K task data."""

    # instruction 保存题目正文。str 规定字段类型，min_length=1 要求至少有一个字符。
    # 标准答案不放在这个对象中，避免环境初始化时把答案一起发给 Agent。
    instruction: Annotated[str, Field("Task question", min_length=1)]


# 私有评分材料：Adapter 从原始样本提取，系统在评分阶段提供给 Scorer。
# “私有”表示不作为 Agent 的公开任务输入；访问隔离由系统执行流程保证，类名本身不提供隔离。
class Gsm8kPrivateData(UEnvModel):
    """Scorer-only GSM8K reference data."""

    # answer 保存标准答案文本，由 Gsm8kScorer 与智能体提交的回答进行比较。
    # 使用字符串可以保留分数、千位分隔符等写法，数值解析统一在 scorer.py 中完成。
    answer: Annotated[str, Field("Reference answer", min_length=1)]
