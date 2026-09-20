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

## 1. 准备完整数据和匹配的客户端

先部署 UEnv Server、UEnv Worker 和本地或共享 UEnv Hub，Bridge 负责接入。使用与服务匹配的源码，安装 SDK、Bridge、所选数据集的准备依赖。训练依赖在独立环境安装 `examples/verl/requirements.txt`。读取 Parquet 需要包的 `parquet` 可选依赖；SWE-Smith 还需要其固定版本的官方评分依赖。默认最小发行环境不含所有任务的运行依赖。

```bash
export UENV_SRC=/absolute/path/to/matching/source
export DATA_ROOT=/absolute/path/to/datasets
export NAME=gsm8k
export RAW="$DATA_ROOT/$NAME/raw"
export WORK=/absolute/path/to/new/full-gsm8k
export ENTRY="$UENV_SRC/examples/datasets/full_dataset.py"
```

从各数据集目录链接的官方来源取得完整原文件，按 `source.json` 的相对路径放入 RAW。SWE Parquet 文件记录固定版本下载链接；其他已有输入是当前集成的完整快照，摘要用于校验，并不冒充已知的上游提交。准备新版本时先确认来源和格式，再更新对应清单，不删除摘要检查。SWE-Pro 还需要评分脚本；SWE-Smith 需要真实提交和镜像的锁文件，详见各自 README。原始数据不打进程序发行包。

```bash
python "$ENTRY" prepare --name "$NAME" --raw "$RAW" \
  --package-version 1.0.2 --output "$WORK"
```

`1.0.2` 是示例的新发布版本；已使用该版本时选择新的未发布版本。当前契约要求一个精确实现包版本绑定一个固定数据发布，因此脚本在 `WORK/package` 中准备实际新版本的包，构建真实 wheel 和 schema，不改写仓库原包、不覆盖已有 demo 绑定。每个数据集一次发布包含全部原始划分；数据准备报告中的内部清单 `selections.json` 保存各划分的完整样本 ID，避免 train/test 混淆，它不是用户运行时需要填写的配置。新数据身份由完整来源清单确定；原始样本 ID 以划分名作为前缀。

成功结果：`report.json` 记录原始、可用、排除数量及来源；`bundle/` 是 SDK 验证过的数据发布；内部清单 `selections.json` 记录各划分的用途与样本 ID。若缺少文件、重复样本、哈希或数量不一致，准备直接失败，不标记完成。

SDK 按完整样本自动将数据写为不超过 128 MiB 的 JSONL 分片。分片共用同一数据集版本和执行索引，发布、安装时仍指定整个 bundle。单条样本超过 8 MiB、附件或组件文件超过 Hub 的 512 MiB 上限时会明确报错；单条样本的大内容应通过附件引用表达。已有的超大单文件 bundle 需要使用更新后的 SDK 在新输出目录重新准备；已经发布的版本遵循不可变规则，不能覆盖。

### SWE 的逐任务运行镜像

Lite、Verified、Pro 的原始表格不包含完整固定镜像映射。第一次离线准备会输出 `runtime-required.json`，列出全部任务 ID、仓库和精确提交；此时数据可检查，但配置入口会拒绝全量运行。按照实际已准备的任务镜像填写 JSON 映射，键为带划分前缀的样本 ID，值为 `{"image": "真实仓库@sha256:真实摘要"}`。不同任务可使用不同镜像，必须覆盖全部条目，不能使用占位摘要、可变 tag 或单个不匹配仓库的镜像。

用新的 WORK 目录重新准备，并添加 `--runtime-map "$RUNTIME_MAP"`。脚本使用 SDK 校验全部固定镜像，把映射摘要纳入数据集 `revision`，并把每个镜像写入对应样本的标准化运行信息；覆盖不全或与源镜像冲突时拒绝。随后再发布和安装本次最终 bundle。SWE-Smith 已通过其源码锁提供逐任务固定镜像，无需另填映射。所有正式 SWE 示例选择 Docker 或 Podman；配置命令使用 `--backend docker`，不设置一个全局替代镜像。

模板是一次生成补丁的文本基线，不包含仓库浏览工具；需要多轮 Agent 时保留完整数据发布，按 Agent 接入说明调整运行配置。数据准备不创建 Docker 镜像，也不验证镜像内所有真实评分程序已成功运行。

## 2. 发布并安装一次

发布命令只读取 `WORK/bundle` 中已构建的代码包、数据和附件，先完整校验，再上传同一份内容；不会重新读取 `WORK/package`、`normalized.jsonl` 或 `artifacts/`。bundle 损坏时会在写入 Hub 前失败。发布期间请保持 bundle 不变；需要调整数据或代码时，重新准备新版本。

发布前还会检查样本引用的每个附件是否完整声明、文件是否存在且摘要一致。评测和训练读取时，SDK 保留所选样本的顺序；遇到超过 32 MiB 响应上限的页面会自动拆成更小请求，用户无需手工调整 `--page-size`。权限、缺失样本和完整性错误仍会直接报出。

提交完整数据清单时，Hub 会校验所有分片并建立样本索引。SDK 默认为这一操作等待最多 600 秒，普通读取仍使用 60 秒超时；Python 调用方可通过 `HubClient(..., publication_timeout=...)` 指定数据清单提交的等待时间，单位为秒。

在有 Hub 发布权限的终端设置 `UENV_HUB_URL` 和 `UENV_HUB_PUBLISH_TOKEN`，发布完整包和数据：

```bash
python "$ENTRY" publish --prepared "$WORK"
# 管理员在维护窗口将同一个发布安装到目标部署。
sudo bash "$UENV_PROGRAM/install.sh" --mode local --prefix "$UENV_PREFIX" \
  --action add-components --component-bundle "$WORK/bundle"
```

管理员给日常 Hub reader 授予新数据和组件的读取权限。后续运行使用 `UENV_HUB_TOKEN`、`UENV_ENDPOINT` 和 `UENV_TOKEN`，以及补装后的实际 catalog。多 Worker 部署需同步组件及运行环境。新组件的 Process profile 需要实际验证并登记 `native_profiles`；容器后端需要已配置的 Docker/Podman 及不可变任务镜像。运行资源准备完成后，评测与训练直接复用已部署服务，不重复打包。

## 3. 全量评测

选择上表的评测划分，如 GSM8K `test`、SWE-Lite `dev` 或 OlymMath 的某一语言/难度。SWE-Smith 没有此入口。

```bash
export SPLIT=test
export INDEX=/absolute/path/to/installed/catalog.json
python "$ENTRY" configure --prepared "$WORK" --split "$SPLIT" --index "$INDEX" \
  --model-endpoint "$MODEL_ENDPOINT" --model-id "$MODEL_ID" \
  --credential-ref "$MODEL_CREDENTIAL_REF" \
  --backend process --runtime-profile "$VERIFIED_PROFILE" --output "$WORK/evaluate.yaml"
python "$ENTRY" evaluate --prepared "$WORK" --split "$SPLIT" \
  --run "$WORK/evaluate.yaml" --index "$INDEX" --output "$WORK/evaluation-test"
```

`configure` 生成的 `evaluate.yaml` 已在顶层 `dataset` 中写入所选数据集和划分；运行脚本直接读取这份配置，不需要额外的数据选择文件。

容器运行时将配置命令的后端参数改为 `--backend docker --image "$TASK_IMAGE_DIGEST"`，或 Podman。镜像必须为真实 `repository@sha256:...`；SWE-Smith 的每条标准任务已固定其镜像。模型端点由 Worker 访问，云端和本地模型均使用同一接口和凭据引用。

脚本调用 Bridge `prepare_hub()` 和 `evaluate_prepared()`，默认每页读取 100 条、每批提交 10 条，持续覆盖所选划分，不受 Hub 默认 1,000 条上限截断。输出逐页 `results-*.jsonl`、总体 `summary.json`，记录处理总数、状态、有效评分数和均值；缺失结果或执行/评分错误返回非零。结果通过既有 `uenv export` 获取集中存储的轨迹。

## 4. 完整训练划分

仅 GSM8K `train`、PubMedQA `foldN-train`、SWE-Smith `train` 支持训练。以下准备过程只读取和上传授权材料，不调用模型。

```bash
export SPLIT=train # PubMedQA 使用 fold0-train 等官方训练划分
python "$ENTRY" configure --prepared "$WORK" --split "$SPLIT" --index "$INDEX" \
  --model-endpoint "$TRAINING_GATEWAY_ENDPOINT" --model-id "$MODEL_ID" \
  --credential-ref training-model \
  --backend process --runtime-profile "$VERIFIED_PROFILE" --output "$WORK/train.yaml"
python "$ENTRY" training-input --prepared "$WORK" --split "$SPLIT" \
  --run "$WORK/train.yaml" --index "$INDEX" --output "$WORK/training-input"
python "$UENV_SRC/examples/verl/train.py" --endpoint "$UENV_ENDPOINT" \
  --run "$WORK/training-input/train.json" --index "$WORK/training-input/catalog.json" \
  --samples "$WORK/training-input/samples.jsonl" --model "$MODEL_DIRECTORY" \
  --output "$WORK/training-epoch1" --epochs 1 --batch-size 2 --timeout 7200 --bind 0.0.0.0
```

`configure` 生成的 `train.yaml` 同样包含训练数据集；`training-input` 从该配置读取完整训练划分并在内部自动分页。

同样按实际运行环境替换后端参数。训练网关由此训练进程启动；Worker 的 training-model 凭据与 `UENV_MODEL_TOKEN` 一致。远程 Worker 的网关需 HTTPS，并在训练命令加 `--tls-certificate` 和 `--tls-key`。完整环境、模型和证书准备见 [verl 说明](../verl/README.md)。

`--epochs 1` 每条训练样本恰好访问一次，保留最后不足整批的数据；不存在默认两步或自动截断。`--steps` 只用于明确的冒烟检查。当前训练器是单设备、单轮文本的真实 VeRL 策略损失示例；SWE-Smith 使用一次生成补丁的基线，不宣称多轮工具或异步分布式训练已由本例实现。测试划分通过准备入口传入训练会被拒绝。

## 验证边界

运行前准备对应的执行资源、模型和配额。运行后核对结果数量；训练时还需检查日志中的模型版本和实际权重更新。数据准备成功表示输入可用，评测指标和训练效果需从实际运行结果判断。

训练入口逐批读取 JSONL，每个 epoch 重新遍历文件；内存只保留当前批次及其训练输出，不一次性载入整个完整数据集。
