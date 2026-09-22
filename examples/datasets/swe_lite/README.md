# swe_lite 全量示例

## 获取完整输入

先完成[公共数据环境](../README.md#准备数据环境)，在数据准备终端执行：

```bash
export NAME=swe_lite
export RAW="$UENV_HOME/data/$NAME"
export WORK="$UENV_HOME/full-$NAME"
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/download.py" --name "$NAME" --output "$RAW"
```

文件从 `source.json` 中的固定官方版本取得，并校验大小与 SHA-256；不手工转换格式，不跳过失败文件。

数据来源：[官方页面](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite)。完整原始输入 323 条，当前 Adapter 可转换 323 条。

| 划分 | 用途 | 数量 |
|---|---|---:|
| `dev` | 评测 | 23 |
| `test` | 评测 | 300 |

输入目录中的相对文件名、完整文件大小和 SHA-256 见 [source.json](source.json)。脚本拒绝缺失分片、内容变化和样本数量不足，不使用测试 fixture 替代正式数据。

```text
data/dev-00000-of-00001.parquet
data/test-00000-of-00001.parquet
```

按[公共步骤](../README.md)准备、发布和安装一次，选择本页列出的划分运行。配置模板只提供该数据集原本支持的用途。

```bash
export NAME=swe_lite
export RAW="$UENV_HOME/data/$NAME"
export SPLIT=dev
```

`dev` 是开发评测集，`test` 是最终评测集，均不用于训练。

当前示例是一次生成 unified diff 的文本基线，评分在数据集环境中应用补丁并运行真实测试。它不浏览仓库、不调用工具，不代表 OpenHands 多轮修复效果。多轮智能体评测可沿用同一完整数据发布，替换 Agent 配置；训练入口的多轮接入见 `examples/verl/README.md`。正式 SWE 任务要求对应仓库、Git、构建依赖及真实测试环境，默认 tutorial Process 环境不具备这些条件。

[返回全部数据集](../README.md)

全量执行前必须按公共步骤提供覆盖全部样本的 `--runtime-map`，使用真实固定镜像。初次数据检查会生成 `runtime-required.json`，缺少对应镜像时 configure 会明确拒绝。

镜像无需逐条手工填写，使用[公共镜像步骤](../README.md#swe-的逐任务运行镜像)自动生成完整映射后再发布。
