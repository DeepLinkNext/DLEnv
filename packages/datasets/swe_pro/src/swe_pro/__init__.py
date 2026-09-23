# SWE-Pro 数据集包的公共导出入口；导入本包不会启动任务或执行评分。
# 建议按下面顺序阅读，理解一条“修改代码并运行测试”的任务如何完成：
# 1. models.py：定义公开题目、仓库信息和私有测试材料。
# 2. dataset_adapter.py：Bridge 准备数据时，把源样本整理成上述统一字段。
# 3. environment.py：Worker 在选定的 Backend 环境中准备仓库，再把题目交给 Agent。
# 4. scorer.py：Agent 提交补丁后，由 Worker 调用统一评分入口。
# 5. evaluation.py：评分入口通过 Worker 请求执行本包测试，依据测试日志判断是否修复。
# 具体加载入口登记在本包 package.yaml 中；evaluation 是函数入口，不是第二个 Scorer。

from .dataset_adapter import SweProAdapter
from .environment import SweProEnvironment
from .models import SweProInput, SweProPrivateData
from .scorer import SweProScorer

__all__ = [
    "SweProAdapter",
    "SweProEnvironment",
    "SweProInput",
    "SweProPrivateData",
    "SweProScorer",
]
