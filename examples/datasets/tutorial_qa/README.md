# 自定义问答环境：开发、评测、采集与训练

使用仓库 `examples/tutorial_qa/` 中的 Adapter、Environment 和 Scorer，将原创问答样本发布到 Hub，再分别运行评测、轨迹采集和训练。这里的一条样本用于验证扩展接口，不属于正式 benchmark；正式数据集仍按官方训练、评测划分使用。

## 验证并发布环境

先完成[共用开发环境](../../../docs/user/04-扩展UEnv/4.1-接入新的数据集.md#准备开发环境)，设置 `UENV_SRC`、`DEV_PYTHON`、`UENV_HOME`。沿用该终端执行：

```bash
export PACKAGE="$UENV_SRC/examples/tutorial_qa"
export EXAMPLE="$UENV_SRC/examples/datasets/tutorial_qa"
export WORK="$UENV_HOME/custom-qa-1"  # 新目录，保留已有实验
PYTHONPATH="$PACKAGE/src" "$DEV_PYTHON" -m unittest discover -s "$PACKAGE/tests" -v
"$DEV_PYTHON" -m uenv.bridge.commands package validate "$PACKAGE"
"$DEV_PYTHON" -m uenv.bridge.commands data publish \
  --package "$PACKAGE" --dataset "$EXAMPLE/dataset.yaml" \
  --source "$PACKAGE/source.jsonl"
```

发布命令完成代码构建、数据转换和上传，无需额外构建一份 bundle。成功后可查询 `tutorial-qa / v1 / test`。修改数据或实现后，同时更新实现包版本和数据集 revision；运行配置的 dataset 与发布身份保持一致。

在目标 Worker 的 `components.datasets` 列表添加以下条目，保留已有数据集：

```yaml
- id: tutorial-qa
  revision: v1
  split: test
  subset: ""
  process_profiles: [tutorial]  # 此文本任务使用发行包提供的 Process 环境
```

按[修改组件与服务配置](../../../docs/user/02-安装部署与环境准备/2.5-部署配置.md#修改组件与服务配置)重新运行原安装命令，脚本同步声明并重启对应 Worker。检查 `uenv workers` 中该 Worker 已就绪。

## 生成运行配置

模型地址由 Worker 访问；本机地址适用于模型与 Worker 同机。模型参数填写方法见[运行任务：从准备到获取结果](../../../docs/user/03-配置与运行任务/3.1-通用配置与操作.md)。

```bash
export MODEL_ENDPOINT=http://127.0.0.1:9000/v1
export MODEL_ID=your-model
export MODEL_CREDENTIAL_REF=""  # 模型服务有鉴权时填写凭据引用
export TRAINING_GATEWAY_ENDPOINT=http://127.0.0.1:9001/v1
"$DEV_PYTHON" "$UENV_SRC/examples/scripts/configure_dataset.py" \
  --example "$EXAMPLE" --output "$WORK" \
  --model-endpoint "$MODEL_ENDPOINT" --model-id "$MODEL_ID" \
  --credential-ref "$MODEL_CREDENTIAL_REF" \
  --training-endpoint "$TRAINING_GATEWAY_ENDPOINT" --runtime-profile tutorial
```

生成 `config/run.yaml`、`config/collect.yaml`、`config/train.yaml` 和 `results/`。自己的环境沿用这三种用途，替换已发布的数据身份、环境参数和实际模型配置。

## 评测与轨迹采集

两类任务可以分别执行：

```bash
"$DEV_PYTHON" -m uenv.bridge.commands run \
  --run "$WORK/config/run.yaml" \
  --wait --output "$WORK/results/evaluation.jsonl"
"$DEV_PYTHON" -m uenv.bridge.commands run \
  --run "$WORK/config/collect.yaml" \
  --wait --output "$WORK/results/collection.jsonl"
"$DEV_PYTHON" -m uenv.bridge.commands export \
  --results "$WORK/results/collection.jsonl" --output "$WORK/collection-trajectories"
```

每次运行应得到一条结果，`execution_status` 为 `completed`。评测比较去除首尾空白后的答案：回答 `Paris` 得 1 分，否则为 0。模型答错与执行失败分别处理。采集示例不启用工具；检查导出的 `events.jsonl` 包含生成事件、`index.json` 中完整性为 `final_complete`。多轮工具采集见[轨迹采集](../../../docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)。

## 训练

先按[准备训练环境](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md#准备训练环境)设置 `TRAIN_PYTHON` 和 `MODEL_DIRECTORY`。本原创样本验证同一环境的训练接入，不用于衡量泛化效果。

```bash
"$DEV_PYTHON" "$UENV_SRC/examples/scripts/prepare_training.py" --directory "$WORK"
"$TRAIN_PYTHON" "$UENV_SRC/examples/verl/train.py" \
  --run "$WORK/training-input/train.yaml" \
  --samples "$WORK/training-input/samples.jsonl" --model "$MODEL_DIRECTORY" \
  --output "$WORK/training-epoch1" --epochs 1 --batch-size 1 \
  --timeout 900 --bind 127.0.0.1
"$TRAIN_PYTHON" "$UENV_SRC/examples/scripts/export_trajectories.py" \
  --training-directory "$WORK/training-epoch1" \
  --output "$WORK/training-trajectories"
```

本例准备脚本输出 `train.yaml`；正式全量数据准备入口输出 `train.json`，训练入口接受两者。远程 Worker 的 HTTPS 地址、监听地址与证书一起设置，见[配置训练网关](../../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md#配置训练网关)。

成功后保存 `steps.jsonl`、`run-000000.json`、`model/` 和分词器身份文件。一条样本只有一批；查看奖励、梯度范数与参数版本，零奖励造成零梯度时不能声称权重发生变化。
