# 组件配置

这里集中维护安装拓扑和 UEnv Server、UEnv Worker、UEnv Hub 的 YAML。单机与多机部署均通过 `install.sh --cluster <集群配置>` 选择机器和角色；单机选择 `cluster-local.yaml`，多机选择 `cluster-multihost.yaml`；安装必须显式传入 `--cluster`，省略时报告错误。端口、容量和组件选择以角色 YAML 为准，节点地址、Worker 身份和 TLS 路径由集群配置确定。

| 文件 | 主要设置 |
| --- | --- |
| `cluster-local.yaml` / `cluster-multihost.yaml` | 单机与多机拓扑、安装位置、SSH 与 TLS 设置 |
| `server.yaml` | 服务端口、存储、调度和 Hub 元信息缓存 |
| `worker.yaml` | 服务端口、容量、后端、数据集、智能体和工具包 |
| `hub.yaml` | 监听地址、包与数据存储、请求限流 |

默认设置可直接安装。`components.datasets` 默认为空，智能体和工具默认选择 PlainAgent、Arithmetic、Workspace。运行任务时再按[完整数据集示例](../../examples/datasets/README.md)准备数据并加入声明。首次安装前可直接修改本目录中的 YAML，再运行 `bash install.sh --cluster deploy/config/cluster-local.yaml`；多机改用 `cluster-multihost.yaml`。每个节点必须在 `hosts.<节点>.configs` 中列出该机器要安装的服务及其 YAML，路径相对集群 YAML。多个节点可以显式引用同一份文件；没有全局 `configs` 或省略时的默认选择。`release` 可指定发行包目录或压缩包，相对路径同样以集群 YAML 为基准。安装器将解析后的角色配置写入 `<prefix>/config/`，不保留源文件注释；源 YAML 继续由用户维护。

修改所引用的服务 YAML 后，重新执行原 `install.sh --cluster ...` 命令，即可更新 Worker 组件及普通服务参数；未变化的服务不重启。支持范围、任务等待和失败处理见[修改组件与服务配置](../../docs/user/02-安装部署与环境准备/2.5-部署配置.md#修改组件与服务配置)。地址、TLS、存储路径和执行后端结构变更需要迁移；安装目录中的配置副本受完整性检查保护。

需要将节点服务纳入已有的整组资源预算时，在首次安装前设置 `hosts.<节点>.systemd_slice: benchmark.slice`。管理员先在目标机配置并安装这个 systemd slice 的 CPU、内存和 IO 限额；安装器校验该 slice 存在，将本节点的 Hub、Server、Worker 和 Worker 安装探针统一放入其中。省略时保持 systemd 的默认 slice。此项是节点安装设置，已安装节点不能通过普通配置更新更换。服务仍由安装器管理，不需要额外修改 unit 或添加覆盖文件。

Docker/Podman 守护进程及其创建的容器由后端运行配置管理，须另行保证它们的 cgroup parent 也处于同一预算；`systemd_slice` 不会移动已有外部服务。

## SSH 登录与不同机器的密码

每个远程节点在自己的 `hosts.<节点>.ssh` 中填写 `user`、`auth` 和可选的 `port`（默认 `22`），没有顶层 SSH 设置。密码按节点分别隐藏输入，不写入 YAML；使用私钥时在该节点中填写 `auth: key` 及需要的 `identity_file`。普通用户需要 sudo 权限。

`cluster-multihost.yaml` 已为每个节点分别填写 SSH 示例；`cluster-local.yaml` 使用本地连接，不填写 SSH。显式填写相同的 `credential_group` 时，同组节点可以共用密码输入；`password_env` 引用控制机上相应节点的密码环境变量。主机密钥核对和变化拒绝规则保持生效。

## 声明 Worker 启动预热内容

`worker.yaml` 的 `components.agents` 和 `components.tools` 按包的 `id`、`version` 选择，允许再填写 `digest` 锁定摘要。`components.datasets` 按数据集的 `id`、`revision`、`split`、`subset` 选择，系统从该发布记录读取它绑定的代码包。

每项可填写 `source`，指定已构建并验证的离线发布目录。省略时，安装器从选定的共享 Hub 获取。默认 `current/defaults/...` 引用发行包自带内容。新建本地 Hub 时，安装器同时发布所选离线内容；连接共享 Hub 时只读取，所选版本需要事先发布。

数据集项的 `process_profiles` 只填写管理员已验证适用的 Process 运行配置名称；名称必须在 `runtime.process_profiles` 中存在。容器任务需要已安装的 Docker/Podman；固定镜像通过统一准备队列按需拉取或提前预热。

这些声明提供启动预热意图，不限制 Worker 可执行的业务组件。任务引用其他已发布内容时，Server 分配准备需求，Worker 通过同一队列自动安装、校验和缓存，无需修改组件清单或重启。包保存在平台 rootfs 的 `packages/<digest>/`，原始数据发布记录保存在 `datasets/<identity-hash>/dataset-release.json`；路径由系统推导。包清单、Schema 和发布记录都是既有制品本身，不另行维护汇总的组件索引或安装位置文件。

集群入口根据拓扑为 Worker 设置 Hub 和 Server 地址，并根据集群名、节点名确定 Worker 身份，无需在模板中重复填写。启动时从 Hub 或本地 `source` 安装缺失组件；校验通过的已有组件直接复用。已经安装的内容仍先校验，损坏制品不能作为可用组件注册。

## 路径与凭据

主机相对路径以安装目录 `--prefix` 为基准，与命令工作目录无关。安装器设置 `UENV_INSTALL_ROOT`；例如 `/srv/uenv` 下的 `state/server/server.db` 指向 `/srv/uenv/state/server/server.db`。单独启动服务时也可设置该环境变量。绝对路径不变。

`runtime.role_python` 是隔离环境内的路径。`/usr/bin/bwrap` 和 `/sys/fs/cgroup/...` 属于主机系统；安装器通过 systemd 委派 cgroup。`config/../rootfs` 跟随当前配置指针定位同代运行资源；`current/venv/bin/python` 指向已安装的平台解释器。

服务读取安装目录中的 YAML，不生成内部访问令牌。Server 通过 `metadata.hub` 读取包清单、Schema 和数据发布记录，不下载或执行组件代码；`metadata.hub.cache` 保存这些不可变原始记录的私有缓存。Server 无需等待 Worker 注册才能校验和接收任务。


Server、Worker、Hub 和 Server 管理接口不使用内部访问令牌；客户端、训练网关及 MCP 也无需令牌。Worker 使用唯一 `worker_id` 注册；Server 不维护静态 Worker 凭据表。任务租约、文件关联和完整性校验保留。TLS、外部模型等外部服务凭据仍按对应配置管理。

## Hub 环境变量

`UENV_HUB_CONFIG` 指定单独启动 Hub 时读取的配置文件；客户端连接地址使用下述 `client.yaml`。服务字段仍可用 `UENV_HUB_SERVER__PORT` 等环境变量覆盖，未知字段会报错。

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

## 客户端连接

部署根据 `Cluster.endpoint()` 已确定的地址生成 `<安装目录>/config/client.yaml`，包含 `server`、`hub` 两项；无需在本目录额外填写地址。安装器交付 `/usr/local/bin/uenv` 命令链接，复用安装环境中的 Bridge 入口。

默认客户端配置随当前配置版本切换和回滚，并参与部署完整性检查。连接其他集群时自行保存完整的客户端 YAML，通过 `uenv --config client.yaml ...` 选择；显式文件不与默认配置或环境变量合并。CLI、数据集示例及 VeRL 接入共用 Bridge 的连接配置读取，任务 YAML 继续描述数据、模型和任务参数。HTTPS 沿用现有证书验证。
