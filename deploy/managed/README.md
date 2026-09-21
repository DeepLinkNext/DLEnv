# 托管 Worker 材料

本目录将已经验证的静态 Server/Worker 配置转换为现有 `DeploymentConfiguration`；不自动安装服务、创建凭据或修改 Hub。`render.py` 去除由 Provisioner 生成的实例身份、地址、持久化目录和 cgroup 路径，将源安装目录的相对主机路径展开，保留 YAML 的组件声明。精确组件身份和权限设置保持不变。输出包含私有配置，以 0600 创建且不覆盖。

## 同一配置生成路径

准备 `base-server.yaml` 和 `ready-worker.yaml`，后者先完成真实任务验证。复制选定 provider 样例，替换所有 `REPLACE_...`、示例地址和资源值。两种 provider 共用：

```bash
"$UENV_PROGRAM/venv/bin/python" deploy/managed/render.py --server base-server.yaml --worker ready-worker.yaml \
  --provider provider.yaml --control-resources deploy/managed/control-resources.yaml \
  --autoscaling deploy/managed/autoscaling.yaml --installation-root /opt/uenv --output managed-server.yaml
uenv-server --config managed-server.yaml --check-config
```

`--installation-root` 是这些输入文件所属的源安装目录；存在相对主机路径时必须指定，不能根据执行命令的工作目录猜测。绝对路径保留原值，Provider 中的远程程序、助手及目标工作目录仍由管理员填写绝对路径。主机相对路径展开时会固定源安装目录中当前的版本指针；迁移到其他主机或容器时需核对并调整目标运行库路径。组件声明保留在 `components` 中；目标 Worker 从自己的已安装包清单或配置的 Hub 准备组件。

仅需要 Worker 模板时，使用 `--template-only --worker ... --control-resources ... --installation-root ... --output ...`；完整配置和独立模板共用同一转换实现。

生成的文件包含完整原 Server 配置和完整 `deployment.worker`，不再手写另一份 Worker 字段模型。`--check-config` 只读取此文件并执行 Rust 类型与部署约束校验，不创建数据库、不连接主机或集群；通过不表示凭据、文件或运行条件就绪。

### SSH/systemd

`systemd.yaml` 的 program/helper 必须已安装在目标机器，`program_digest` 来自实际 Worker 二进制 SHA-256。配置专用 SSH 身份、已核对的 known_hosts、机器 IP、端口范围和实际容量。部署助手以其所需 systemd 权限运行；SSH 不关闭主机密钥检查。远程 Worker 配置必须有 TLS，证书 SAN 覆盖 `worker_host` IP，所有模板引用文件及 rootfs 在执行该部分配置的主机上真实存在。沿用 [systemd 模板](../systemd/) 和 [部署职责说明](../../docs/architecture/worker_deployment.md)。

### Kubernetes

`kubernetes.yaml` 使用构建后镜像的真实 digest 和现有 RWO StorageClass。`api_server/token_file/ca_certificate` 为 null 时沿用 Server Pod 的 in-cluster 身份；外部 Server 应显式设置可信 API 地址、CA 和可轮换 token 文件。

先由管理员建立命名空间，核对并应用 `rbac.yaml`：Server 的 `uenv-server` ServiceAccount 持有本命名空间 Pod/Service/Secret/PVC 管理权限；Worker 的 `uenv-worker` 没有该权限，也不自动挂载 API token。不要启用 Worker HPA；Worker 数量由 Server Autoscaler 决定。

Provisioner 从 Server 可读位置取得 Worker TLS 证书/私钥，写入每实例 Secret。TLS SAN 必须覆盖 `*.uenv.svc`（命名空间变化时同步调整），Server 要信任其签发 CA；Worker 到 Server 的 HTTPS 也必须信任 Server CA。没有关闭证书验证的示例。

每个 Worker 有独立 Pod、Service、Secret、PVC；地址为 `<worker_id>.uenv.svc:19100`。PVC 承载账本、文件、会话及包缓存；不要多个 Worker 共用运行状态。缩容先排空并交付结果，再由现有 Provisioner 清理资源；这不是持久化训练结果的归档方案。需要保留的数据应先经 Server 导出。Pod 重启复用该实例的 PVC 与身份。

Pod CPU、内存和磁盘资源来自 Worker `resource_capacity + control_resources`；容器模板不可再写第二份资源限额、挂载或启动参数。组件包按实际精确身份写入原 Worker 配置，通过既有安装/Hub 缓存路径加载；Secret 保存组件声明及服务凭据，不保存数据集文件。

节点必须提供容器独占且可写的 cgroup v2 子树及 cpu/memory/pids 控制器，允许此 Worker 的 privileged 隔离驱动。不可挂载整个节点 cgroup 根或节点 Docker socket。缺条件时 Worker 启动失败，不能改成无隔离运行。

## 镜像构建

使用 [Dockerfile](../worker-image/Dockerfile)，构建上下文包含同版本发行包解压后的 `release/`、经现有 `prepare_runtime.py` 准备好的 `rootfs/` 以及 `entrypoint.py`。rootfs 必须包含实际任务所需系统工具与依赖；默认路径 `/opt/uenv/rootfs`，角色 Python `/opt/uenv/python/bin/python3`。包安装目录须与 Worker 实际配置一致。

```bash
docker build --build-arg BASE_IMAGE='your-approved-python312-bookworm@sha256:ACTUAL_DIGEST' \
  -f deploy/worker-image/Dockerfile -t your-registry/uenv-worker:YOUR_VERSION image-context
```

基础镜像必须匹配发行包架构、CPython 3.12 和系统库；构建使用校验过的发行包安装器。系统包来自所选镜像的软件源，镜像产物以最终 digest 固定，不声称不同日期的 apt 构建字节相同。

Process 模式入口直接执行 Worker。配置 Docker 时，使用独占 `/run/uenv/docker.sock`，入口启动 cgroupfs 引擎，数据保存在本 Worker PVC 的 `/var/lib/uenv/docker`，随后启动 Worker。关机时先等 Worker 排空再停止引擎；不连接节点引擎。不要将 Docker 模式标为可用，直到实际验证该节点嵌套容器、网络与 cgroup 条件。

## 验收记录要求

分别记录配置校验、镜像构建、真实集群/节点环境、注册与真实任务、轨迹交付、缩容排空、Pod 重启恢复。测试中生成 Pod JSON、启动 Pod 或通过 Python 单测，均不能替代完整集群验收。
