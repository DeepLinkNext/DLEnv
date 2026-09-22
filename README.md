# UEnv

统一的数据集仿真、评测、训练采样和轨迹采集运行系统。公共协议为 uenv.v1。

## 目录

| 目录 | 职责 |
|---|---|
| contracts/ | 公共 proto、生成的协议类型和 schema |
| crates/ | Rust Server、Worker、Hub 和共享运行库 |
| python/ | Python SDK、Bridge 与 Worker 的 Python 执行进程 |
| packages/ | 数据集包、Agent 包、工具包 |
| tests/ | 现行单元、集成测试和固定测试语料 |
| docs/ | 现行说明与生成的字段字典 |
| deploy/ | 部署服务模板 |
| scripts/ | 协议生成、发布构建、安装和运行时准备 |

## 构建

使用 rust-toolchain.toml 指定的 Rust 和 Python 3.12。先安装 scripts/requirements-runtime.txt 约束下的 SDK、Bridge 与 Worker Python 依赖。
从源码安装三个 Python 包：

    python -m pip install --no-build-isolation -e 'python/uenv_sdk[build,grpc]' -e python/uenv_worker -e 'python/uenv_bridge[training,web]'
    make contracts
    make build
    make test

cargo build/test 使用唯一根 Workspace。发布使用 make release VERSION=<明确版本>。
真实 Process、Docker、Podman、OpenHands 和 Hub 集成测试需要先准备隔离资源；测试文件中的 UENV_*_TEST 环境变量用于显式启用这些验证，跳过不代表已通过。

## 执行入口

命令行 uenv run 和 Python UEnvClient 使用同一 Bridge 提交流程：
准备标准任务 → 校验 RunSpec → Server 接收批次 → 调度 Worker → 运行所选 Agent → 通过统一 step 调工具 → 按配置评分 → 保存统一轨迹与结果。
训练器负责模型服务和权重更新，UEnv 不加载本地模型权重。

运行配置只来自 RunSpec。数据集、Agent 和工具代码通过已发布包的身份与清单加载；部署配置只描述本机驱动、包安装位置、服务地址和存储。
新增数据集参考 packages/datasets 中的实际包，不新增 Server/Worker 数据集分支。

详细说明见 [文档入口](docs/README.md) 和 [部署说明](deploy/README.md)。

浏览器页面随 Bridge 安装：uenv-web --endpoint <Server 地址>，默认监听本机 8090 端口。

开发期间更新已安装的本机测试环境，见[开发更新入口](docs/development/public_workflows.md#更新本机开发测试环境)。
