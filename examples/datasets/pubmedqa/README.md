# pubmedqa 全量示例

数据来源：[官方页面](https://github.com/pubmedqa/pubmedqa)。完整原始输入 1,000 条，当前 Adapter 可转换 1,000 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `test` | 评测 | 500 |
| `fold0-train` | 训练 | 450 |
| `fold0-dev` | 评测 | 50 |
| `fold1-train` | 训练 | 450 |
| `fold1-dev` | 评测 | 50 |
| `fold2-train` | 训练 | 450 |
| `fold2-dev` | 评测 | 50 |
| `fold3-train` | 训练 | 450 |
| `fold3-dev` | 评测 | 50 |
| `fold4-train` | 训练 | 450 |
| `fold4-dev` | 评测 | 50 |
| `fold5-train` | 训练 | 450 |
| `fold5-dev` | 评测 | 50 |
| `fold6-train` | 训练 | 450 |
| `fold6-dev` | 评测 | 50 |
| `fold7-train` | 训练 | 450 |
| `fold7-dev` | 评测 | 50 |
| `fold8-train` | 训练 | 450 |
| `fold8-dev` | 评测 | 50 |
| `fold9-train` | 训练 | 450 |
| `fold9-dev` | 评测 | 50 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
ori_pqal.json
test_ground_truth.json
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=pubmedqa
export RAW=/absolute/path/to/full/raw
export SPLIT=test
```

本例仅覆盖专家标注 PQA-L 的全部 1,000 条，不包含 PQA-A/PQA-U。`official-splits.json` 来自官方划分脚本的固定提交，记录脚本 URL 和摘要；测试 500 个 PMID 已与 `test_ground_truth.json` 逐项核对。选一个 fold（例如 `fold0-train`/`fold0-dev`）训练和调参，最终在 `test` 评测。不能把所有折的训练数据简单拼接成一个训练集。

[返回全部数据集](../README.md)
