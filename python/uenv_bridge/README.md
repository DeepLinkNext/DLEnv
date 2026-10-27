# UEnv Bridge

CLI、Python 客户端和浏览器共用 UEnvClient；不存在任务专用启动脚本。

- client.py：准备和提交统一批次，查询状态、结果和授权文件，取消任务。
- cli.py：读取 run.yaml 和标准化 JSONL，调用同一客户端。
- web.py / web_assets：浏览器适配与静态页面，调用同一客户端。
- web_state.py：保存网页提交身份、精确重试请求、上传和管理操作关联；任务状态仍由 Server 管理。
- training_jobs.py / training_local.py：统一管理 Ray 与本地训练的提交、观测和停止，委托框架适配器解释原生命令与输出。
- training.py / integrations/verl/ / integrations/slime/：校验统一训练结果；各适配器负责真实采样与训练样本转换，保留原生训练循环。
- model_gateway.py：连接训练器提供的模型服务，保留真实 token 与策略版本信息。

源码安装：`python -m pip install -e python/uenv_bridge`。

客户端统一使用基础包，评测、轨迹采集、环境发布和训练接入不需要额外安装选项。正式在线安装命令为 `python -m pip install -U uenv-bridge`，会自动安装 SDK。详见[客户端安装说明](../../docs/user/02-安装部署与环境准备/2.1-安装与运行环境准备.md#只安装任务客户端)。本机训练在已有 verl 或 slime 及其配套依赖的 Python 环境中安装，UEnv 不安装这些训练组件。

`training`、`web` extras 仅为空的兼容名称，供旧发行安装器使用；普通客户端依赖由基础包统一声明；独立托管控制环境使用 `control` extra 安装 Ray Jobs 与 TensorBoard 读取依赖。后续停止支持引用这些名称的旧安装器时再移除。
浏览器：`uenv-web --endpoint http://127.0.0.1:SERVER_PORT --hub http://127.0.0.1:HUB_PORT`。
默认只监听 127.0.0.1:8090。需要远程访问时使用 TLS 反向代理。

run.yaml 和 SDK 传入的 RunSpec 是同一份配置。标准化样本每行包含 task 和可选 private_data。
原始样本先由数据集包的 DatasetAdapter 准备；Bridge 不实现数据集评分或特殊调度。
训练器负责模型服务与权重更新，可编辑的 verl/slime 配置在仓库及发行包根目录 training-config/，原生入口说明在 examples/verl/ 和 examples/slime/；框架专有实现在 integrations/verl/ 与 integrations/slime/，公共作业管理由 training_jobs.py 和 training_local.py 提供，公共数据准备由 training_data.py 和 uenv training prepare 提供，使用现有 Bridge 提交、轨迹校验与转换路径。

评测批量输出仍使用同一客户端：

    uenv run --run run.yaml --samples samples.jsonl --endpoint http://127.0.0.1:SERVER_PORT --wait --batch-size 100 --output results.jsonl

--output 必须搭配 --wait，文件已存在时拒绝覆盖。
--wait 持续等待每批任务的终态，涵盖排队时间；Ctrl+C 可停止等待，已提交的任务仍可通过取消命令终止。
未指定 --output 时，stdout 每行仍是一条 EpisodeResult；运行汇总写 stderr。
SDK 使用 client.evaluate_prepared(prepared, batch_size=100, output="results.jsonl")，
返回汇总字典及 exit_code；不要在数据集 Scorer 中再汇总批次分数。
同一份已准备请求重试时保持 batch_size 不变；分批请求身份由原 batch_id 和切分位置确定。


完整 React 运行界面的连接方式见 `frontend/README.md`。`--state-dir` 指定 Linux 节点上的私有提交目录，默认 `~/.local/state/uenv/web`；它必须在 Web 重启后保留。现有未带 Idempotency-Key 的 `run + samples` HTTP 调用保持原返回方式。新界面使用固定键，后台准备后保存精确 BatchRequest，重试不重新生成任务身份。

运行配置查询通过新 `UEnvClient.run_spec()` 调用 Server `GetRunSpec`，读取原运行记录；应同步更新 Server 与 SDK。模型密钥继续使用已有执行侧 credential_ref，不能放进网页配置。网页导出复用 `export_results(..., max_bytes=...)`，命令行默认行为不变。


完整控制台的资源发布调用 SDK／Hub；资源启用与凭据交付调用现有安装器受限入口；训练作业使用现有 Ray 与独立框架环境。`--console-config` 提供管理员固定的令牌文件、完整发行目录、集群配置与训练目标。配置、权限、文件上传和恢复说明统一见仓库 `frontend/README.md`。

控制台工作目录只保存必要关联与固定重试产物，不另存 Hub 资源或 Server 调度状态。管理令牌在浏览器内存中使用，密钥通过独立受控接口进入已有 Worker 凭据文件；未启用管理配置时保留原简易任务接口语义。HTTP 的成功回执、真实业务终态和节点就绪分别查询。
