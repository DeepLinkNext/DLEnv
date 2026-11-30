<div align="center">

# DLEnv

**大模型后训练仿真环境服务系统**

在 [UENV](https://uenv.io)（负责任务调度、隔离执行、评测与轨迹采集的仿真环境执行平台）基础上，扩展 DLEnv-Bridge（训练框架接入与协议转换）、DLEnv-Hub（环境与组件的注册分发）与 DLEnv-spec（环境标准与组件接口）。

[定位](#定位) · [UENV 执行平台](#uenv-执行平台) · [架构总览](#架构总览) · [DLEnv-Bridge](#dlenv-bridge-训练框架接入层) · [DLEnv-Hub](#dlenv-hub-环境与组件注册分发中心) · [DLEnv-spec](#dlenv-spec-环境标准) · [数据集与生态](#数据集与生态) · [快速开始](#快速开始) · [运行与部署](#运行与部署) · [用户手册](docs/user/01-认识UEnv/1.1-UEnv的定位与使用场景.md) · [部署指南](deploy/README.md)

</div>

---

## 定位

DLEnv 是构建于 UENV 之上的大模型后训练仿真环境服务系统，扩展了三个组件：

| 组件 | 负责 |
| --- | --- |
| **DLEnv-Bridge** | 训练框架接入层，把训练框架的原生协议转换为统一的任务请求，并适配结果与错误。 |
| **DLEnv-Hub** | 环境与组件的注册分发中心，管理环境元数据、版本与资产分发。 |
| **DLEnv-spec** | 环境标准，定义组件包格式、组件接口、SDK 与数据修订绑定。 |

同一套环境实现，经 DLEnv 定义、注册与接入后，由 UENV 的执行平台完成任务调度与运行。

## UENV 执行平台

UENV 承担 DLEnv 所依赖的任务调度与环境执行能力，是 DLEnv 的运行基础。它将数据集、智能体、工具与执行后端组织为可组合的组件，覆盖数学推理、科学问答、事实核验、数据科学编程和软件工程等任务，支持从单机实验扩展到多 Worker 集群，并同时服务于评测、轨迹采集与训练采样。

| 能力 | 提供什么 |
| --- | --- |
| **统一任务运行** | 通过 CLI 或 Python 接口提交评测、轨迹采集与训练采样任务，在任务配置中选择数据版本、智能体、工具、模型和执行预算。 |
| **可扩展环境** | 数据集通过适配器、环境和评分器接入；智能体与工具可以独立开发、发布和复用。 |
| **隔离执行与资源管理** | 支持 Process、Docker、Podman 后端，结合后端能力与任务配置管理 CPU、内存、进程、磁盘和执行时间预算。 |
| **分布式调度** | Server 管理任务队列、Worker 能力匹配、任务状态与结果；Worker 负责资源准备、环境运行和执行后的清理。 |
| **交互记录与结果导出** | 记录模型生成、工具调用与环境反馈，保存回答、评分和关联文件，支持导出用于分析、复查和数据整理。 |
| **可视化管理** | React 控制台提供运行状态、结果与轨迹查看，以及数据和组件目录；资源发布与训练管理按平台配置开放。 |

UENV 内部的 Runtime 协调 Environment、Agent、Tool、Backend 与 Scorer，新增任务类型通过组件接口扩展；模型服务承担推理，训练框架承担参数更新，UENV 提供环境执行、评分与轨迹。

## 架构总览

```mermaid
flowchart TD
    F[训练框架<br/>DLRL] -->|框架原生协议| B[DLEnv-Bridge<br/>协议转换与框架接入]
    subgraph DL[DLEnv]
        B
        H[DLEnv-Hub<br/>环境注册与分发]
        S[DLEnv-spec<br/>标准、接口与 SDK]
    end
    B -->|EpisodeRequest / EpisodeResult<br/>gRPC| US[UENV 执行平台<br/>uenv-server 调度控制面]
    US --> UW[uenv-worker<br/>Episode 执行引擎]
    H -.->|组件包与 revision| UW
```

DLEnv 经两个接口连接 UENV 执行平台：DLEnv-Bridge 与 `uenv-server` 之间的 **Episode 协议**（`EpisodeRequest` / `EpisodeResult`），以及由 DLEnv-spec 定义、DLEnv-Hub 分发、UENV Worker 消费的**组件包格式与 revision**。

## DLEnv-Bridge 训练框架接入层

DLEnv-Bridge 负责把训练框架的原生协议转换为统一的 gRPC `EpisodeRequest`，让同一套环境实现可以在不同训练流程中复用：

- **协议转换**：框架原生调用 ↔ `EpisodeRequest` / `EpisodeResult`
- **结果适配**：把 `EpisodeResult` 转换回框架原生格式
- **错误映射**：框架错误码 ↔ 统一错误码
- **模型回调**：ModelGateway 让 Worker 回调训练框架持有的模型
- **通信**：经 gRPC 与 `uenv-server` 交互，支持嵌入式、内嵌式与 Sidecar 三种部署模式

当前接入的后训练框架：

| 框架 | 说明 |
| --- | --- |
| [DLRL](https://github.com/DeepLinkNext/DLRL) | 后训练框架，经 DLEnv-Bridge 接入环境执行与评分。 |

## DLEnv-Hub 环境与组件注册分发中心

DLEnv-Hub 是持久化的离线目录服务，负责环境、组件与数据的元数据、版本与分发，不参与运行时调度；Worker 启动时从此拉取环境定义。

- **环境元数据管理**：环境类型、版本、描述与资源需求
- **镜像索引**：镜像地址与摘要（digest）映射、分层镜像、Skopeo 集成
- **版本管理**：基于 semver 的版本控制与兼容矩阵
- **环境发现**：搜索与查询已注册环境
- **资产分发**：组件包（version + digest）、数据（revision）与附件

gRPC 能力：`GetEnvDefinition`（获取指定环境的定义与工件）、`SearchEnv`（搜索已注册环境）、`PublishEnv`（发布新环境或新版本）。

可交易的资产覆盖七类：Environment、Agent、Tool、Backend、Scorer、Model 配置、Dataset。

## DLEnv-spec 环境标准

DLEnv-spec 定义“环境长什么样”的统一规范，是 DLEnv 与 UENV 消费方共同的契约基础：

- **组件包格式规范**：`package.yaml` / `dataset.yaml`
- **六组件接口**：Environment / Agent / Model / Tool / Backend / Scorer
- **SDK**：组件开发与接入的软件开发套件
- **数据修订绑定**：以 `revision` 作为数据一致性的唯一标识

契约作用：DLEnv-Hub 按此格式分发资产，DLEnv-Bridge 按此格式组装和解析 `EpisodeRequest` 中的环境负载，UENV 的 `uenv-worker` 按此格式加载并运行环境。

## 数据集与生态

仓库提供以下数据集的接入实现、准备说明和运行配置：

| 任务方向 | 已接入数据集 |
| --- | --- |
| 数学推理 | [GSM8K](examples/datasets/gsm8k/README.md)、[OlymMATH](examples/datasets/olymmath/README.md) |
| 科学问答与事实核验 | [PubMedQA](examples/datasets/pubmedqa/README.md)、[SciTab](examples/datasets/scitab/README.md) |
| 数据科学编程 | [DSCodeBench](examples/datasets/dscodebench/README.md) |
| 软件工程 | [SWE-bench Lite](examples/datasets/swe_lite/README.md)、[SWE-bench Verified](examples/datasets/swe_verified/README.md)、[SWE-bench Pro](examples/datasets/swe_pro/README.md)、[SWE-Smith](examples/datasets/swe_smith/README.md) |

数据按各自的训练或评测划分使用，原始数据、评分材料及必要镜像需按对应指南准备并发布。各接入实现支持的划分与范围见[数据集示例索引](examples/datasets/README.md)。

- **智能体**：提供 PlainAgent 和 OpenHandsAgent 接入，支持扩展自定义智能体。
- **工具**：提供算术运算、终端执行、文件读写与编辑、补丁导出等能力，可按任务组合。
- **模型**：通过配置接入 OpenAI 兼容模型服务，使用本地部署或远程模型 API。
- **训练**：经 DLEnv-Bridge 接入后训练框架；扩展接入见[自定义训练框架接入示例](examples/framework/README.md)。

## 快速开始

以下以连接已部署的平台、运行 GSM8K 评测为例。开始前需要 Python 3.11 或更高版本、平台连接配置，以及已发布的 GSM8K 数据与可用模型服务。首次搭建平台请先阅读[运行与部署](#运行与部署)。

> DLEnv 复用 UENV 的工具链：客户端发布包名为 `uenv-bridge`，命令行为 `uenv`，Python 导入路径为 `uenv.*`。以下命令使用这些实际入口。

### 1. 安装客户端并获取示例

```bash
python -m pip install -U uenv-bridge
uenv --help

git clone https://github.com/DeepLinkNext/DLEnv.git
cd DLEnv
```

客户端包含任务提交与结果读取能力。模型服务和训练所需的 GPU 环境、训练框架及权重由使用者另行准备。

### 2. 连接平台并准备任务配置

按照[客户端连接说明](docs/user/02-安装部署与环境准备/2.5-部署配置.md#连接常驻运行管理端)保存 `managed-client.yaml`，填写平台提供的 Server、Hub、管理端地址及所需凭据文件路径。

查询平台中的数据，并复制仓库提供的评测配置：

```bash
uenv --config managed-client.yaml data list --search gsm8k
uenv --config managed-client.yaml data info full-gsm8k
cp examples/datasets/gsm8k/evaluation.yaml evaluate.yaml
```

`full-gsm8k` 是示例发布名称；使用其他名称时替换查询参数。编辑 `evaluate.yaml`，填写以下内容：

| 配置项 | 如何填写 |
| --- | --- |
| `dataset.id` / `dataset.revision` | 使用查询得到的数据名称与完整固定版本。 |
| `dataset.split` / `dataset.subset` | 选择目标划分；GSM8K 示例使用 `test`。 |
| `model.endpoint` / `model.model_id` | 填写 Worker 可访问的模型 API 地址和模型名称。 |
| `model.credential_ref` | 模型需要认证时，填写平台已配置的凭据引用名。 |

示例已包含智能体、算术工具、评分、资源与调用预算；执行前确认平台提供对应组件版本。Hub 中尚无数据时，先按 [GSM8K 准备指南](examples/datasets/gsm8k/README.md)完成发布。

### 3. 提交评测并导出轨迹

示例默认运行完整 GSM8K `test` 划分，共 1,319 题。`--batch-size 10` 设置提交窗口，任务总量由所选数据范围决定。

```bash
uenv --config managed-client.yaml run \
  --run evaluate.yaml \
  --wait \
  --batch-size 10 \
  --output results/evaluation.jsonl

uenv --config managed-client.yaml export \
  --results results/evaluation.jsonl \
  --output results/trajectories \
  --attachments
```

第一条命令提交任务并等待结果，第二条命令导出已保存的结果、交互事件和关联文件。执行结束后，可在结果 JSONL 中查看任务状态、最终回答和评分，在导出目录中分析交互过程。再次运行时使用新的输出路径，以保留已有结果。

完整配置、Python 调用、运行管理与结果说明见[评测指南](docs/user/03-配置与运行任务/3.2-运行评测.md)。采集交互数据见[轨迹采集指南](docs/user/03-配置与运行任务/3.3-以轨迹采集为目的运行任务.md)，训练接入见 [DLEnv-Bridge](#dlenv-bridge-训练框架接入层) 与[自定义训练框架接入示例](examples/framework/README.md)。

## 运行与部署

部署方式与 UENV 平台一致。完整服务部署面向 Linux，当前安装流程以 Ubuntu 24.04、systemd 和 cgroup v2 为基础。

单机与多机使用相同的集群安装入口，必须通过 `--cluster` 指定配置文件：

```bash
# 单机
sudo bash install.sh --cluster deploy/config/cluster-local.yaml

# 多机：在控制机编辑 deploy/config/cluster-multihost.yaml 后执行
sudo bash install.sh --cluster deploy/config/cluster-multihost.yaml
```

安装脚本按集群 YAML 安装 Server、Worker 与 Hub，以及声明的组件和 Process 隔离运行环境。默认安装到 `/opt/uenv`，可在 YAML 中修改 `install_dir`。单机默认部署包含本机 Server、一个 Worker、本地 Hub、Bridge、SDK、PlainAgent、Arithmetic 与 Workspace 工具包，以及 Process 隔离运行环境；安装过程中不需要填写模型地址或准备数据集。

验证部署时，在原安装包目录使用同一个集群 YAML 执行检查动作：

```bash
sudo bash install.sh --cluster deploy/config/cluster-local.yaml --action check
```

各节点显示 `ready`、最后提示“UEnv 集群部署检查通过”时部署完成；检查失败会报告错误并返回非零退出码。

| 部署方式 | 使用场景 | 指南 |
| --- | --- | --- |
| 单机 | 在同一台机器上部署 Server、Worker 与 Hub，进行功能验证与实验。 | [单机部署](docs/user/02-安装部署与环境准备/2.2-单机部署.md) |
| 多机 | 在控制机填写机器地址与角色，把 Server、Hub 和多个 Worker 分发到指定机器。 | [多机部署](docs/user/02-安装部署与环境准备/2.3-多机部署.md) |
| Web 控制台 | 查看任务、结果、轨迹与资源目录，启用相应的平台管理能力。 | [控制台配置](frontend/README.md) |

多机部署只需在控制机准备发行包，脚本按配置分发程序与运行环境；每台机器承担的角色由配置决定。Web 控制台由发行包提供的 `uenv-web` 启动，默认绑定回环地址，经 Bridge 访问 Server，对外访问由 TLS 反向代理提供。

安装前的系统条件、Process 与容器后端准备见[运行环境要求](docs/user/02-安装部署与环境准备/2.1-安装与运行环境准备.md)，配置说明见[部署配置](docs/user/02-安装部署与环境准备/2.5-部署配置.md)，服务与安装器职责见[部署入口](deploy/README.md)。

## 开发与扩展

通过 SDK 接入新的数据集、智能体与工具，通过 Bridge 将环境执行接入自己的评测程序或训练流程：

| 扩展目标 | 参考入口 |
| --- | --- |
| 新数据集与评分规则 | [开发模板](examples/tutorial_qa/) |
| 新智能体 | [开发模板](examples/tutorial_agent/) |
| 新工具 | [开发模板](examples/tutorial_tools/) |
| 新训练框架 | [完整示例](examples/framework/README.md) |

### 源码构建

开发环境使用 Python 3.12 和 [`rust-toolchain.toml`](rust-toolchain.toml) 指定的 Rust 工具链。在仓库根目录安装依赖、生成协议并构建：

```bash
python -m pip install -r scripts/requirements-runtime.txt
python -m pip install --no-build-isolation \
  -e 'python/uenv_sdk[build,grpc]' \
  -e python/uenv_worker \
  -e python/uenv_bridge
python -m pip install \
  -r contracts/tools/requirements-contracts.txt \
  -r deploy/installer/requirements-deployment.txt
make contracts
make build
make test
```

Rust 构建与测试使用根 Cargo workspace。真实后端与服务集成测试需要对应运行环境。发行构建使用 `make release VERSION=<版本号>`；前端构建见[控制台说明](frontend/README.md#构建与启动)。

### 仓库结构

```text
DLEnv/
├── contracts/        # 公共协议、类型与 Schema
├── crates/           # Rust 服务与运行库
├── python/           # Python SDK、Bridge 与 Worker 执行进程
├── packages/         # 数据集、智能体与工具组件
├── frontend/         # React 控制台
├── examples/         # 运行配置、使用示例与扩展模板
├── deploy/           # 部署配置、安装器与服务模板
├── training-config/  # 训练框架配置
├── scripts/          # 构建、开发与实验工具
├── tests/            # 单元测试与集成测试
└── docs/             # 用户手册与开发文档
```

更多内容：[用户手册](docs/user/01-认识UEnv/1.1-UEnv的定位与使用场景.md) · [示例索引](examples/README.md)
