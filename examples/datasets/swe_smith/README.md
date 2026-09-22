# swe_smith 全量示例

## 获取完整输入

先完成[公共数据环境](../README.md#准备数据环境)，在数据准备终端执行：

```bash
export NAME=swe_smith
export RAW="$UENV_HOME/data/$NAME"
export WORK="$UENV_HOME/full-$NAME"
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/download.py" --name "$NAME" --output "$RAW"
```

文件从 `source.json` 中的固定官方版本取得，并校验大小与 SHA-256；不手工转换格式，不跳过失败文件。

数据来源：[官方页面](https://huggingface.co/datasets/SWE-bench/SWE-smith)。完整原始输入 59,136 条，当前 Adapter 可转换 41,103 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `train` | 训练 | 41103 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
data/train-00000-of-00011.parquet
data/train-00001-of-00011.parquet
data/train-00002-of-00011.parquet
data/train-00003-of-00011.parquet
data/train-00004-of-00011.parquet
data/train-00005-of-00011.parquet
data/train-00006-of-00011.parquet
data/train-00007-of-00011.parquet
data/train-00008-of-00011.parquet
data/train-00009-of-00011.parquet
data/train-00010-of-00011.parquet
data/uenv-source-lock.json
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=swe_smith
export RAW="$UENV_HOME/data/$NAME"
export SPLIT=train
```

当前示例是一次生成 unified diff 的文本基线，评分在数据集环境中应用补丁并运行真实测试。它不浏览仓库、不调用工具，不代表 OpenHands 多轮修复效果。多轮智能体评测可沿用同一完整数据发布，替换 Agent 配置；训练入口的多轮接入见 `examples/verl/README.md`。正式 SWE 任务要求对应仓库、Git、构建依赖及真实测试环境，默认 tutorial Process 环境不具备这些条件。

保留全部 11 个分片和 59,136 条原始记录。现有 Adapter 按已集成约定跳过空 `problem_statement` 的 18,033 条，训练覆盖全部 41,103 条有题目描述的记录。报告明确记录排除数量和原因。源码锁固定每条任务提交及 151 个镜像；缺失时使用包内 `python -m swe_smith.prepare_source` 准备，参见仓库 `packages/datasets/swe_smith/README.md`。重新解析镜像产生不同锁文件时，应审核并更新版本及 source.json，不能绕过校验。

[返回全部数据集](../README.md)

下载后还需生成源码锁。以下命令只解析官方提交与镜像摘要，不下载镜像或启动任务：

```bash
"$PREP_PYTHON" -m pip install "$UENV_SRC/packages/datasets/swe_smith[parquet]"
"$PREP_PYTHON" -m swe_smith.prepare_source "$RAW"/data/*.parquet \
  --source-revision ea6d7173829c7ec8fa16c22055699ff2e9188091 \
  --output "$RAW/data/uenv-source-lock.json"
```

完成后再执行公共 `prepare` 命令；锁文件摘要仍参与校验。官方分支或镜像已经变化导致校验失败时，需要准备并审核新的数据发布，不能改掉检查来继续使用旧身份。
