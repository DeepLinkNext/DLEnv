# 协议测试材料

`episodes/` 包含 9 种数据集的 11 个合成场景，覆盖评测及有、无评分的轨迹采集。它们用于协议校验、Server 计划解析和隔离测试，不是已发布数据集、可运行的真实样本或评分成功证据。Agent、Tool 和 Backend 中保留的旧版本身份是这些合成契约的一部分；真实安装验收使用当前发行包。

`packages/` 中的数据集 manifest 与 schema 从各数据集组件的公开声明生成。更新声明或合成输入后，使用测试中同一个 `PlanResolver` 重建执行计划和相关摘要：

```bash
cargo test -p uenv-server --locked --release --test plan regenerate_contract_plan_fixtures -- --ignored --exact
cargo test -p uenv-server --locked --release --test plan
```

重建入口仅在显式运行 ignored 测试时写回文件；普通测试保持只读，严格比较计划、输入、私有数据 schema、数据集索引和摘要。重建复用公共规范化摘要、`dataset_catalog::sample_entry` 和正式 Server resolver，不另写计划解析逻辑。

SWE-Pro 的 V2 公开输入和私有材料由 `packages/datasets/swe_pro/tests/test_contract.py` 的合成 `row()` 经实际 `SweProAdapter.normalize` 生成，任务身份仍为 `synthetic-design-fixture-v1`。其中 verifier 内容是该单元测试的占位字符串，镜像和仓库同样是占位；源版本字段满足组件契约，不能作为真实材料来源、实际测试执行或评分通过的证明。
