# 自定义问答环境：开发、评测与训练

源码位于 `examples/tutorial_qa/`，配置位于 `examples/datasets/tutorial_qa/`。原创样本只用于扩展开发验证，不属于任何正式 benchmark。修改位置见手册的接入新数据集章节。

```bash
export PACKAGE="$UENV_SRC/examples/tutorial_qa"
export EXAMPLE="$UENV_SRC/examples/datasets/tutorial_qa"
export WORK="$HOME/uenv-custom-qa-demo-1"
mkdir -m 700 "$WORK"
PYTHONPATH="$PACKAGE/src" python -m unittest discover -s "$PACKAGE/tests" -v
uenv package validate "$PACKAGE"
uenv data build --package "$PACKAGE" --dataset "$EXAMPLE/dataset.yaml" \
  --source "$PACKAGE/source.jsonl" --output "$WORK/bundle"
# 在发布终端执行；已有相同发布时跳过。
uenv data publish --package "$PACKAGE" --dataset "$EXAMPLE/dataset.yaml" \
  --source "$PACKAGE/source.jsonl" --hub "$UENV_HUB_URL"
# 先在自己维护的 worker.yaml 的 components.datasets 中加入发布身份，
# source 填写 WORK/bundle 的实际绝对路径；UENV_CONFIG_DIR 指向该 YAML 目录。
sudo bash "$UENV_PROGRAM/install.sh" --mode local --prefix "$UENV_PREFIX" \
  --action apply-config --config-dir "$UENV_CONFIG_DIR"
python "$UENV_SRC/examples/scripts/configure_dataset.py" --example "$EXAMPLE" \
  --output "$WORK/experiment" \
  --model-endpoint "$MODEL_ENDPOINT" --model-id "$MODEL_ID" \
  --runtime-profile "$VERIFIED_PROFILE"
export UENV_HOME="$WORK/experiment"
python "$UENV_SRC/examples/scripts/evaluate.py"
```

部署者为组件验证实际运行环境、凭据和 Hub 地址；包与数据身份已存在时不重复覆盖。评测输出位于新实验目录的 results。原始字段为 id、prompt、expected；Adapter 分开公开题目和私有答案，Scorer 严格比较去除首尾空白后的文本。

训练前配置 `experiment/config/train.yaml` 的实际训练网关及凭据，执行 `examples/scripts/prepare_training.py --directory "$UENV_HOME"`，随后用 `examples/verl/train.py` 的完整 epoch 入口读取生成的样本。模型、证书与真实参数更新要求见手册 VeRL 训练章节。修改自定义数据集后更新实现包版本和数据集 `revision`，重新运行测试。
