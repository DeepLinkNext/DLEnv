# gsm8k 全量示例

数据来源：[官方页面](https://huggingface.co/datasets/openai/gsm8k)。完整原始输入 8,792 条，当前 Adapter 可转换 8,792 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `test` | 评测 | 1319 |
| `train` | 训练 | 7473 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
test.parquet
train.parquet
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=gsm8k
export RAW=/absolute/path/to/full/raw
export SPLIT=test
```

`train` 为完整 7,473 条训练数据，`test` 为完整 1,319 条评测数据；分别运行，禁止混合。此处输入是当前集成的 VeRL Parquet 格式，内容哈希固定，原始上游提交未知；不把转换文件哈希称为官方版本号。

[返回全部数据集](../README.md)
