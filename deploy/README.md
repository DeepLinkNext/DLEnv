# 部署入口

单机和多机使用相同的集群安装入口，必须通过 `--cluster` 指定配置文件：单机使用 `deploy/config/cluster-local.yaml`，多机使用 `deploy/config/cluster-multihost.yaml`。安装脚本按配置安装 Server、Worker、Hub，以及 YAML 声明的组件和 Process 运行环境。安装和维护命令见[单机部署](../docs/user/02-安装部署与环境准备/2.2-单机部署.md)，构建与验收细节见[自动部署实现与验收](../docs/user/维护者说明/自动部署实现与验收.md)。默认不安装数据集或创建任务工作目录；任务准备使用仓库 [examples/](../examples/README.md)。服务模板位于 `systemd/`。

三个服务的集中 YAML 位于 [config/](config/README.md)。集群安装沿用其中的端口和资源设置，根据拓扑生成各节点配置；相对主机路径按安装目录解析。配置格式与维护范围见配置目录中的说明。

部署实现位于 [installer/](installer/README.md)，离线角色环境准备位于 [runtime/](runtime/README.md)。根目录 `install.sh` 是安装入口，`installer/cli.py` 负责命令解析，`installer/cluster.py` 和 `installer/node.py` 分别负责集群协调和单节点操作。

平台发行构建使用根目录 Makefile 和 `scripts/build_release.py`，程序安装由 `installer/release.py` 负责。
发行包提供 uenv-server、uenv-worker、uenv-hub 三个服务程序。

Server 和 Worker 的服务启动均使用 --config <deployment.yaml>。systemd/ 中的服务文件直接启动这两个入口。
Hub 使用 --config /etc/uenv/hub.yaml。这些文件是部署模板；安装服务前必须填写本机地址、证书和存储路径。
任务的 Agent、Backend、Model、Tools、Limits 仍只由 RunSpec 指定，部署文件不覆盖任务配置。

Worker 的 Python Host 随 uenv-worker-python wheel 安装，隔离运行库由 deploy/runtime/prepare_runtime.py 准备；
它属于 Worker 内部实现，不单独启动一个服务。SDK 提供作者接口，Bridge 提供 uenv 命令及 UEnvClient。
维护 Worker 前使用现有排空流程，等待任务、结果上报和清理全部确认。安装器不读取 Worker 数据库。

Server 与每个 Worker 使用各自的 `files` 目录，通过原有控制面交付文件，不要求共享磁盘或相同路径。Worker 接纳派发后，先通过 `ReadInputFile` 下载固定计划引用的输入；已有缓存也必须校验。执行结束后，通过 `UploadResultFile` 上传回答附件、评分证据、轨迹及其引用的文件，再调用 `ReportResult`。Server 确认所有文件完整保存后才返回结果 ACK。

文件请求使用原 `episode_id`、`attempt_id`、`lease` 和 `ArtifactRef`。Server 校验 Worker 与原派发租约，并仅允许读取该计划引用的输入；结果上传不替代提交任务前的输入文件上传。传输按 256 KiB 分块，沿用文件存储的 1 GiB 单文件上限，验证摘要与长度后原子保存；中断或重复上传不产生新任务。文件传输与心跳分别运行，未确认的结果保留在 Worker 本地账本，重启后继续交付。收到 ACK 前不能删除执行日志。用户的 `run.yaml` 无需新增参数。部署时 Server 与 Worker 使用包含这些控制面 RPC 的同一版发布程序。

Worker 的 `components` 声明数据集、智能体与工具包。包清单提供入口和 Schema，安装位置按摘要推导，Process 兼容性由数据集条目的 `process_profiles` 指定。详细字段见 [组件配置](config/README.md)。预安装与 Hub 启动安装共用 SDK 包验证和 Worker 加载入口。

process_profiles、docker、podman 只声明该机器安装的后端驱动，不能根据数据集选择后端。

Worker 模板以 root 运行，因为目前 Linux 隔离驱动需要创建 cgroup、挂载沙箱和调用本机容器运行时。
任务角色仍由驱动隔离；Server 和 Hub 以 uenv 账号运行。不要把业务令牌写进服务文件或 Git。
任务是否联网来自固定执行计划的 internet_access；启用时网络不限制域名，模型控制和评分角色的隔离规则保持独立。

安装器通过 systemd 为 Worker 委派 cgroup 子树，并传入 `--delegate-cgroup`。Worker 在自己的子树下建立 daemon 和 tasks，分别应用控制资源和任务容量，再为已安装后端设置同一个 tasks 路径。缺少委派权限或 cpu、memory、pids 控制器时启动明确失败。

训练接入使用 Python Bridge 的 UEnvAgentLoop。训练器负责模型采样服务、权重更新、分词器身份和实际参数版本读取；
UEnv 负责调用选定 Agent、执行工具、评分和返回统一轨迹。`training-config/` 已提供两份可编辑配置，启动方式见 [VeRL 训练接入](../examples/verl/README.md)；采样插件注册由 Bridge 包自动提供。
该文件是 VeRL 的具名 AgentLoop 列表，原生插件负责连接采样服务并读取实际权重版本；
它不启动本地模型，不生成假奖励，不提供第二套采样参数。

浏览器服务由同一平台包提供 uenv-web，默认绑定回环地址，页面通过 Bridge 访问 Server。
它通过 UEnvClient 提交、查询、取消和读取轨迹；对外访问由 TLS 反向代理提供。
外部模型凭据和 TLS 私钥放在私有配置目录，权限设为 0600，不放入源码。


训练入口传入 Server 和 Hub 地址。原生配置通过 uenv.client_config 选择连接信息，Bridge 按任务选择获取包清单和 Schema。
Python 调用示例：`UEnvAgentLoop(..., endpoint=server_url, hub_endpoint=hub_url)`。
这些是连接与校验输入，模型、Agent、Backend、Tools 和 Limits 的执行配置仍只来自 RunSpec。

## 镜像准备与 Worker 就绪

Worker 从已安装的数据发布和工具声明中收集全部必需镜像，在首次注册和接单前完成准备。`runtime.prepared_images` 用于补充固定镜像或配置内部 Registry 引用；省略或设为 `[]` 不会跳过数据集必需镜像。

`runtime.preparation` 控制准备过程：`concurrency` 默认 4，`image_timeout_ms` 默认 600000 毫秒，`total_timeout_ms` 默认 21600000 毫秒。必需资源准备失败时，Worker 不进入就绪状态。启动日志显示准备进度与失败原因；完成全量准备后才允许调度。

显式补充项使用以下字段：

| 字段 | 用途 |
|---|---|
| `backend_id` | 本机已配置的 `backends/docker` 或 `backends/podman` |
| `image` | 固定的 `repository@sha256:...` 镜像引用 |
| `registry_image` | 可选的内部仓库引用，必须与原始镜像具有相同 SHA-256 摘要 |

数据集映射来自经过 Hub 校验的发布清单；镜像缺失时 Worker 直接 pull 内部 Registry，不生成或下载 TAR。没有映射的显式附加镜像按自身固定引用 pull。

全部准备目标没有 512 项截断。`ready_preparations` 最多包含 512 个就绪提示，用于调度排序；是否可接单由独立的 `preparation_ready` 和容量检查决定。资源库存检查发现缺失时，Worker 撤销接单资格并重新准备，任务执行前仍校验所需资源。系统不会自动回收其他任务使用的镜像，磁盘容量由管理员和容器引擎管理。

## 数据集镜像的发布要求

数据集代码包的默认镜像写在 `package.yaml.runtime.image`；每个样本使用不同镜像时，由 Adapter 写入 `task.runtime.image`。两者都使用固定内容摘要，不使用可变标签。数据目录的 `dataset.yaml` 只声明数据身份、划分和输入文件。

代码发布与数据发布分别执行。Hub 通过 Skopeo 把固定镜像及其层同步到内部 Registry，保存相同摘要的镜像映射；Worker 按映射直接 pull。Hub 需要 Skopeo、仓库访问权限及目标 Registry，无需 Docker socket。Registry 与 Worker 引擎存储分别核算。不需要容器的数据集无需声明镜像。

配置字段与维护步骤见[部署配置](../docs/user/02-安装部署与环境准备/2.5-部署配置.md)。

## 常驻控制台与外部 Registry

控制台复用发行包的 `current/bin/uenv-web`，提供 [systemd 模板](systemd/uenv-web.service)；服务账号、客户端连接、管理配置和持久状态目录由管理员配置；配置只允许服务账号读取，凭据不入库，旧控制台不得同时访问同一状态目录。不在日期命名的目录中另装 Bridge，或用临时 Python 进程作为长期服务所有者。

Registry 是外部 CNCF Distribution 服务，并非新的 UEnv 调度角色。提供 [Registry 服务模板](systemd/uenv-registry.service) 和 [配置模板](config/registry.yaml)。管理员安装并校验第三方程序，配置证书、认证、数据目录及服务账号；现有 UEnv 安装器不自动接管共享 Registry。不得从生产服务覆盖配置反向生成另一套安装器状态。

现有服务的归并顺序、运行中脚本的退出条件见 [运维入口归并](../docs/development/operational_entrypoints.md)。
