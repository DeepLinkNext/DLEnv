# 组件配置

这里集中维护安装拓扑和 UEnv Server、UEnv Worker、UEnv Hub 的 YAML。单机与多机部署均通过 `install.sh --cluster <集群配置>` 选择机器和角色；单机选择 `cluster-local.yaml`，多机选择 `cluster-multihost.yaml`；安装必须显式传入 `--cluster`，省略时报告错误。端口、容量和组件选择以角色 YAML 为准，节点地址、Worker 身份和 TLS 路径由集群配置确定。

| 文件 | 主要设置 |
| --- | --- |
| `cluster-local.yaml` / `cluster-multihost.yaml` | 单机与多机拓扑、安装位置、SSH 与 TLS 设置 |
| `server.yaml` | 监听地址、存储、调度，以及读取组件和数据元信息的 Hub 连接 |
| `worker.yaml` | 连接地址、容量、后端、数据集、智能体和工具包 |
| `hub.yaml` | 监听地址、包与数据存储、请求限流 |

默认设置可直接安装。`components.datasets` 默认为空，智能体和工具默认选择 PlainAgent、Arithmetic、Workspace。运行任务时再按[完整数据集示例](../../examples/datasets/README.md)准备数据并加入声明。首次安装前可直接修改本目录中的 YAML，再运行 `bash install.sh --cluster deploy/config/cluster-local.yaml`；多机改用 `cluster-multihost.yaml`。每个节点必须在 `hosts.<节点>.configs` 中为 `roles` 的每个角色指定 YAML，路径相对集群 YAML。多个节点可以显式引用同一份文件；没有全局 `configs` 或省略时的默认选择。`release` 可指定发行包目录或压缩包，相对路径同样以集群 YAML 为基准。安装器将解析后的角色配置写入 `<prefix>/config/`，不保留源文件注释；源 YAML 继续由用户维护。

集群入口支持首次安装、检查、相同配置重试和新增 Worker。已部署跨机或 TLS 节点的配置变更不能直接重跑安装命令，也不支持单独 `apply-config`。节点安装阶段由集群入口传入解析后的配置。无 TLS、全部角色共置的单机实例可按[维护说明](../../docs/user/维护者说明/自动部署实现与验收.md#补装与维护)执行 `apply-config`。它先验证候选配置、排空后切换；直接编辑安装副本会触发修改保护。

## SSH 登录与不同机器的密码

每个远程节点在自己的 `hosts.<节点>.ssh` 中填写 `user`、`auth` 和可选的 `port`（默认 `22`），没有顶层 SSH 设置。密码按节点分别隐藏输入，不写入 YAML；使用私钥时在该节点中填写 `auth: key` 及需要的 `identity_file`。普通用户需要 sudo 权限。

`cluster-multihost.yaml` 已为每个节点分别填写 SSH 示例；`cluster-local.yaml` 使用本地连接，不填写 SSH。显式填写相同的 `credential_group` 时，同组节点可以共用密码输入；`password_env` 引用控制机上相应节点的密码环境变量。主机密钥核对和变化拒绝规则保持生效。

## 声明 Worker 组件

`worker.yaml` 的 `components.agents` 和 `components.tools` 按包的 `id`、`version` 选择，允许再填写 `digest` 锁定摘要。`components.datasets` 按数据集的 `id`、`revision`、`split`、`subset` 选择，系统从该发布记录读取它绑定的代码包。

每项可填写 `source`，指定已构建并验证的离线发布目录。省略时，安装器从选定的共享 Hub 获取。默认 `current/defaults/...` 引用发行包自带内容。新建本地 Hub 时，安装器同时发布所选离线内容；连接共享 Hub 时只读取，所选版本需要事先发布。

数据集项的 `process_profiles` 只填写管理员已验证适用的 Process 运行配置名称；名称必须在 `runtime.process_profiles` 中存在。容器任务还需准备 Docker/Podman 和所需固定镜像。

Worker 启动时只启用明确声明且校验通过的组件。包保存在平台 rootfs 的 `packages/<digest>/`，原始数据发布记录保存在 `datasets/<identity-hash>/dataset-release.json`；路径由系统推导。包清单、Schema 和发布记录都是既有制品本身，不另行维护汇总的组件索引或安装位置文件。

托管 Worker 可在顶层 `hub` 填写 `endpoint`，启动时从 Hub 安装尚未就绪的声明。已经安装的内容仍先校验，损坏制品不能作为可用组件注册。无 Hub 连接的 Worker 必须预装声明的全部制品。

## 路径与凭据

主机相对路径以安装目录 `--prefix` 为基准，与命令工作目录无关。安装器设置 `UENV_INSTALL_ROOT`；例如 `/srv/uenv` 下的 `state/server/server.db` 指向 `/srv/uenv/state/server/server.db`。单独启动服务时也可设置该环境变量。绝对路径不变。

`runtime.role_python` 是隔离环境内的路径。`/usr/bin/bwrap` 和 `/sys/fs/cgroup/...` 属于主机系统；安装器通过 systemd 委派 cgroup。`config/../rootfs` 跟随当前配置指针定位同代运行资源；`current/venv/bin/python` 指向已安装的平台解释器。

服务读取安装目录中的 YAML，不生成内部访问令牌。Server 通过 `metadata.hub` 读取包清单、Schema 和数据发布记录，不下载或执行组件代码；`metadata.hub.cache` 保存这些不可变原始记录的私有缓存。Server 无需等待 Worker 注册才能校验和接收任务。

转为托管部署时，使用 `deploy/managed/render.py --installation-root <源安装目录>` 导出。组件声明保留，主机相对路径展开；目标主机或容器的运行资源路径仍需按实际部署核对。

Server、Worker、Hub 和 Server 管理接口不使用内部访问令牌；客户端、训练网关及 MCP 也无需令牌。Worker 使用唯一 `worker_id` 注册；Server 不维护静态 Worker 凭据表。任务租约、文件关联和完整性校验保留。TLS、外部模型与 Kubernetes 等外部服务凭据仍按对应配置管理。

## Hub 环境变量

`UENV_HUB_CONFIG` 指定单独启动 Hub 时读取的配置文件，`UENV_HUB_URL` 是客户端使用的 Hub 地址；二者不会作为服务字段加载。服务字段仍可用 `UENV_HUB_SERVER__PORT` 等环境变量覆盖，未知字段会报错。

## 共享 Hub 的代理与限流

通过 TLS 反向代理提供共享 UEnv Hub 时，在 Hub YAML 中声明实际连接 Hub 的代理 IP：

```yaml
rate_limit:
  enabled: true
  requests_per_second: 100
  burst: 200
  trusted_proxies: [127.0.0.1]
```

`trusted_proxies` 只填写自己管理的代理地址。单层 Nginx 使用 `proxy_set_header X-Forwarded-For $remote_addr;` 覆盖请求中的同名转发头，Hub 据此按客户端 IP 分别限流。多层代理应正确维护转发链，并声明各层可信代理 IP；Hub 从直接连接的对端向前检查，以遇到的第一个非可信地址计数。

默认 `trusted_proxies: []` 不接受转发头，按直接连接 IP 计数；通过代理访问时，来自该代理的请求会共享额度。缺失或无效转发头也按直接连接 IP 计数。`requests_per_second` 的单位为请求/秒，`burst` 是突发额度；多个用户共用出口 IP 时仍共享额度，应按实际并发量配置。限流只区分来源，不提供身份鉴权。
