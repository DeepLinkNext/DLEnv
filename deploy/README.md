# 部署入口

平台构建与安装使用根目录 Makefile 和 scripts/build_release.py、scripts/install_release.py。
只启动 uenv-server、uenv-worker、uenv-hub；需要自动扩缩容时，配置 Server 的 deployment，并在受管机器运行 uenv-deploy-agent。

Server 和 Worker 的服务启动均使用 --config <deployment.json>。systemd/ 中的服务文件直接启动这两个入口。
Hub 使用 --config /etc/uenv/hub.toml。这些文件是部署模板；安装服务前必须填写本机地址、私有令牌文件、证书和存储路径。
任务的 Agent、Backend、Model、Tools、Limits 仍只由 RunSpec 指定，部署文件不覆盖任务配置。

Worker 的 Python Host 随 uenv-worker-python wheel 安装，隔离运行库由 scripts/prepare_runtime.py 准备；
它属于 Worker 内部实现，不单独启动一个服务。SDK 提供作者接口，Bridge 提供 uenv 命令及 UEnvClient。
受管 Worker 停机前，Server 先把它标记为 draining，再通过 Worker drain RPC 等待任务、
结果上报和清理全部确认。部署程序只执行 Worker 已确认的停止意图，不读取 Worker 数据库。

Worker 的 component_packages 只保存已发布包的精确身份及安装位置。数据集、Agent 和工具入口均从包清单读取，不再配置 Python 类名或手写工具表。
可先离线安装，或填写 Hub 地址让 Worker 启动时准备所列包；准备完成后使用同一个校验和加载入口。
process_profiles、docker、podman 只声明该机器安装的后端驱动，不能根据数据集选择后端。

Worker 模板以 root 运行，因为目前 Linux 隔离驱动需要创建 cgroup、挂载沙箱和调用本机容器运行时。
任务角色仍由驱动隔离；Server 和 Hub 以 uenv 账号运行。不要把业务令牌写进服务文件或 Git。
任务是否联网来自固定执行计划的 internet_access；启用时网络不限制域名，模型控制和评分角色的隔离规则保持独立。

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
这是主机缓存准备清单，不是任务镜像选择配置。任务仍只使用 Server 锁定的 ExecutionPlan.runtime.image。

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

心跳只上报实际可见的固定摘要镜像，每个容器引擎最多 256 项；这是调度提示，不是正确性依据。
缓存条目消失时，普通任务准备仍走同一个检查/导入/拉取函数。
GET /workers 使用 Server metrics_http 的管理员令牌，返回同一注册表中的配置、心跳、预约和排空状态。
