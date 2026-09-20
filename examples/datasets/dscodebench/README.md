# dscodebench 全量示例

数据来源：[官方页面](https://github.com/ShuyinOuyang/DSCodeBench)。完整原始输入 1,000 条，当前 Adapter 可转换 1,000 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `test` | 评测 | 1000 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
DSCodeBench.json
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=dscodebench
export RAW=/absolute/path/to/full/raw
export SPLIT=test
```

输入 `DSCodeBench.json` 实为 JSONL。评分使用真实数据科学库及该条样本的测试代码；Worker 需要相应 Python 库、文件操作和子进程环境。

[返回全部数据集](../README.md)
