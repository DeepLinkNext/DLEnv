# GSM8K 全量示例

使用 [OpenAI 官方 GSM8K 数据](https://github.com/openai/grade-school-math/tree/3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/data)，训练集 7,473 条，测试集 1,319 条。评测使用 test，训练使用 train。

完成[准备数据环境](../README.md#准备数据环境)后执行：

```bash
export NAME=gsm8k
export RAW="$UENV_HOME/data/gsm8k"
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/download.py" --name gsm8k --output "$RAW"
```

脚本按 `source.json` 中的固定链接下载并校验原始文件，逐行添加从 0 开始的稳定编号。题目和答案原样保留，不抽样、不裁剪。相同目录再次运行时复用通过校验的文件；内容不匹配时拒绝覆盖。输出：

```text
raw/
├── original/
│   ├── train.jsonl
│   └── test.jsonl
├── train.jsonl
└── test.jsonl
```

随后按[公共步骤](../README.md)准备、发布、配置和运行，或按[完整评测操作](../../../docs/user/03-配置与运行任务/3.2-运行评测.md)执行。`configure --split test` 生成 1,319 条测试样本的选择，`--split train` 生成 7,473 条训练样本的选择。生成 YAML 直接使用相应的 `split`，省略 `sample_ids` 表示运行完整划分；两种划分不能混用。

新来源清单会生成新的数据版本，已发布的旧数据不会被改写。已有实验需要复现时继续使用当时保存的 bundle 和运行配置。
