# 回归测试输入

这些原创小样本仅供 tests/test_manual_examples.py 验证包、评分和三类 RunSpec 契约。正式数据集例子位于 examples/datasets，不能据此声明官方数据用途或全量覆盖。

SWE-Pro 的正式原始加载器只接收固定的完整 V2 数据和材料；测试保留其拒绝原创 JSONL 的断言。原创小仓库的补丁与测试名经实际 `SweProAdapter` 归一化后，通过 SDK 已有 `normalized=True` 标准输入入口验证发布、附件、schema 与运行配置。Hub HTTP/SQLite 和发布校验使用真实实现，Registry 传输复用 `tests/dataset_fixtures.py` 的确定性 `skopeo` 替身，镜像摘要对应合成 manifest 的实际字节；不代表向真实 Registry 发布了可运行镜像。verifier 为明确的占位内容，若误执行会失败；该场景不属于官方 V2 原始数据加载、镜像运行或真实评分验收。
