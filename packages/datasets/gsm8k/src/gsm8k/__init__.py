# GSM8K 包的公共导出入口：外部代码可从 gsm8k 导入下列类。
# 本文件只汇总名称，不启动任务，也不执行评分。
#
# 阅读顺序与调用关系：
# 1. models.py 定义题目和标准答案各自的字段。
# 2. Bridge 准备数据时调用 dataset_adapter.py，把原始样本转换为公开输入和私有答案。
# 3. Worker 调用 environment.py 的 reset，把公开题目交给所选 Agent。
# 4. Agent 生成回答后，启用评分的任务由 Worker 调用 scorer.py 比较回答与标准答案。
# 具体入口由本包的 package.yaml 声明；这里的导出列表不决定执行顺序。

from .dataset_adapter import Gsm8kAdapter
from .environment import Gsm8kEnvironment
from .models import Gsm8kInput, Gsm8kPrivateData
from .scorer import Gsm8kScorer

# 列出推荐调用方使用的公共名称；评分辅助函数仍放在 scorer.py 内部组织。
__all__ = [
    "Gsm8kAdapter",
    "Gsm8kEnvironment",
    "Gsm8kInput",
    "Gsm8kPrivateData",
    "Gsm8kScorer",
]
