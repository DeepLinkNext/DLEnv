# 部署入口

完整单机发行包的自动安装、默认内容及维护命令见 [local/README.md](local/README.md)。以下手动模板与托管 Worker 部署入口继续保留。

平台构建与安装使用根目录 Makefile 和 scripts/build_release.py、scripts/install_release.py。
只启动 uenv-server、uenv-worker、uenv-hub；需要自动扩缩容时，配置 Server 的 deployment，并在受管机器运行 uenv-deploy-agent。

Server 和 Worker 的服务启动均使用 --config <deployment.json>。systemd/ 中的服务文件直接启动这两个入口。
Hub 使用 --config /etc/uenv/hub.toml。这些文件是部署模板；安装服务前必须填写本机地址、私有令牌文件、证书和存储路径。
任务的 Agent、Backend、Model、Tools、Limits 仍只由 RunSpec 指定，部署文件不覆盖任务配置。

Worker 的 Python Host 随 uenv-worker-python wheel 安装，隔离运行库由 scripts/prepare_runtime.py 准备；
它属于 Worker 内部实现，不单独启动一个服务。SDK 提供作者接口，Bridge 提供 uenv 命令及 UEnvClient。
受管 Worker 停机前，Server 先把它标记为 draining，再通过 Worker drain RPC 等待任务、
结果上报和清理全部确认。部署程序只执行 Worker 已确认的停止意图，不读取 Worker 数据库。

Server 与每个 Worker 使用各自的 `files` 目录，通过原有控制面交付文件，不要求共享磁盘或相同路径。Worker 接纳派发后，先通过 `ReadInputFile` 下载固定计划引用的输入；已有缓存也必须校验。执行结束后，通过 `UploadResultFile` 上传回答附件、评分证据、轨迹及其引用的文件，再调用 `ReportResult`。Server 确认所有文件完整保存后才返回结果 ACK。

文件请求使用原 `episode_id`、`attempt_id`、`lease` 和 `ArtifactRef`。Server 校验 Worker 与原派发租约，并仅允许读取该计划引用的输入；上传结果文件不会授予客户端输入文件权限。传输按 256 KiB 分块，沿用文件存储的 1 GiB 单文件上限，验证摘要与长度后原子保存；中断或重复上传不产生新任务。文件传输与心跳分别运行，未确认的结果保留在 Worker 本地账本，重启后继续交付。收到 ACK 前不能删除执行日志或完成缩容。用户的 `run.yaml` 无需新增参数。部署时 Server 与 Worker 使用包含这些控制面 RPC 的同一版发布程序。

Worker 的 component_packages 保存已发布包的精确身份、安装位置，以及可选的本机原生运行兼容性记录。数据集、Agent 和工具入口均从包清单读取，不再配置 Python 类名或手写工具表。

| 字段 | 谁填写 | 谁读取及作用 |
|---|---|---|
| component | 安装工具从已发布包生成 | Worker 校验精确包身份，拒绝加载其他版本 |
| directory | 管理员通过安装工具指定 | Worker 定位平台运行目录内的包并校验文件 |
| native_profiles | 管理员填写已验证能运行该数据集的本机进程配置名，可省略 | Worker 在选择 ProcessBackend 时检查兼容性；不选择后端，不覆盖 RunSpec |

`uenv package index` 生成共享组件目录；`uenv package location --native-profile <配置名>` 生成 Worker 安装记录。原生运行兼容性只写在后者，共享目录不包含 native_profiles、包默认镜像或安装路径。
可先离线安装，或填写 Hub 地址让 Worker 启动时准备所列包；准备完成后使用同一个校验和加载入口。
process_profiles、docker、podman 只声明该机器安装的后端驱动，不能根据数据集选择后端。

Worker 模板以 root 运行，因为目前 Linux 隔离驱动需要创建 cgroup、挂载沙箱和调用本机容器运行时。
任务角色仍由驱动隔离；Server 和 Hub 以 uenv 账号运行。不要把业务令牌写进服务文件或 Git。
任务是否联网来自固定执行计划的 internet_access；启用时网络不限制域名，模型控制和评分角色的隔离规则保持独立。

Kubernetes 创建的 Worker 容器也需要这些权限，因此 Pod 明确使用 root 和 privileged；集群管理员需要允许此类 Worker Pod。
节点运行时须向容器提供属于它自身、可写的 cgroup v2 子树，以及 cpu、memory、pids 控制器；不能挂载整个节点的 cgroup 根目录或共用节点 Docker socket。
固定镜像内应包含 Worker、bubblewrap、平台运行库及已声明的后端驱动；使用 Docker 时，镜像入口还须启动该 Worker 专用的 cgroupfs Docker daemon。
Provisioner 传入内部参数 `--delegate-cgroup` 和已有 `control_resources`。Worker 启动时在自己的资源子树下建立 daemon 和 tasks，
分别应用控制资源和任务容量，再为所有已安装后端写入同一个 tasks 路径。systemd 部署助手也通过该 Worker 启动入口完成初始化，普通静态 Worker 继续使用管理员已委派的路径。
缺少委派权限或控制器时启动明确失败，不以未隔离模式运行。Kubernetes 实际集群的启动和恢复验收仍需在具备这些条件的部署环境执行。

训练接入使用 Python Bridge 的 UEnvAgentLoop。训练器负责模型采样服务、权重更新、分词器身份和实际参数版本读取；
UEnv 负责调用选定 Agent、执行工具、评分和返回统一轨迹。训练配置示例见 python/uenv_bridge/configs/uenv-agent-loop.yaml。
该文件是 Hydra partial，训练器创建实例时必须传入 current_parameter_version 回调以及 VeRL 的构造参数；
它不启动本地模型，不生成假奖励，不提供第二套采样参数。

浏览器服务由同一平台包提供 uenv-web，默认绑定回环地址，页面请求逐次携带用户的 Server 令牌。
它通过 UEnvClient 提交、查询、取消和读取轨迹；对外访问由 TLS 反向代理提供。
凭据文件放在管理员私有配置目录，例如 /etc/uenv，权限设为 0600，不放入源码。


训练入口必须传入 Server 的客户端 token，以及与普通 UEnvClient 相同的包 index（包括当前数据集 schema）。
Hydra 模板从 UENV_TOKEN 读取 token；index 使用准备阶段得到的组件目录对象，不能只传任务样本而省略它。
Python 调用示例：UEnvAgentLoop(..., token=server_token, index=package_index)。
这些是连接与校验输入，模型、Agent、Backend、Tools 和 Limits 的执行配置仍只来自 RunSpec。

## 镜像预先准备与调度缓存

管理员可在 Worker 的 runtime 中填写 prepared_images；省略或 [] 表示不主动预热。
这是主机缓存准备清单，不是任务镜像选择配置。Worker 从已验证的数据集包、任务及用户显式配置选择固定镜像；Server 原样转发显式配置，不解释镜像。

每项字段：

| 字段 | 谁填写 | 谁读取及作用 |
|---|---|---|
| backend_id | 管理员填写 backends/docker 或 backends/podman | Worker 选择本机已配置的引擎准备缓存；不改变任务所选 Backend |
| image | 管理员填写完整 repository@sha256:... | 预热与任务准备共用的镜像函数校验和查找固定镜像 |
| archive.path | 需要离线导入时由管理员填写宿主机上的归档绝对路径 | 镜像不在缓存时，Worker 读取校验，再交给相同引擎 load |
| archive.digest | 管理员填写归档文件字节的 SHA-256 | Worker 在导入前校验文件；不是 image 中的镜像清单摘要 |

archive 整体可省略，此时缺少镜像就按 image 的固定摘要拉取。缓存已存在时不重新下载。
Hub 中明确声明的资源仍由统一包安装器下载；若资源是离线镜像归档，archive.path 指向安装后的实际文件，
不新增绕过包校验的 Hub 镜像 API。

普通镜像导出可能改变清单或丢失注册表摘要。归档必须能在目标引擎中恢复指定 image；
load 成功之后还会 inspect 完整 image 并检查架构。失败不能自动改用 tag 或不一致的本地 image ID。
容器引擎自己的镜像验证策略也需要允许对应的已验证资源；Worker 不关闭该策略。

最多声明 512 项，禁止同一后端和镜像重复声明。后台预热共用 300 秒启动预算；
失败记录诊断，不阻塞 Worker 恢复或注册。Worker 退出时取消在途预热命令。
当前没有独立磁盘回收器，镜像存储容量仍由管理员及引擎管理。

Worker 将实际可用的固定镜像或进程运行配置转换为不透明标识；使用包默认镜像时，还根据已验证 manifest 上报该精确包的就绪标识。Bridge 对这种任务只需根据精确包身份生成标识，不需要读取默认镜像。所有标识通过 ready_preparations 上报，最多 512 项；Server 只比较标识，不读取镜像信息。这是调度提示，Worker 执行前仍检查资源。
缓存条目消失时，普通任务准备仍走同一个检查/导入/拉取函数。
GET /workers 使用 Server metrics_http 的管理员令牌，返回同一注册表中的配置、心跳、预约和排空状态。

## Kubernetes Worker 容器模板

管理员在 `deployment.container_template` 填写 Kubernetes 容器模板，例如 `image`（固定摘要）和 `imagePullPolicy`。该对象由部署执行层原样带入 Pod，镜像字段由 Kubernetes 读取；UEnv Server 不校验或解析镜像名称，不查询镜像仓库。旧的顶层 `deployment.image` 已删除。

Worker 名称、启动参数、资源限额、端口、隔离权限和挂载来自统一 Worker 部署配置，由 Provisioner 生成。`container_template` 禁止重复填写这些生成字段，冲突直接报错，不接受两处配置互相覆盖。Worker 实例保存完整模板快照，重建使用同一份模板。

## 数据集镜像的发布要求

镜像先推送到仓库，再将其实际内容摘要写入 `dataset.yaml.runtime.image`；`uenv package validate/build/publish` 校验并保存，不在提交时解析可变标签。每个样本有不同镜像时，将摘要写入发布样本的 `task.runtime.image`。不需要容器的包无需声明镜像。
