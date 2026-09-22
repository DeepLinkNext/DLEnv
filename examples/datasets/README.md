# 已集成数据集的完整示例

示例代码的维护位置是源码仓库 `examples/`；手册只保留使用说明和入口。训练集只训练，评测集只评测，有两种划分的数据分别提供入口。原始文件保存在用户指定的数据目录，准备过程不会改写、裁剪或抽取少量样本。

| 数据集 | 训练 | 评测 |
|---|---|---|
| [dscodebench](dscodebench/README.md) | — | test（1000） |
| [gsm8k](gsm8k/README.md) | train（7473） | test（1319） |
| [olymmath](olymmath/README.md) | — | OlymMATH-EN-EASY（100）、OlymMATH-EN-HARD（100）、OlymMATH-ZH-EASY（100）、OlymMATH-ZH-HARD（100） |
| [pubmedqa](pubmedqa/README.md) | 官方10折，各450 | test 500；各折dev 50 |
| [scitab](scitab/README.md) | — | test（1224） |
| [swe_lite](swe_lite/README.md) | — | dev（23）、test（300） |
| [swe_pro](swe_pro/README.md) | — | test（731） |
| [swe_smith](swe_smith/README.md) | train（41103） | — |
| [swe_verified](swe_verified/README.md) | — | test（500） |

PubMedQA 使用官方十折划分，每次选择一折。SWE-Smith 原始 59,136 条中当前 Adapter 支持 41,103 条有题目描述的训练样本；报告明确列出此限制。开发评测集不会被重新命名为训练集。所有原始文件及必要评分附件都参与完整性校验。


## 安装包中的实现文件

路径均相对于解压后的发行包根目录。以 GSM8K 为例：

```text
examples/datasets/gsm8k/                  # 数据来源清单与评测、训练 YAML
packages/datasets/gsm8k/
├── pyproject.toml                       # 数据集实现包的版本与依赖
├── src/gsm8k/
│   ├── dataset_adapter.py               # 将原始数据转换为任务输入与评分材料
│   ├── environment.py                   # 任务环境的初始化和交互逻辑
│   ├── scorer.py                        # 根据模型回答计算评分
│   └── models.py                        # 输入、配置及评分材料的数据类型
└── tests/test_contract.py               # 数据集接口与行为测试
```

其他数据集位于 `packages/datasets/<数据集名称>/`，辅助评分与测试执行文件也一同提供。数据集源码用于阅读、构建和发布组件；原始数据与任务镜像按各示例准备，Worker 启用哪些数据集仍由其组件配置决定。

<a id="准备数据环境"></a>
## 准备数据环境

已部署的客户端用于提交与读取任务。首次转换、构建和发布数据时，在数据准备机器上使用单独的环境；它不会修改服务使用的 Python 环境。客户端自动读取部署生成的连接配置；连接其他集群时，为发布、配置和执行命令传入 `--config /absolute/path/client.yaml`。

发行包解压后，`examples/datasets/` 提供数据下载、准备和运行示例，`packages/datasets/` 提供九个数据集的实现源码。将下面的 `UENV_SRC` 指向解压后的发行包根目录；使用源码仓库时，也可以指向仓库根目录。

```bash
export UENV_HOME="$HOME/uenv-work"
export UENV_SRC=/absolute/path/to/extracted-uenv-release
python3 -m venv "$UENV_HOME/prepare-env"
export PREP_PYTHON="$UENV_HOME/prepare-env/bin/python"
"$PREP_PYTHON" -m pip install --no-index --find-links /opt/uenv/current/wheels \
  'uenv-sdk[build]' uenv-bridge
export NAME=gsm8k
export RAW="$UENV_HOME/data/$NAME"
export WORK="$UENV_HOME/full-$NAME"
export ENTRY="$UENV_SRC/examples/datasets/full_dataset.py"
```

数据准备机器使用 CPython 3.12；命令中的 `/opt/uenv` 使用实际安装目录。GSM8K 的 JSONL 输入不需要 Parquet 依赖。其他示例读取 Parquet 时，在这个环境安装 `pyarrow==24.0.0`；SWE-Smith 的评分依赖和锁文件按其[专门说明](swe_smith/README.md)准备。训练使用单独的[训练环境](../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md#准备训练环境)。

各数据集的 `source.json` 记录固定版本下载地址和完整文件摘要。设置 `NAME`、`RAW` 后执行统一下载入口；已有正确文件会复用，内容不同则报错，不覆盖它们。GSM8K 同时保留官方原文件，并为 Adapter 添加稳定编号；其余下载文件保持原样。

```bash
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/download.py" --name "$NAME" --output "$RAW"
```

SWE-Pro 的配套评分脚本与官方镜像命名工具一起下载；SWE-Smith 的源码锁还需按其专页生成。下载完成后进行下面的数据准备；数据校验不代表实际任务评分已经通过。

```bash
"$PREP_PYTHON" "$ENTRY" prepare --name "$NAME" --raw "$RAW" \
  --output "$WORK"
```

准备入口按官方划分分别生成数据发布，共用同一个数据集实现包。代码版本来自包内声明；仅调整数据无需增加代码版本。GSM8K 的 train 和 test 分别发布，使用相同的 Environment、Scorer 和工具。

成功结果：`report.json` 记录原始、可用、排除数量及各划分的用途和发布身份；`splits/<划分>/bundle/` 保存完整数据发布，旁边的 `dataset.json` 可直接查阅。若文件、哈希或样本数量不一致，准备失败。PubMedQA 的目录名包含折次，例如 `splits/fold0-train/`。

SDK 按完整样本自动将数据写为不超过 128 MiB 的 JSONL 分片。分片共用同一数据集版本和执行索引，发布、安装时仍指定整个 bundle。单条样本上限为 8 MiB，大内容通过附件引用表达。附件、代码文件和镜像归档通过同一个 Hub 文件接口流式上传、按摘要存储，不再受 512 MiB 的文件限制。已有的超大单文件 bundle 需要使用更新后的 SDK 在新输出目录重新准备；已经发布的版本遵循不可变规则，不能覆盖。

### SWE 的逐任务运行镜像

Lite、Verified、Pro 首次准备后生成 `runtime-required.json`，列出全部任务 ID 与精确提交。在有 Docker 或 Podman 的 Linux x86_64 机器运行以下脚本，自动取得官方镜像、固定摘要并检查镜像仓库中存在所需提交：

```bash
export RUNTIME_MAP="$UENV_HOME/$NAME-images.json"
"$PREP_PYTHON" "$UENV_SRC/examples/datasets/prepare_swe_images.py" prepare \
  --prepared "$WORK" --output "$RUNTIME_MAP" --engine docker
```

SWE-Pro 在同一命令加 `--pro-source "$RAW/official-image-helper"`；此目录由下载入口准备，脚本校验官方工具摘要后使用它计算镜像名称。Lite 和 Verified 使用官方 `swebench/sweb.eval.x86_64.*` 镜像。选择 Podman 时把 `--engine docker` 改为 `--engine podman`。镜像体积较大，应在具备足够磁盘的发布机器准备；运行容器的账户需能访问该引擎。

脚本只有在全部镜像和提交检查通过后才写入映射；失败时保留已拉取镜像，排除网络或镜像问题后重试。成功进度为 `images: 323/323`（Lite）、`500/500`（Verified）或 `731/731`（Pro）。随后用新的输出目录生成最终发布：

```bash
export WORK="$UENV_HOME/full-$NAME-ready"
"$PREP_PYTHON" "$ENTRY" prepare --name "$NAME" --raw "$RAW" \
  --runtime-map "$RUNTIME_MAP" --image-engine docker --output "$WORK"
```

后续发布与运行使用这个新的 WORK。`--image-engine docker` 将全部样本引用的固定镜像导出为归档，与样本和附件一起发布到 Hub；使用 Podman 时填 `podman`。清单关联镜像、归档文件及镜像内容 ID，多个样本共用一个镜像时只导出一次。发布机器需要足够的磁盘；Worker 声明这个数据集并重启后，会下载缺失资源并自动导入自己的引擎，无需逐台预拉取。

SWE-Smith 使用其源码锁中的镜像，无需此映射步骤；在它的 `prepare` 命令加 `--image-engine docker` 即可把全部固定镜像纳入发布。所有正式 SWE 运行在配置命令中使用 `--backend docker` 或 `--backend podman`，去掉 `--runtime-profile tutorial`；每条任务沿用自己的固定镜像。模板是单轮生成补丁的基线，多轮 Agent 可以复用同一发布后调整运行配置。镜像存在与提交检查不代替真实评分程序验收。

## 发布并安装一次

发布命令按 `report.json` 读取 `WORK/splits/<划分>/bundle` 中已构建的代码包、样本、附件和镜像，先完整校验所有划分，再上传。bundle 损坏时会在写入 Hub 前失败。发布期间请保持 bundle 不变；需要调整内容时，在新目录重新准备发布。

发布前还会检查样本引用的每个附件是否完整声明、文件是否存在且摘要一致。评测和训练读取时，SDK 保留所选样本的顺序；遇到超过 32 MiB 响应上限的页面会自动拆成更小请求，用户无需手工调整 `--page-size`。权限、缺失样本和完整性错误仍会直接报出。

提交完整数据清单时，Hub 会校验所有分片并建立样本索引。SDK 默认为这一操作等待最多 600 秒，普通读取仍使用 60 秒超时；Python 调用方可通过 `HubClient(..., publication_timeout=...)` 指定数据清单提交的等待时间，单位为秒。

使用客户端配置连接 Hub，发布完整包和数据：

```bash
"$PREP_PYTHON" "$ENTRY" publish --prepared "$WORK"
# 修改集群 YAML 引用的 Worker 配置，在 components.datasets 中加入发布身份。
# 上一步已发布到 Hub，此处省略 source；Worker 启动时获取缺失内容。
# 在原安装包目录运行；多机使用自己的集群 YAML。
sudo bash install.sh --cluster deploy/config/cluster-local.yaml
```

发布后填写组件的完整 YAML 示例见[部署配置](../../docs/user/02-安装部署与环境准备/2.5-部署配置.md#修改组件与服务配置)。

后续发布与运行使用同一份客户端 YAML 中的 Hub 与 Server 地址。多 Worker 部署需同步组件及运行环境。新组件的 Process profile 需要实际验证并登记 数据集条目的 `process_profiles`；容器后端需要已配置的 Docker/Podman 及不可变任务镜像。运行资源准备完成后，评测与训练直接复用已部署服务，不重复打包。

## 全量评测

选择上表的评测划分，如 GSM8K `test`、SWE-Lite `dev` 或 OlymMath 的某一语言/难度。SWE-Smith 没有此入口。

```bash
export MODEL_ENDPOINT=http://127.0.0.1:9000/v1  # Worker 可访问的模型地址
export MODEL_ID=your-model
export MODEL_CREDENTIAL_REF=""  # 有鉴权时填写凭据引用
export SPLIT=test
export SUBSET=""  # PubMedQA dev 使用 fold0 等折次
"$PREP_PYTHON" "$ENTRY" configure --prepared "$WORK" --split "$SPLIT" --subset "$SUBSET" \
  --model-endpoint "$MODEL_ENDPOINT" --model-id "$MODEL_ID" \
  --credential-ref "$MODEL_CREDENTIAL_REF" \
  --backend process --runtime-profile tutorial --output "$WORK/evaluate.yaml"
"$PREP_PYTHON" "$ENTRY" evaluate --prepared "$WORK" --split "$SPLIT" --subset "$SUBSET" \
  --run "$WORK/evaluate.yaml" --output "$WORK/evaluation-test"
```

`configure --split test` 生成的 YAML 直接填写 `dataset.split: test`，省略 `sample_ids` 即运行完整测试集。PubMedQA 的训练或开发评测同时传入 `--subset fold0`（或其他折次）；SWE-Smith 同时传入 `--subset with-problem-statement`。配置和执行两条命令使用相同的 split、subset。

使用数据集默认镜像或逐样本镜像时，容器后端只传 `--backend docker`，或 Podman。只有确实为全部任务使用同一个镜像时才额外传 `--image "$TASK_IMAGE_DIGEST"`。镜像必须为真实 `repository@sha256:...`；SWE-Smith 的每条标准任务已固定其镜像。模型端点由 Worker 访问，云端和本地模型均使用同一接口和凭据引用。

脚本调用 Bridge `prepare_hub()` 和 `evaluate_prepared()`，默认每页读取 100 条、每批提交 10 条，持续覆盖所选划分，不受 Hub 默认 1,000 条上限截断。输出逐页 `results-*.jsonl`、总体 `summary.json`，记录处理总数、状态、有效评分数和均值；缺失结果或执行/评分错误返回非零。结果通过既有 `uenv export` 获取集中存储的轨迹。

## 完整训练划分

仅 GSM8K `train`、PubMedQA `train`（`subset: foldN`）、SWE-Smith `train` 支持训练。先完成[训练环境](../../docs/user/03-配置与运行任务/3.4-使用VeRL训练.md#准备训练环境)并设置 `TRAIN_PYTHON`。以下数据准备过程只读取和上传评分材料，不调用模型。

```bash
export TRAINING_GATEWAY_ENDPOINT=http://127.0.0.1:9001/v1  # 由训练进程监听
export MODEL_ID=your-model
export MODEL_DIRECTORY=/absolute/path/to/local/model
export SPLIT=train
export SUBSET=""  # PubMedQA: fold0；SWE-Smith: with-problem-statement
"$PREP_PYTHON" "$ENTRY" configure --prepared "$WORK" --split "$SPLIT" --subset "$SUBSET" \
  --model-endpoint "$TRAINING_GATEWAY_ENDPOINT" --model-id "$MODEL_ID" \
  --backend process --runtime-profile tutorial --output "$WORK/train.yaml"
"$PREP_PYTHON" "$ENTRY" training-input --prepared "$WORK" --split "$SPLIT" --subset "$SUBSET" \
  --run "$WORK/train.yaml" --output "$WORK/training-input"
"$TRAIN_PYTHON" "$UENV_SRC/examples/verl/train.py" \
  --run "$WORK/training-input/train.json" \
  --samples "$WORK/training-input/samples.jsonl" --model "$MODEL_DIRECTORY" \
  --output "$WORK/training-epoch1" --epochs 1 --batch-size 2 --timeout 7200 --bind 127.0.0.1
```

生成的 `train.yaml` 使用 `split: train`；`training-input` 核对数据身份和用途后，分批读取完整训练集，不需要样本编号列表。

同样按实际运行环境替换后端参数。训练网关由此训练进程启动；模型配置的 `credential_ref` 留空。远程 Worker 将端点改为可访问的 HTTPS 地址，并把最后一条命令的监听参数替换为 `--bind 0.0.0.0 --tls-certificate /absolute/path/server.crt --tls-key /absolute/path/server.key`；Worker 需信任该证书。完整环境、模型和证书准备见 [verl 说明](../verl/README.md)。

`--epochs 1` 每条训练样本恰好访问一次，保留最后不足整批的数据；不存在默认两步或自动截断。`--steps` 只用于明确的冒烟检查。当前训练器是单设备、单轮文本的真实 VeRL 策略损失示例；SWE-Smith 使用一次生成补丁的基线，不宣称多轮工具或异步分布式训练已由本例实现。测试划分通过准备入口传入训练会被拒绝。

## 验证边界

运行前准备对应的执行资源、模型和配额。运行后核对结果数量；训练时还需检查日志中的模型版本和实际权重更新。数据准备成功表示输入可用，评测指标和训练效果需从实际运行结果判断。

训练入口逐批读取 JSONL，每个 epoch 重新遍历文件；内存只保留当前批次及其训练输出，不一次性载入整个完整数据集。

控制机批量同步配置和单节点重启的说明见[修改组件与服务配置](../../docs/user/02-安装部署与环境准备/2.5-部署配置.md#修改组件与服务配置)。
