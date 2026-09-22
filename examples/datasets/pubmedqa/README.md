# pubmedqa 全量示例

## 获取完整输入

先完成[公共数据环境](../README.md#准备数据环境)，在数据准备终端执行：

```bash
export NAME=pubmedqa
export RAW="$UENV_HOME/data/$NAME"
export WORK="$UENV_HOME/full-$NAME"
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/download.py" --name "$NAME" --output "$RAW"
```

文件从 `source.json` 中的固定官方版本取得，并校验大小与 SHA-256；不手工转换格式，不跳过失败文件。

数据来源：[官方页面](https://github.com/pubmedqa/pubmedqa)。完整原始输入 1,000 条，当前 Adapter 可转换 1,000 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `test` | 评测 | 500 |
| `split: train`, `subset: fold0` | 训练 | 450 |
| `split: dev`, `subset: fold0` | 评测 | 50 |
| `split: train`, `subset: fold1` | 训练 | 450 |
| `split: dev`, `subset: fold1` | 评测 | 50 |
| `split: train`, `subset: fold2` | 训练 | 450 |
| `split: dev`, `subset: fold2` | 评测 | 50 |
| `split: train`, `subset: fold3` | 训练 | 450 |
| `split: dev`, `subset: fold3` | 评测 | 50 |
| `split: train`, `subset: fold4` | 训练 | 450 |
| `split: dev`, `subset: fold4` | 评测 | 50 |
| `split: train`, `subset: fold5` | 训练 | 450 |
| `split: dev`, `subset: fold5` | 评测 | 50 |
| `split: train`, `subset: fold6` | 训练 | 450 |
| `split: dev`, `subset: fold6` | 评测 | 50 |
| `split: train`, `subset: fold7` | 训练 | 450 |
| `split: dev`, `subset: fold7` | 评测 | 50 |
| `split: train`, `subset: fold8` | 训练 | 450 |
| `split: dev`, `subset: fold8` | 评测 | 50 |
| `split: train`, `subset: fold9` | 训练 | 450 |
| `split: dev`, `subset: fold9` | 评测 | 50 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
ori_pqal.json
test_ground_truth.json
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=pubmedqa
export RAW="$UENV_HOME/data/$NAME"
export SPLIT=test
```

本例仅覆盖专家标注 PQA-L 的全部 1,000 条，不包含 PQA-A/PQA-U。`official-splits.json` 来自官方划分脚本的固定提交，记录脚本 URL 和摘要；测试 500 个 PMID 已与 `test_ground_truth.json` 逐项核对。选一个 fold（例如 `split: train`, `subset: fold0`/`split: dev`, `subset: fold0`）训练和调参，最终在 `test` 评测。不能把所有折的训练数据简单拼接成一个训练集。

[返回全部数据集](../README.md)
